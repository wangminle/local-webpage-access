"""网页浏览量统计（IMP-024 / DEV-061）。

按实例汇总访问量，供管理页展示「浏览量」列与详情抽屉。

数据源矩阵（按实例运行态分流）：

* **静态 + builtin**：解析 ``apps/<id>/logs/gateway.log``（``python -m http.server``
  写入的 CLF）。每实例独立日志，无需路由归属。
* **静态 + caddy**：解析统一入口块写入的 JSON access log
  （``run/logs/static-access.log``）。有路径别名时按 ``/<alias>/`` 前缀归属
  （IMP-024）；无别名时按 ``request.host`` 端口归属到实例 hostPort（IMP-028）。
  探测请求（``__lwa_probe``）与非页面资源不计入 page hits。
* **容器**：有 Caddy 别名时走同一 JSON access log（IMP-027，真实访客 IP）；
  否则尽力解析 ``docker compose logs``（近似值）。

设计要点：

* **惰性摄入**：API 请求时按游标（``ingest_cursor``）只解析新增行，避免每次
  全量重读。游标按路径无关稳定 key（如 ``builtin:<id>:gateway`` /
  ``caddy-shared:static-access``）持久化到 ``run/pageviews.db``（BUG-383）。
* **跨进程安全**：独立 SQLite（``run/pageviews.db``，WAL），与 registry DB 分库，
  避免写放大；多请求并发摄入靠 WAL + 连接级锁兜底。
* **可降级**：任何单实例摄入失败（日志缺失 / docker 不可用 / 解析异常）只记
  DEBUG 并跳过，绝不让浏览量统计阻断管理页。
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
import sqlite3
import threading
import hashlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

from local_webpage_access.config import Config
from local_webpage_access.errors import LwaError
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.paths import Workspace
from local_webpage_access.ports import detect_local_ips, is_local_ip
from local_webpage_access.registry import Registry
from local_webpage_access.registry.connection import connect

log = get_logger("pageviews")

PAGEVIEW_DB_FILENAME = "pageviews.db"  # 相对 run/
ACCESS_LOG_REL = "logs/static-access.log"  # 相对工作区根，Caddy 统一入口 access log
_DETAIL_RETAIN = 500  # 每实例保留最近 N 条明细行
_DOCKER_LOG_TAIL = 400  # 容器日志单次摄入最大行数（防巨量日志拖慢请求）
_CONTAINER_SEEN_RETAIN = 3000  # 每实例容器日志去重集保留的哈希数上限

# IMP-025：page 判定所需常量。
# 资源扩展名黑名单（小写，含点）：命中即非页面。CLF 无 Content-Type，靠后缀兜底。
_ASSET_EXT: frozenset[str] = frozenset(
    {
        ".js",
        ".mjs",
        ".css",
        ".map",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".avif",
        ".svg",
        ".ico",
        ".bmp",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".otf",
        ".mp4",
        ".webm",
        ".mov",
        ".mp3",
        ".ogg",
        ".wav",
        ".wasm",
        ".json",
        ".xml",
        ".txt",
        ".pdf",
        ".zip",
        ".gz",
        ".webmanifest",
    }
)
# 常见非页面端点：精确匹配或 /api/ 前缀。容器 access log 无 content-type 时的必要兜底。
_NON_PAGE_PATHS: frozenset[str] = frozenset({"/api", "/graphql", "/health", "/healthz", "/metrics"})
# pageviews.db schema 版本。旧库 user_version=0；升级时单事务重建派生表（IMP-025.e）。
# v3（BUG-303）：时间戳统一存 UTC、按系统本地日期分桶；旧混合时区派生数据需重摄入。
# v4（BUG-383）：文件游标改为路径无关稳定 key；仅改写 ingest_cursor，保留统计数据。
_PAGEVIEW_SCHEMA_VERSION = 5
_CURSOR_KEY_CADDY_SHARED = "caddy-shared:static-access"
_DROP_ON_UPGRADE_BEFORE = 3  # <3 仍 drop 重建；3→4 只迁移游标

# 业务表 DDL（逐条执行，便于在显式事务内原子迁移；executescript 会自动 COMMIT）。
_DDL_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pageviews (
        instance_id TEXT NOT NULL,
        day TEXT NOT NULL,
        hits INTEGER NOT NULL DEFAULT 0,
        unique_ips INTEGER NOT NULL DEFAULT 0,
        last_seen TEXT,
        source TEXT NOT NULL DEFAULT 'builtin',
        PRIMARY KEY (instance_id, day)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pageview_detail (
        instance_id TEXT NOT NULL,
        ts TEXT NOT NULL,
        method TEXT,
        path TEXT,
        status INTEGER,
        remote TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_detail_instance ON pageview_detail(instance_id, ts)",
    """
    -- BUG-087：跨批次 IP 去重的真相集。同一天同一 IP 多次出现只算 1 个独立访客；
    -- 跨天回访也通过该集合在 summary 用 COUNT(DISTINCT remote) 正确去重（BUG-089）。
    CREATE TABLE IF NOT EXISTS pageview_ips (
        instance_id TEXT NOT NULL,
        day TEXT NOT NULL,
        remote TEXT NOT NULL,
        PRIMARY KEY (instance_id, day, remote)
    )
    """,
    """
    -- BUG-088：容器日志幂等去重集。docker logs --since 边界包含会重返回上批末行，
    -- 同一日志行重复计入会让 hits 随每次刷新膨胀；按"原始行哈希"去重保证至多一次。
    CREATE TABLE IF NOT EXISTS container_seen (
        instance_id TEXT NOT NULL,
        line_hash TEXT NOT NULL,
        PRIMARY KEY (instance_id, line_hash)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ingest_cursor (
        source_key TEXT PRIMARY KEY,
        offset_bytes INTEGER NOT NULL DEFAULT 0,
        last_ts TEXT,
        file_identity TEXT,
        updated_at TEXT
    )
    """,
    """
    -- IMP-026：全量 IP 聚合真相表。pageview_detail 只留最近 N 条，不能当全量统计源；
    -- 本表随每个 page hit 在同一事务 UPSERT，保证"独立 IP 列表"的次数与最近时间完整。
    CREATE TABLE IF NOT EXISTS pageview_ip_stats (
        instance_id TEXT NOT NULL,
        remote TEXT NOT NULL,
        hits INTEGER NOT NULL DEFAULT 0,
        last_seen TEXT,
        PRIMARY KEY (instance_id, remote)
    )
    """,
)

# 跨请求摄入串行化（BUG-游标竞态）：FastAPI 把同步端点丢进线程池，两个
# /api/pageviews 并发会让双方读到同一游标、重复摄入同一批行。进程内单锁串行化。
_ingest_lock = threading.Lock()

# ---- 解析器（纯函数，便于单测）-------------------------------------------------

# 兼容 http.server 的 "[09/Jul/2026 12:00:00]" 与标准 CLF 的
# "[09/Jul/2026:12:00:00 +0800]"：方括号内任意非 ] 内容。
_CLF_RE = re.compile(r'^(\S+)\s+\S+\s+\S+\s+\[([^\]]+)\]\s+"([A-Z]+)\s+(\S+)[^"]*"\s+(\d{3})')

_CLF_DATE_FORMATS = (
    "%d/%b/%Y:%H:%M:%S %z",  # 标准 CLF（冒号 + 时区）
    "%d/%b/%Y %H:%M:%S",  # http.server（空格、无时区）
)


@dataclass
class AccessHit:
    """一条解析出的访问命中。"""

    ts: str  # ISO8601（带时区，未知则 UTC）
    method: str
    path: str
    status: int
    remote: str
    host: str = ""  # Caddy request.host（含端口），IMP-028 无别名直连端口归属用


def parse_clf_line(line: str) -> AccessHit | None:
    """解析 CLF / http.server 访问行；不匹配返回 ``None``。"""
    m = _CLF_RE.match(line)
    if not m:
        return None
    remote, date_str, method, path, status = m.groups()
    return AccessHit(
        ts=_parse_clf_ts(date_str),
        method=method,
        path=path,
        status=int(status),
        remote=remote,
    )


def _parse_clf_ts(date_str: str) -> str:
    """把 CLF 时间串转 UTC ISO8601；无时区的 http.server 日志按本地时间解释。"""
    for fmt in _CLF_DATE_FORMATS:
        try:
            dt = datetime.strptime(date_str.strip(), fmt)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            continue
    return _normalize_ts(now_iso())


# Caddy JSON access log：取 request.* / status / ts 字段。ts 为 unix 秒（float）。
def parse_caddy_json_line(line: str) -> AccessHit | None:
    """解析 Caddy JSON access log 单行；非 JSON 或缺字段返回 ``None``。"""
    line = line.strip()
    if not line or line[0] != "{":
        return None
    try:
        obj = json.loads(line)
    except (ValueError, TypeError):
        return None
    req = obj.get("request") or {}
    method = str(req.get("method") or "").upper()
    uri = str(req.get("uri") or "")
    if not method or not uri:
        return None
    remote = str(req.get("remote_ip") or "")
    host = str(req.get("host") or "")
    status = obj.get("status")
    try:
        status_int = int(status) if status is not None else 0
    except (ValueError, TypeError):
        status_int = 0
    ts = obj.get("ts")
    # 评审-组8：字符串时间戳此前直接回退 now_iso（归档补读时全桶漂到"今天"）；
    # 先尽力解析 RFC3339/数字字符串，失败才用当前时刻。
    if isinstance(ts, (int, float)):
        iso_ts = _unix_to_iso(ts)
    elif isinstance(ts, str):
        parsed_iso = _parse_ts_string(ts)
        iso_ts = parsed_iso or now_iso()
    else:
        iso_ts = now_iso()
    return AccessHit(
        ts=iso_ts, method=method, path=uri, status=status_int, remote=remote, host=host
    )


# 容器应用日志尽力解析：uvicorn / flask / gunicorn / Django / 普通 CLF。
# 例如：
#   "GET /api/x HTTP/1.1" 200 OK         (uvicorn access)
#   127.0.0.1 - - [..] "GET / HTTP/1.1" 200 -   (gunicorn/CLF)
#   [I 220101 12:00:00] 200 GET / (1.2ms) (tornado)
_CONTAINER_RE = re.compile(
    r'"([A-Z]+)\s+(\S+)[^"]*"\s+(\d{3})'
    r"|"
    r"\b(\d{3})\b\s+([A-Z]+)\s+(\S+)"
)


def parse_container_log_line(line: str) -> AccessHit | None:
    """尽力解析容器应用 access 行；不匹配返回 ``None``（容器日志格式不可控）。"""
    if not line.strip():
        return None
    # 先按 CLF（含远端 IP）解析，命中则更完整
    clf = parse_clf_line(line)
    if clf is not None:
        return clf
    m = _CONTAINER_RE.search(line)
    if not m:
        return None
    if m.group(1):  # "METHOD path" "status" 形式
        method, path, status = m.group(1), m.group(2), int(m.group(3))
    else:  # status METHOD path 形式（tornado 等）
        status, method, path = int(m.group(4)), m.group(5), m.group(6)
    if not path.startswith("/"):
        # 排除非资源文本（如 'INFO build finished: 200 GET healthcheck'，
        # 正则会误匹配出 path='healthcheck'）——容器 access 行的 path 必以 / 开头（BUG-092）
        return None
    return AccessHit(ts=now_iso(), method=method, path=path, status=status, remote="")


def _parse_ts_string(text: str) -> str | None:
    """尽力把字符串时间戳（RFC3339 / 纯数字秒·毫秒）解析为 ISO 时间。"""
    t = text.strip()
    if not t:
        return None
    if t.isdigit():
        num = int(t)
        num_float = num / 1000.0 if num > 10**12 else float(num)  # 毫秒→秒
        return _unix_to_iso(num_float)
    try:
        dt = datetime.fromisoformat(t.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.isoformat()


def _unix_to_iso(ts: float) -> str:
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return now_iso()


def _day_of(iso_ts: str) -> str:
    """把任意偏移的 ISO8601 时间换算为系统本地日历日。"""
    try:
        return _parse_iso_ts(iso_ts).astimezone().date().isoformat()
    except (TypeError, ValueError):
        return datetime.now().astimezone().date().isoformat()


def _parse_iso_ts(iso_ts: str) -> datetime:
    """解析 ISO8601；无偏移输入按系统本地时间解释。"""
    dt = datetime.fromisoformat(str(iso_ts).strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return dt


def _normalize_ts(iso_ts: str) -> str:
    """规范为 UTC ISO8601，使字典序与真实时间先后一致（BUG-303）。"""
    try:
        return _parse_iso_ts(iso_ts).astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).isoformat()


def _is_page_view(method: str, path: str, status: int) -> bool:
    """判定一条命中是否为「页面访问」（IMP-025.a）。

    保守启发式（CLF 无 Content-Type / Sec-Fetch-Dest）：

    1. 仅 ``GET`` 计数。``HEAD`` 通常来自探活/预检，不视为一次页面打开。
    2. 仅计正常文档响应：``200–299``（排除 ``204/206``）与缓存复用 ``304``；
       重定向/错误不计，避免一次导航的 ``3xx → 200`` 被算两次。
    3. 拆 query；查询参数含保留标记 ``__lwa_probe`` 时排除（LWA 自身探针）。
    4. 末段小写后缀命中 :data:`_ASSET_EXT` 则排除（资源文件）。
    5. 排除常见非页面端点（精确 ``/api`` 等 + ``/api/`` 前缀）。
    6. 其余视为 page（``/``、``/index.html``、``/about``、SPA 无扩展路由）。
    """
    if method.upper() != "GET":
        return False
    if status != 304 and (status < 200 or status > 299 or status in (204, 206)):
        return False
    parts = urlsplit(path)
    if _has_probe_marker(parts.query):
        return False
    # 先 URL decode 再判定后缀/前缀：``/a%2Ejs``→``/a.js``、``/api%2Fdata``→``/api/data``
    # 否则编码后的资源/API 路径会被误记为页面访问（BUG-145）。
    seg_path = unquote(parts.path) or "/"
    if seg_path in _NON_PAGE_PATHS or seg_path.startswith("/api/"):
        return False
    last_seg = seg_path.rstrip("/").rsplit("/", 1)[-1]
    if last_seg:
        dot = last_seg.rfind(".")
        if dot != -1 and last_seg[dot:].lower() in _ASSET_EXT:
            return False
    return True


def _has_probe_marker(query: str) -> bool:
    """query 串中是否含保留参数 ``__lwa_probe``（任意取值）。"""
    for pair in query.split("&"):
        k, _sep, _v = pair.partition("=")
        if k == "__lwa_probe":
            return True
    return False


# ---- 存储 ------------------------------------------------------------------

_shared_stores: dict[str, "PageviewStore"] = {}
_shared_stores_guard = threading.Lock()


def _reset_shared_stores() -> None:
    """关闭并清空进程内共享 PageviewStore（测试隔离用）。"""
    with _shared_stores_guard:
        for store in list(_shared_stores.values()):
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass
        _shared_stores.clear()


def builtin_cursor_key(instance_id: str) -> str:
    """builtin gateway 日志的路径无关游标 key（BUG-383）。"""
    return f"builtin:{instance_id}:gateway"


def caddy_shared_cursor_key() -> str:
    """Caddy 共享 access log 的路径无关游标 key（BUG-383）。"""
    return _CURSOR_KEY_CADDY_SHARED


def _stable_cursor_key_from_legacy(source_key: str) -> str | None:
    """把 v3 及更早的绝对路径游标改写为稳定 key；已是稳定格式则返回 None。"""
    if source_key == _CURSOR_KEY_CADDY_SHARED:
        return None
    if source_key.startswith("caddy-shared:"):
        return _CURSOR_KEY_CADDY_SHARED
    if source_key.startswith("builtin:"):
        parts = source_key.split(":", 2)
        if len(parts) < 3:
            return None
        instance_id, rest = parts[1], parts[2]
        if rest == "gateway":
            return None
        return builtin_cursor_key(instance_id)
    return None


def _migrate_ingest_cursor_keys_to_stable(conn: sqlite3.Connection) -> None:
    """v3→v4：改写 ingest_cursor.source_key，保留 offset（BUG-383）。"""
    rows = conn.execute(
        "SELECT source_key, offset_bytes, last_ts, updated_at FROM ingest_cursor"
    ).fetchall()
    for source_key, offset_bytes, last_ts, updated_at in rows:
        new_key = _stable_cursor_key_from_legacy(source_key)
        if new_key is None:
            continue
        existing = conn.execute(
            "SELECT offset_bytes, last_ts, updated_at FROM ingest_cursor WHERE source_key=?",
            (new_key,),
        ).fetchone()
        if existing is None:
            conn.execute(
                "UPDATE ingest_cursor SET source_key=? WHERE source_key=?",
                (new_key, source_key),
            )
            continue
        # 同稳定 key 已有行时保留较大 offset，再删旧路径 key。
        keep_offset = int(offset_bytes)
        keep_ts = last_ts
        keep_updated = updated_at
        if int(existing[0]) > keep_offset:
            keep_offset = int(existing[0])
            keep_ts = existing[1]
            keep_updated = existing[2]
        conn.execute(
            "UPDATE ingest_cursor SET offset_bytes=?, last_ts=?, updated_at=? WHERE source_key=?",
            (keep_offset, keep_ts, keep_updated, new_key),
        )
        conn.execute("DELETE FROM ingest_cursor WHERE source_key=?", (source_key,))


class PageviewStore:
    """``run/pageviews.db`` 的访问层（IMP-024）。

    独立于 registry DB，避免把高频 append 的明细写进核心索引库。WAL 模式 +
    连接级锁使其在管理页多线程请求下安全共享。
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        self._closed = False

    @classmethod
    def for_workspace(cls, workspace: Workspace) -> "PageviewStore":
        return cls(workspace.run / PAGEVIEW_DB_FILENAME)

    @classmethod
    def shared_for_workspace(cls, workspace: Workspace) -> "PageviewStore":
        """返回进程内按 db 路径共享的 store（BUG-363）。

        管理页与 ``clear_instance_pageviews`` 须复用同一连接，避免临时 store
        与长事务并发写同一 pageviews.db 触发 database is locked。
        """
        key = str((workspace.run / PAGEVIEW_DB_FILENAME).resolve())
        with _shared_stores_guard:
            store = _shared_stores.get(key)
            if store is None or store._closed:  # noqa: SLF001
                store = cls(workspace.run / PAGEVIEW_DB_FILENAME)
                _shared_stores[key] = store
            return store

    def _conn_or_open(self) -> sqlite3.Connection:
        with self._lock:
            if self._conn is None:
                conn = connect(self.db_path)
                try:
                    self._init_schema(conn)
                except Exception:
                    conn.close()
                    raise
                # schema 初始化成功后才能缓存；失败连接必须丢弃，确保后续访问
                # 仍会执行版本保护（BUG-134）。
                self._conn = conn
            return self._conn

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        """版本化建表（IMP-025.e）。

        ``connect()`` 用 ``isolation_level=None``（手动事务），故用显式
        ``BEGIN IMMEDIATE … COMMIT`` 把“读版本 → 必要时重建派生表 → 建表 →
        写版本”做成单事务，避免留下“游标已清但聚合表未建好”的半迁移状态。

        - ``user_version < 3``：旧派生表为资源级口径，DROP 全部派生表 +
          游标/去重集后重建，触发按 page 口径全量重摄入（**不能漏 ``container_seen``**）。
        - ``user_version == 3``：保留统计，仅把绝对路径游标改写为稳定 key（BUG-383）。
        - ``user_version == 本代码版本``：``CREATE … IF NOT EXISTS`` 幂等。
        - ``user_version > 本代码版本``：未来版本库，**禁止 drop**，抛错降级。
        """
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > _PAGEVIEW_SCHEMA_VERSION:
                raise LwaError(
                    f"pageviews.db schema version {version} 高于本代码支持的 "
                    f"{_PAGEVIEW_SCHEMA_VERSION}，拒绝迁移以免破坏未来版本数据",
                )
            if version < _DROP_ON_UPGRADE_BEFORE:
                # v0/v1/v2：口径变更，必须 drop 派生表后按 page 口径重摄入。
                for table in (
                    "pageviews",
                    "pageview_detail",
                    "pageview_ips",
                    "container_seen",
                    "ingest_cursor",
                    "pageview_ip_stats",
                ):
                    conn.execute(f"DROP TABLE IF EXISTS {table}")
            for stmt in _DDL_STATEMENTS:
                conn.execute(stmt)
            if version == 3:
                # BUG-383：保留统计，仅把绝对路径游标改写为稳定 key。
                _migrate_ingest_cursor_keys_to_stable(conn)
            cols = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(ingest_cursor)").fetchall()
            }
            if "file_identity" not in cols:
                conn.execute("ALTER TABLE ingest_cursor ADD COLUMN file_identity TEXT")
            conn.execute(f"PRAGMA user_version = {_PAGEVIEW_SCHEMA_VERSION}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and not self._closed:
                try:
                    self._conn.close()
                finally:
                    self._closed = True

    # ---- 游标 ----

    def get_cursor(self, source_key: str) -> tuple[int, str | None]:
        offset, last_ts, _updated_at = self.get_cursor_with_updated_at(source_key)
        return (offset, last_ts)

    def get_cursor_with_updated_at(self, source_key: str) -> tuple[int, str | None, str | None]:
        """返回 ``(offset, last_ts, updated_at)``；无行时 ``(0, None, None)``。"""
        conn = self._conn_or_open()
        with self._lock:
            row = conn.execute(
                "SELECT offset_bytes, last_ts, updated_at FROM ingest_cursor WHERE source_key=?",
                (source_key,),
            ).fetchone()
        if not row:
            return (0, None, None)
        return (int(row[0]), row[1], row[2])

    def get_cursor_state(
        self, source_key: str
    ) -> tuple[int, str | None, str | None, str | None]:
        """返回 ``(offset, last_ts, updated_at, file_identity)`` 供原子批提交复核。"""
        conn = self._conn_or_open()
        with self._lock:
            row = conn.execute(
                "SELECT offset_bytes, last_ts, updated_at, file_identity "
                "FROM ingest_cursor WHERE source_key=?",
                (source_key,),
            ).fetchone()
        if not row:
            return (0, None, None, None)
        return (int(row[0]), row[1], row[2], row[3])

    def set_cursor(self, source_key: str, offset: int, last_ts: str | None) -> None:
        conn = self._conn_or_open()
        with self._lock:
            conn.execute(
                "INSERT INTO ingest_cursor(source_key, offset_bytes, last_ts, updated_at) "
                "VALUES(?,?,?,?) "
                "ON CONFLICT(source_key) DO UPDATE SET "
                "offset_bytes=excluded.offset_bytes, last_ts=excluded.last_ts, "
                "updated_at=excluded.updated_at",
                (source_key, offset, last_ts, now_iso()),
            )
            conn.commit()

    # ---- 写入 ----

    def record_hits(self, instance_id: str, source: str, hits: Iterable[AccessHit]) -> int:
        """按天聚合写入 **page 命中**；返回计入的 page 条数（IMP-025）。

        非 page 命中（资源文件 / 非 GET / 错误响应 / ``__lwa_probe`` 探针）在摄入期
        即被 :func:`_is_page_view` 过滤，不进入 ``pageviews.hits`` /
        ``pageview_ips`` / ``pageview_detail`` / ``pageview_ip_stats``，使累计访问、
        独立 IP、按天分布、最近命中、IP 列表全部一致为 page 口径。

        BUG-087 修复：独立访客不再用 ``unique_ips += 本批去重值`` 累加（同一天
        同一 IP 分批摄入会被重复算多次），改把 ``(day, remote)`` 写入
        ``pageview_ips`` 真相集（``INSERT OR IGNORE``），当天 ``unique_ips`` 由
        该集合的 ``COUNT(*)`` 重算——天然跨批次去重。

        IMP-026：每个 page hit 同时 UPSERT ``pageview_ip_stats``（全量 IP 聚合真相
        表），与上述写入在同一事务内完成。
        """
        page_hits = [h for h in hits if _is_page_view(h.method, h.path, h.status)]
        if not page_hits:
            return 0
        conn = self._conn_or_open()
        per_day: dict[str, dict[str, Any]] = defaultdict(
            lambda: {"hits": 0, "ips": set(), "last": ""}
        )
        per_remote: dict[str, dict[str, Any]] = defaultdict(lambda: {"hits": 0, "last": ""})
        detail_rows: list[tuple] = []
        for h in page_hits:
            normalized_ts = _normalize_ts(h.ts)
            day = _day_of(normalized_ts)
            bucket = per_day[day]
            bucket["hits"] += 1
            if h.remote:
                bucket["ips"].add(h.remote)
            if normalized_ts > bucket["last"]:
                bucket["last"] = normalized_ts
            if h.remote:
                rb = per_remote[h.remote]
                rb["hits"] += 1
                if normalized_ts > rb["last"]:
                    rb["last"] = normalized_ts
            detail_rows.append((instance_id, normalized_ts, h.method, h.path, h.status, h.remote))
        with self._lock:
            owns_transaction = not conn.in_transaction
            if owns_transaction:
                conn.execute("BEGIN IMMEDIATE")
            try:
                for day, b in per_day.items():
                    # 累加命中数；unique_ips 稍后由 pageview_ips 集合重算
                    # BUG-303：last_seen 取既有与本批规范化 UTC 串的较大值，
                    # 避免后到更早批次覆盖更晚时间。
                    conn.execute(
                        "INSERT INTO pageviews(instance_id, day, hits, unique_ips, "
                        "last_seen, source) VALUES(?,?,?,?,?,?) "
                        "ON CONFLICT(instance_id, day) DO UPDATE SET "
                        "hits=pageviews.hits+excluded.hits, "
                        "last_seen=MAX(pageviews.last_seen, excluded.last_seen), "
                        "source=excluded.source",
                        (instance_id, day, b["hits"], 0, b["last"], source),
                    )
                    # 写入当天 IP 真相集（跨批次去重），再据此重算当天 unique_ips
                    if b["ips"]:
                        conn.executemany(
                            "INSERT OR IGNORE INTO pageview_ips(instance_id, day, remote) "
                            "VALUES(?,?,?)",
                            [(instance_id, day, ip) for ip in b["ips"]],
                        )
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM pageview_ips WHERE instance_id=? AND day=?",
                        (instance_id, day),
                    ).fetchone()[0]
                    conn.execute(
                        "UPDATE pageviews SET unique_ips=? WHERE instance_id=? AND day=?",
                        (cnt, instance_id, day),
                    )
                # IMP-026：全量 IP 聚合（次数累加，最近时间取大）
                if per_remote:
                    conn.executemany(
                        "INSERT INTO pageview_ip_stats(instance_id, remote, hits, "
                        "last_seen) VALUES(?,?,?,?) "
                        "ON CONFLICT(instance_id, remote) DO UPDATE SET "
                        "hits=pageview_ip_stats.hits+excluded.hits, "
                        "last_seen=MAX(pageview_ip_stats.last_seen, excluded.last_seen)",
                        [
                            (instance_id, remote, st["hits"], st["last"])
                            for remote, st in per_remote.items()
                        ],
                    )
                conn.executemany(
                    "INSERT INTO pageview_detail(instance_id, ts, method, path, status, "
                    "remote) VALUES(?,?,?,?,?,?)",
                    detail_rows,
                )
                self._truncate_detail(conn, instance_id)
                if owns_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if owns_transaction and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return len(page_hits)

    def record_file_batch(
        self,
        per_instance: dict[str, list[AccessHit]],
        source: str,
        cursor_key: str,
        next_offset: int,
        last_ts: str | None = None,
        *,
        expected_offset: int | None = None,
        expected_meta: str | None = None,
        expected_file_identity: str | None = None,
        expected_size: int | None = None,
        file_path: Path | str | None = None,
        commit_result: dict[str, bool] | None = None,
    ) -> int:
        """原子校验旧游标、写入整批命中并推进游标（BUG-133 / H9）。

        游标校验、计数累加与游标推进在同一 ``BEGIN IMMEDIATE`` 事务中完成：
        另一进程已推进同一游标（或文件身份已变化）时丢弃旧批次，不写入任何
        命中也不推进游标，调用方可重新读取后再提交。``file_path`` 用于复核
        读取与提交之间文件是否被截断/轮转；``commit_result`` 供内部调用方
        判断是否因冲突丢弃并重试。
        """
        conn = self._conn_or_open()
        total = 0
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT offset_bytes, last_ts FROM ingest_cursor "
                    "WHERE source_key=?",
                    (cursor_key,),
                ).fetchone()
                current_offset = int(row[0]) if row is not None else 0
                current_meta = row[1] if row is not None else None
                conflict = False
                if expected_offset is not None:
                    if current_offset != int(expected_offset):
                        conflict = True
                    elif expected_meta != current_meta:
                        conflict = True
                # 兼容旧调用（未提供 expected_offset）：游标已位于本批终点且
                # 非零时说明另一进程已提交过同一批，绝不再累加一次。
                if expected_offset is None and current_offset != 0 and next_offset == current_offset:
                    conflict = True
                if not conflict and file_path is not None and (
                    expected_file_identity is not None or expected_size is not None
                ):
                    path_obj = Path(file_path)
                    if (
                        expected_file_identity is not None
                        and _file_identity(path_obj) != expected_file_identity
                    ):
                        conflict = True
                    elif expected_size is not None:
                        try:
                            current_size = path_obj.stat().st_size
                        except OSError:
                            current_size = -1
                        if current_size != int(expected_size):
                            conflict = True
                if conflict:
                    conn.execute("ROLLBACK")
                    if commit_result is not None:
                        commit_result["committed"] = False
                    return 0
                for instance_id, hits in per_instance.items():
                    total += self.record_hits(instance_id, source, hits)
                stored_identity = expected_file_identity
                has_expected_state = (
                    expected_offset is not None
                    or expected_meta is not None
                    or expected_file_identity is not None
                    or expected_size is not None
                )
                if (
                    stored_identity is None
                    and file_path is not None
                    and not has_expected_state
                ):
                    stored_identity = _file_identity(Path(file_path))
                conn.execute(
                    "INSERT INTO ingest_cursor(source_key, offset_bytes, last_ts, "
                    "file_identity, updated_at) VALUES(?,?,?,?,?) "
                    "ON CONFLICT(source_key) DO UPDATE SET "
                    "offset_bytes=excluded.offset_bytes, last_ts=excluded.last_ts, "
                    "file_identity=excluded.file_identity, "
                    "updated_at=excluded.updated_at",
                    (
                        cursor_key,
                        next_offset,
                        last_ts,
                        stored_identity,
                        now_iso(),
                    ),
                )
                conn.execute("COMMIT")
                if commit_result is not None:
                    commit_result["committed"] = True
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return total

    def record_container_batch(
        self,
        instance_id: str,
        pairs: list[tuple[str, AccessHit]],
        cursor_key: str,
    ) -> int:
        """原子完成容器源切换、日志去重、聚合写入与游标推进。

        这样既避免 Caddy→docker logs 的跨源重复计数（BUG-132），也避免
        ``container_seen`` 先提交而聚合失败导致日志永久丢失（BUG-133）。
        """
        if not pairs:
            return 0
        conn = self._conn_or_open()
        new_hits: list[AccessHit] = []
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = conn.execute(
                    "SELECT 1 FROM pageviews WHERE instance_id=? AND source<>'container' LIMIT 1",
                    (instance_id,),
                ).fetchone()
                if changed is not None:
                    self._delete_instance_rows(conn, instance_id)

                for line_hash, hit in pairs:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO container_seen(instance_id, line_hash) VALUES(?,?)",
                        (instance_id, line_hash),
                    )
                    if cur.rowcount > 0:
                        new_hits.append(hit)
                conn.execute(
                    "DELETE FROM container_seen WHERE instance_id=? AND rowid NOT IN "
                    "(SELECT rowid FROM container_seen WHERE instance_id=? "
                    "ORDER BY rowid DESC LIMIT ?)",
                    (instance_id, instance_id, _CONTAINER_SEEN_RETAIN),
                )

                total = self.record_hits(instance_id, "container", new_hits)
                if new_hits:
                    conn.execute(
                        "INSERT INTO ingest_cursor(source_key, offset_bytes, last_ts, "
                        "updated_at) VALUES(?,?,?,?) "
                        "ON CONFLICT(source_key) DO UPDATE SET "
                        "offset_bytes=excluded.offset_bytes, last_ts=excluded.last_ts, "
                        "updated_at=excluded.updated_at",
                        (
                            cursor_key,
                            0,
                            max(_normalize_ts(h.ts) for h in new_hits),
                            now_iso(),
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return total

    def _truncate_detail(self, conn: sqlite3.Connection, instance_id: str) -> None:
        """每实例仅保留最近 N 条明细，防明细表无限膨胀。

        用 ``rowid``（插入顺序单调）而非 ``ts``：同一秒内多条命中时 ``ts`` 重复，
        ``ts NOT IN (...)`` 会把同 ts 的行要么全留要么全删，无法精确截断；
        ``rowid`` 天然唯一，按其倒序留最近 N 条即可。
        """
        conn.execute(
            "DELETE FROM pageview_detail WHERE instance_id=? AND rowid NOT IN "
            "(SELECT rowid FROM pageview_detail WHERE instance_id=? "
            "ORDER BY rowid DESC LIMIT ?)",
            (instance_id, instance_id, _DETAIL_RETAIN),
        )

    # ---- 查询 ----

    def summary(self) -> dict[str, dict[str, Any]]:
        """每个实例的总命中数 / 实例级独立 IP / 最近命中时间 / 来源。

        BUG-089 修复：``uniqueIps`` 不再是"各天 unique_ips 之和"（同一 IP 跨天
        回访会被重复算），改用 ``COUNT(DISTINCT remote)`` 得到真正的实例级独立
        访客数。

        IMP-026 一致性：``uniqueIps`` 改从 ``pageview_ip_stats`` 取行数，与
        :meth:`detail` 返回的 ``uniqueIpList`` 长度定义一致。
        """
        conn = self._conn_or_open()
        with self._lock:
            rows = conn.execute(
                "SELECT instance_id, SUM(hits) AS total, MAX(last_seen) AS last_seen, "
                "source FROM pageviews GROUP BY instance_id"
            ).fetchall()
            ip_rows = conn.execute(
                "SELECT instance_id, COUNT(*) AS ips FROM pageview_ip_stats GROUP BY instance_id"
            ).fetchall()
        ip_map = {r[0]: int(r[1]) for r in ip_rows}
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            iid = r[0]
            out[iid] = {
                "hits": int(r[1] or 0),
                "uniqueIps": ip_map.get(iid, 0),
                "lastSeen": r[2],
                "source": r[3],
            }
        return out

    def detail(self, instance_id: str, *, limit: int = 50) -> dict[str, Any]:
        """单实例详情：按天分布 + 最近明细行 + 数据来源 + 全量独立 IP 列表。"""
        conn = self._conn_or_open()
        with self._lock:
            src_row = conn.execute(
                "SELECT source FROM pageviews WHERE instance_id=? LIMIT 1",
                (instance_id,),
            ).fetchone()
            days = conn.execute(
                "SELECT day, hits, unique_ips FROM pageviews WHERE instance_id=? "
                "ORDER BY day DESC LIMIT 30",
                (instance_id,),
            ).fetchall()
            recent = conn.execute(
                "SELECT ts, method, path, status, remote FROM pageview_detail "
                "WHERE instance_id=? ORDER BY ts DESC LIMIT ?",
                (instance_id, limit),
            ).fetchall()
            ip_rows = conn.execute(
                "SELECT remote, hits, last_seen FROM pageview_ip_stats "
                "WHERE instance_id=? ORDER BY hits DESC, last_seen DESC, remote ASC",
                (instance_id,),
            ).fetchall()
        # IMP-026：本机地址探测只做一次（会派生 tailscale 子进程），不逐 IP 重复
        local_ips = detect_local_ips() if ip_rows else set()
        src = src_row[0] if src_row else None
        return {
            "instanceId": instance_id,
            "source": src,
            "byDay": [
                {"day": d[0], "hits": int(d[1] or 0), "uniqueIps": int(d[2] or 0)} for d in days
            ],
            "recent": [
                {
                    "ts": r[0],
                    "method": r[1],
                    "path": r[2],
                    "status": r[3],
                    "remote": r[4],
                }
                for r in recent
            ],
            "uniqueIpList": [
                {
                    "ip": r[0],
                    "count": int(r[1] or 0),
                    "lastSeen": r[2],
                    "local": is_local_ip(r[0], local_ips) if r[0] else False,
                }
                for r in ip_rows
            ],
        }

    def clear_instance(self, instance_id: str) -> None:
        """清空实例所有浏览量数据（删除实例时调用，避免残留 / 同 ID 复用串数据）。

        游标按稳定 key 精确前缀匹配：``container:<iid>`` 与 ``builtin:<iid>:``。
        ``caddy-shared:static-access`` 是共享游标（多实例共用同一 access log），不随单
        实例删除——历史用 ``%:<iid>%`` 的 LIKE 会把 ``builtin:demo-2:...`` 误伤
        （``:demo`` 是 ``:demo-2`` 的子串）。
        """
        conn = self._conn_or_open()
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._delete_instance_rows(conn, instance_id)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    @staticmethod
    def _delete_instance_rows(conn: sqlite3.Connection, instance_id: str) -> None:
        """在调用方事务内删除单实例的聚合、明细、去重集与独占游标。"""
        conn.execute("DELETE FROM pageviews WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM pageview_detail WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM pageview_ips WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM pageview_ip_stats WHERE instance_id=?", (instance_id,))
        conn.execute("DELETE FROM container_seen WHERE instance_id=?", (instance_id,))
        # 评审-组8：LIKE 段的 `_`/`%` 是通配符（demo_1 会误删 demoX1 的游标）；
        # 改为取全表后按前缀精确过滤删除。
        _rows = conn.execute("SELECT source_key FROM ingest_cursor").fetchall()
        for _r in _rows:
            _key = _r["source_key"] if not isinstance(_r, tuple) else _r[0]
            if str(_key).startswith(f"builtin:{instance_id}:"):
                conn.execute("DELETE FROM ingest_cursor WHERE source_key=?", (_key,))
        conn.execute(
            "DELETE FROM ingest_cursor WHERE source_key=? OR source_key=?",
            (
                f"container:{instance_id}",
                builtin_cursor_key(instance_id),
            ),
        )

@dataclass
class _InstanceSource:
    instance_id: str
    kind: str  # builtin / caddy / container
    alias: str | None = None
    host_port: int | None = None


def _file_identity(path: Path) -> str | None:
    """读取当前文件身份（设备+inode）用于识别轮转/原子替换。

    大小与 mtime 不进入身份：活跃站点持续追加日志时它们必然变化，纳入会
    把正常追加误判为冲突并丢批；截断另由读取时大小 ``expected_size`` 判断。
    """
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_dev}:{st.st_ino}"


@dataclass
class _TailBatch:
    lines: list[str]
    next_offset: int
    # 已消费的轮转归档指纹（写入 ingest_cursor.last_ts），避免同一归档被反复补读。
    cursor_meta: str | None = None
    # H9：读取时的旧游标快照与文件身份，提交时在同一事务内复核。
    expected_offset: int = 0
    expected_meta: str | None = None
    file_identity: str | None = None
    expected_size: int | None = None


_ROTARCH_PREFIX = "rotarch:"
_ROTARCHS_PREFIX = "rotarchs:"


def _archive_fingerprint(archive: Path) -> str:
    """归档身份：文件名 + mtime_ns + 压缩体积，足以区分连续多次轮转。"""
    st = archive.stat()
    return f"{_ROTARCH_PREFIX}{archive.name}:{st.st_mtime_ns}:{st.st_size}"


def _parse_consumed_archives(meta: str | None) -> set[str]:
    """解析 ingest_cursor.last_ts 中已消费的归档指纹集合。"""
    if not meta:
        return set()
    if meta.startswith(_ROTARCHS_PREFIX):
        return {part for part in meta[len(_ROTARCHS_PREFIX) :].split(",") if part}
    if meta.startswith(_ROTARCH_PREFIX):
        return {meta}
    return set()


def _format_consumed_archives(fps: set[str]) -> str | None:
    """序列化已消费归档指纹；空集返回 None。"""
    if not fps:
        return None
    return _ROTARCHS_PREFIX + ",".join(sorted(fps))


def _is_rotarch_meta(meta: str | None) -> bool:
    """是否已写入轮转归档消费指纹（含空集合以外的 rotarch / rotarchs）。"""
    return bool(meta and (meta.startswith(_ROTARCHS_PREFIX) or meta.startswith(_ROTARCH_PREFIX)))


def _cursor_updated_at_ns(updated_at: str | None) -> int | None:
    """把 ingest_cursor.updated_at 解析为 epoch ns；失败返回 None。"""
    if not updated_at:
        return None
    try:
        dt = datetime.fromisoformat(str(updated_at).strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return int(dt.timestamp() * 1_000_000_000)
    except ValueError:
        return None


def _list_rotated_archives(path: Path) -> list[Path]:
    """列出全部轮转归档，按 mtime 升序（最旧在前）。

    Caddy ``roll_size``：``<stem>-<ts>-size.log.gz``；兼容 ``.log.1``。
    """
    candidates = sorted(
        path.parent.glob(f"{path.stem}-*-size{path.suffix}.gz"),
        key=lambda p: p.stat().st_mtime,
    )
    if candidates:
        return candidates
    legacy = path.with_name(path.name + ".1")
    return [legacy] if legacy.is_file() else []


def _find_rotated_archive(path: Path) -> Path | None:
    """兼容旧调用：返回 mtime 最新的一个归档。"""
    archives = _list_rotated_archives(path)
    return archives[-1] if archives else None


def _archive_uncompressed(archive: Path) -> bytes | None:
    """读取归档的未压缩字节：``.gz`` 自动解压，``.log.1`` 原样读。

    解压/读取失败返回 None（由调用方决定重试策略；归档追赶轮中任一失败
    会整轮延后、下轮重试，见 _read_new_lines 的 CHK-158 说明）。
    """
    try:
        if archive.suffix == ".gz":
            with gzip.open(archive, "rb") as fh:
                return fh.read()
        return archive.read_bytes()
    except (OSError, EOFError):
        return None


def _decode_archive_chunk(raw: bytes) -> list[str]:
    """把归档字节切片解码为完整行；尾半行丢弃等下次（归档通常已闭合）。"""
    if not raw:
        return []
    if raw.endswith(b"\n"):
        return raw.decode("utf-8", "replace").splitlines()
    text = raw.decode("utf-8", "replace")
    if "\n" not in text:
        return []
    return text.rsplit("\n", 1)[0].splitlines()


def _read_new_lines(path: Path, cursor_key: str, store: PageviewStore) -> _TailBatch:
    """从游标处读取完整新增行，但不推进游标。

    文件不存在时保留游标并记录缺失代际；被截断（体积小于游标）则重置游标。

    半行保护：写入方可能正写到最后一条行、尚未落 ``\\n``。若把游标推进到
    EOF，下次只会读到这条行的"续写"片段而丢失整行；故末尾无换行时回退到最后
    一个换行处，未完成行留给下次再读。

    轮转补读：未消费归档按 mtime 升序处理。冷启动（offset=0）读齐全部；
    增量路径以「游标所属代际」的最旧可读归档为 pivot 切尾（BUG-431），更旧未
    消费归档整份补入。    消费指纹只收录本轮成功读取的归档（BUG-433）。旧版无
    rotarch meta 的游标：mtime 早于 cursor.updated_at 的盘上归档视为历史已计入
    （BUG-432），写入迁移态而非头比对追赶。任一待读归档解压失败时整轮延后
    （不摄入、不推进游标、不误标短归档），下轮重试（CHK-158）；归档若永久
    损坏，该日志源会暂停计入而非漏计，需人工处理损坏文件。
    """
    offset, meta, updated_at, _stored_identity = store.get_cursor_state(cursor_key)
    initial_offset, initial_meta = offset, meta
    if not path.is_file():
        return _TailBatch(
            [], initial_offset, initial_meta,
            expected_offset=initial_offset, expected_meta=initial_meta,
            file_identity=None, expected_size=None,
        )
    identity = _file_identity(path)
    size = path.stat().st_size
    archived_lines: list[str] = []
    consumed = _parse_consumed_archives(meta)
    all_archives = _list_rotated_archives(path)
    unconsumed = [arch for arch in all_archives if _archive_fingerprint(arch) not in consumed]
    new_meta = meta
    updated_ns = _cursor_updated_at_ns(updated_at)

    # BUG-432：旧游标无 rotarch 且游标仍落在当前文件（size>=offset）时，
    # mtime 早于游标更新的归档是升级前残留——标记迁移态，禁止头比对当新轮转。
    # size<offset 已是截断/轮转，历史过滤不适用。
    recent_unconsumed = list(unconsumed)
    if (
        offset > 0
        and size >= offset
        and not _is_rotarch_meta(meta)
        and updated_ns is not None
        and unconsumed
    ):
        historical: list[Path] = []
        recent_unconsumed = []
        for arch in unconsumed:
            try:
                arch_ns = arch.stat().st_mtime_ns
            except OSError:
                recent_unconsumed.append(arch)
                continue
            if arch_ns < updated_ns:
                historical.append(arch)
            else:
                recent_unconsumed.append(arch)
        if historical:
            new_meta = _format_consumed_archives(
                consumed | {_archive_fingerprint(a) for a in historical}
            )
            consumed = _parse_consumed_archives(new_meta)

    # pivot：游标所属代际 = 未消费中可读且体积 ≥ offset 的最旧一份（BUG-431）。
    pivot: Path | None = None
    pivot_raw: bytes | None = None
    raw_by_arch: dict[Path, bytes | None] = {}
    if offset > 0:
        for arch in recent_unconsumed:  # mtime 升序：最旧优先
            raw = _archive_uncompressed(arch)
            raw_by_arch[arch] = raw
            if raw is not None and len(raw) >= offset:
                pivot, pivot_raw = arch, raw
                break

    need_archive_catchup = False
    if recent_unconsumed and offset == 0:
        need_archive_catchup = True
    elif recent_unconsumed and size < offset:
        need_archive_catchup = True
    elif pivot is not None and pivot_raw is not None:
        try:
            with path.open("rb") as new_fh:
                n = min(64, offset, size, len(pivot_raw))
                need_archive_catchup = pivot_raw[:n] != new_fh.read(n)
        except OSError:
            need_archive_catchup = False
    elif recent_unconsumed and offset > 0 and pivot is None:
        # 游标看似已在当前文件上：仅当全部残留归档均可解压时，才把更短归档
        # 标为历史并继续读当前日志。任一不可解压 → 可能仍有「本应作 pivot」
        # 的代际尚未读到；此时推进游标会漏计新文件前缀，并把短归档误标已
        # 消费（CHK-158 残留 / BUG-438 补完）。
        any_unreadable = False
        migrated: set[str] = set()
        for arch in recent_unconsumed:
            raw = raw_by_arch.get(arch)
            if arch not in raw_by_arch:
                raw = _archive_uncompressed(arch)
                raw_by_arch[arch] = raw
            if raw is None:
                any_unreadable = True
                continue
            migrated.add(_archive_fingerprint(arch))
        if any_unreadable:
            return _TailBatch([], offset, meta, expected_offset=initial_offset, expected_meta=initial_meta, file_identity=identity, expected_size=size)
        if migrated:
            new_meta = _format_consumed_archives(consumed | migrated)

    if need_archive_catchup:
        processed: set[str] = set()
        if offset == 0:
            for arch in recent_unconsumed:
                raw = raw_by_arch.get(arch)
                if arch not in raw_by_arch:
                    raw = _archive_uncompressed(arch)
                    raw_by_arch[arch] = raw
                if raw is None:
                    continue
                archived_lines.extend(_decode_archive_chunk(raw))
                processed.add(_archive_fingerprint(arch))
        else:
            for arch in recent_unconsumed:
                if arch == pivot and pivot_raw is not None:
                    raw = pivot_raw
                else:
                    raw = raw_by_arch.get(arch)
                    if arch not in raw_by_arch:
                        raw = _archive_uncompressed(arch)
                        raw_by_arch[arch] = raw
                if raw is None:
                    continue
                if arch == pivot and offset > 0 and len(raw) >= offset:
                    archived_lines.extend(_decode_archive_chunk(raw[offset:]))
                else:
                    # 评审-组8（复核后撤销）：原疑点"非 pivot 短归档全量重读双计"
                    # 不成立——归档是否已消费由 consumed 指纹集合判定（CHK-158），
                    # "短于 offset" ≠ "已消费"；test_read_new_lines_defers_catchup
                    # 实测短归档是未消费的新代际，跳过反而漏计。维持原语义。
                    archived_lines.extend(_decode_archive_chunk(raw))
                processed.add(_archive_fingerprint(arch))
        # CHK-158：仅当本轮全部待读归档均成功解压，才重置游标、记录指纹并
        # 继续读当前日志；任一失败则整轮延后（不摄入、不推进、不写指纹），
        # 下轮重试。否则失败归档恢复可读后，游标已落在当前文件 EOF，其偏移
        # 会被误用于切该归档前缀（永久漏计），且当前日志因 offset 归零被
        # 重复摄入。失败指纹始终不写入已消费集合（BUG-433）。
        if len(processed) == len(recent_unconsumed):
            offset = 0
            new_meta = _format_consumed_archives(consumed | processed)
        else:
            return _TailBatch([], offset, meta, expected_offset=initial_offset, expected_meta=initial_meta, file_identity=identity, expected_size=size)
    elif size < offset:
        # 评审-组8：文件被无归档方式原地截断（logrotate copytruncate 等）——
        # 游标越过 EOF 后旧实现恒读空批且 offset 不动，截断后新内容永久漏计；
        # 重置游标从头读（配合下方半行保护，最多重读一小段，不双计已摄入行
        # 之外的语义变化：截断本身意味着代际更替）。
        log.warning("游标 %d 越过当前文件大小 %d（疑被原地截断），重置游标重读：%s",
                    offset, size, cursor_key)
        offset = 0
    with path.open("rb") as fh:
        fh.seek(offset)
        new_bytes = fh.read()
    if not new_bytes:
        return _TailBatch(archived_lines, offset, new_meta, expected_offset=initial_offset, expected_meta=initial_meta, file_identity=identity, expected_size=size)
    if not new_bytes.endswith(b"\n"):
        last_nl = new_bytes.rfind(b"\n")
        if last_nl == -1:
            # 尚无任何完整行：不推进游标，等写入方补完换行
            return _TailBatch(archived_lines, offset, new_meta, expected_offset=initial_offset, expected_meta=initial_meta, file_identity=identity, expected_size=size)
        new_bytes = new_bytes[: last_nl + 1]
    return _TailBatch(
        archived_lines + new_bytes.decode("utf-8", "replace").splitlines(),
        offset + len(new_bytes),
        new_meta,
        expected_offset=initial_offset,
        expected_meta=initial_meta,
        file_identity=identity,
        expected_size=size,
    )


def _tail_new_lines(path: Path, cursor_key: str, store: PageviewStore) -> list[str]:
    """兼容性包装：读取新增行并立即推进游标。摄入路径使用延迟提交版本。"""
    batch = _read_new_lines(path, cursor_key, store)
    store.set_cursor(cursor_key, batch.next_offset, batch.cursor_meta)
    return batch.lines


def _line_hash(line: str) -> str:
    """容器日志行的稳定指纹（去重用）。"""
    return hashlib.md5(line.encode("utf-8", "replace")).hexdigest()


def _instance_sources(
    workspace: Workspace, config: Config, registry: Registry
) -> list[_InstanceSource]:
    """枚举所有实例及其访问量数据源类型。"""
    backend = _detect_static_backend(config)
    sources: list[_InstanceSource] = []
    for row in registry.list_instances():
        iid = str(row.get("id"))
        runtime = str(row.get("runtime") or "")
        serving = str(row.get("serving_mode") or "")
        if runtime == "docker-compose":
            # IMP-027：有 Caddy 别名的容器走 caddy 共享日志（真实访客 IP +
            # page 过滤 + __lwa_probe 排除 + 本机标记）；无别名 / 非 caddy 后端
            # 才回退 docker logs（IP 常为网关，近似值）。一实例一源，避免双计。
            alias = _instance_alias(registry, iid)
            if backend == "caddy" and alias:
                sources.append(_InstanceSource(iid, "caddy", alias=alias))
            else:
                sources.append(_InstanceSource(iid, "container"))
        elif serving == "shared-static" or runtime == "shared-static":
            kind = "caddy" if backend == "caddy" else "builtin"
            alias = _instance_alias(registry, iid)
            # IMP-028：无别名的静态站点走 Caddy 直连端口，按 host 端口归属访问量
            port = _static_host_port(registry, iid) if kind == "caddy" else None
            sources.append(_InstanceSource(iid, kind, alias=alias, host_port=port))
    return sources


def _detect_static_backend(config: Config) -> str:
    """与 :meth:`StaticGateway.detect_backend` 一致地判断静态后端。

    仅做 ``shutil.which("caddy")`` PATH 查找（无进程派生），保证 pageviews
    选择的日志源与网关层实际运行的后端一致：配置 caddy 但二进制缺失、或配置
    nginx 等未实现网关时，网关会降级 builtin 写 per-instance ``gateway.log``，
    此处也必须返回 ``builtin``，否则 builtin 的访问量会漏统计（BUG-091）。
    """
    configured = config.staticGateway
    if configured == "builtin":
        return "builtin"
    if configured == "caddy":
        if shutil.which("caddy"):
            return "caddy"
        return "builtin"
    # nginx 等尚未实现的网关：与 detect_backend 一致降级 builtin
    return "builtin"


def _instance_alias(registry: Registry, instance_id: str) -> str | None:
    """实例的路径别名 slug，静态与容器通用（IMP-027 扩展容器）。

    静态实例取 ``static_sites.route_host``（保持既有行为）；未命中再查
    ``containers`` 表，取 ``route_mode='name'`` 的 ``route_host``。容器别名是
    IMP-027 让容器改走 Caddy 日志统计的依据。
    """
    try:
        row = registry.get_static_site(instance_id)
    except Exception:  # noqa: BLE001
        row = None
    if row:
        alias = str(row.get("route_host") or row.get("path_alias") or "")
        if alias:
            return alias
    # IMP-027：容器实例的别名（仅 name 模式才有 /<alias>/ 路由）
    try:
        crow = registry.get_container(instance_id)
    except Exception:  # noqa: BLE001
        crow = None
    if crow and crow.get("route_mode") == "name":
        return str(crow.get("route_host") or "") or None
    return None


def _static_host_port(registry: Registry, instance_id: str) -> int | None:
    """静态实例对外端口（``static_sites.host_port``）。

    IMP-028：无路径别名的静态站点由 Caddy 直连端口伺服，其访问日志的
    ``request.host`` 含端口，据此把访问归属到实例。
    """
    try:
        row = registry.get_static_site(instance_id)
    except Exception:  # noqa: BLE001
        return None
    if not row:
        return None
    raw = row.get("host_port")
    try:
        return int(raw) if raw is not None else None
    except (ValueError, TypeError):
        return None


def ingest_all(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    store: PageviewStore,
) -> None:
    """惰性摄入所有实例的新增访问行（IMP-024）。

    逐实例分流到对应解析器；任何单实例失败只记 DEBUG 并跳过。Caddy 共享
    access log 在此处统一解析一次，再按别名前缀归属。

    进程内串行（:data:`_ingest_lock`）：避免并发请求读到同一游标重复摄入。
    """
    with _ingest_lock:
        sources = _instance_sources(workspace, config, registry)
        alias_to_id: dict[str, str] = {}
        port_to_id: dict[int, str] = {}

        # 1. Caddy 共享 access log（统一入口块 :8080 + 直连端口站点写入）
        #    有别名 → 按 /<alias>/ 前缀归属；无别名直连端口 → 按 host 端口归属（IMP-028）
        caddy_log = workspace.root / ACCESS_LOG_REL
        if caddy_log.is_file():
            for s in sources:
                if s.kind != "caddy":
                    continue
                if s.alias:
                    alias_to_id["/" + s.alias] = s.instance_id
                if s.host_port:
                    # BUG-415：有别名的实例也要进 port_to_id，否则其「直连端口访问」
                    # （host:port/，path 无别名前缀）会因两个映射都匹配不上而被丢弃。
                    # 别名前缀匹配优先（命中后端口匹配被短路），不会双计。
                    port_to_id[s.host_port] = s.instance_id
            if alias_to_id or port_to_id:
                _ingest_caddy_shared(workspace, caddy_log, alias_to_id, port_to_id, store, sources)

        # 2. 逐实例：builtin gateway.log + container docker logs
        for s in sources:
            try:
                if s.kind == "builtin":
                    _ingest_builtin(workspace, s, store)
                elif s.kind == "container":
                    _ingest_container(workspace, registry, s, store)
            except Exception as exc:  # noqa: BLE001 — 单实例失败不阻断
                log.debug("摄入 %s 浏览量失败：%s", s.instance_id, exc)


def _ingest_builtin(workspace: Workspace, src: _InstanceSource, store: PageviewStore) -> None:
    log_path = workspace.app_logs(src.instance_id) / "gateway.log"
    cursor_key = builtin_cursor_key(src.instance_id)
    for _attempt in range(5):
        batch = _read_new_lines(log_path, cursor_key, store)
        hits = [h for h in (parse_clf_line(ln) for ln in batch.lines) if h]
        commit: dict[str, bool] = {}
        store.record_file_batch(
            {src.instance_id: hits},
            "builtin",
            cursor_key,
            batch.next_offset,
            last_ts=batch.cursor_meta,
            expected_offset=batch.expected_offset,
            expected_meta=batch.expected_meta,
            expected_file_identity=batch.file_identity,
            expected_size=batch.expected_size,
            file_path=log_path,
            commit_result=commit,
        )
        if commit.get("committed", True):
            return
        log.debug("builtin 游标 %s 已被并发推进，丢弃旧批次并重读", cursor_key)
    log.warning("builtin 游标 %s 连续提交冲突，重试耗尽，本批留待下轮重读", cursor_key)


def _port_from_host(host: str) -> int | None:
    """从 Caddy ``request.host`` 取端口（如 10.0.0.1:18000 / [::1]:18000）；无则 None。"""
    if not host or ":" not in host:
        return None
    try:
        return int(host.rsplit(":", 1)[-1])
    except (ValueError, TypeError):
        return None


def _ingest_caddy_shared(
    workspace: Workspace,
    log_path: Path,
    alias_to_id: dict[str, str],
    port_to_id: dict[int, str],
    store: PageviewStore,
    sources: list[_InstanceSource],
) -> None:
    """解析 Caddy 共享 access log，按 ``/<alias>/`` 前缀或直连端口归属到实例。

    有路径别名的实例（统一入口块 :8080）按请求路径前缀路由并剥前缀；
    无别名的静态站点（直连端口伺服）按 ``request.host`` 端口归属（IMP-028）。
    """
    cursor_key = caddy_shared_cursor_key()
    prefixes = sorted(alias_to_id.keys(), key=len, reverse=True)
    for _attempt in range(5):
        batch = _read_new_lines(log_path, cursor_key, store)
        per_instance: dict[str, list[AccessHit]] = defaultdict(list)
        for ln in batch.lines:
            hit = parse_caddy_json_line(ln)
            if hit is None:
                continue
            matched_id: str | None = None
            stripped = hit.path
            # 评审-组8：`/demo?x=1`（根路径带 query）此前不等于 /demo 也不以 /demo/
            # 开头而丢弃；归属判定用剥 query 的路径，前缀剥除仍用原 path。
            path_no_query = hit.path.split("?", 1)[0]
            for pfx in prefixes:
                if path_no_query == pfx or path_no_query.startswith(pfx + "/"):
                    # IMP-027：剥掉 /<alias> 前缀（query 保留），分类器看到 app 相对路径；
                    # 否则 /alias/api/data 不命中裸 /api/ 规则、又无扩展名 → 误算为 page。
                    stripped = hit.path[len(pfx) :] or "/"
                    matched_id = alias_to_id[pfx]
                    break
            if matched_id is None and port_to_id:
                # IMP-028：无别名的直连端口站点，按 request.host 端口归属
                port = _port_from_host(hit.host)
                if port is not None and port in port_to_id:
                    matched_id = port_to_id[port]
            if matched_id is not None:
                per_instance[matched_id].append(
                    AccessHit(hit.ts, hit.method, stripped, hit.status, hit.remote)
                )
        commit: dict[str, bool] = {}
        store.record_file_batch(
            per_instance,
            "caddy",
            cursor_key,
            batch.next_offset,
            last_ts=batch.cursor_meta,
            expected_offset=batch.expected_offset,
            expected_meta=batch.expected_meta,
            expected_file_identity=batch.file_identity,
            expected_size=batch.expected_size,
            file_path=log_path,
            commit_result=commit,
        )
        if commit.get("committed", True):
            return
        log.debug("caddy 共享游标 %s 已被并发推进，丢弃旧批次并重读", cursor_key)
    log.warning("caddy 共享游标 %s 连续提交冲突，重试耗尽，本批留待下轮重读", cursor_key)


def _ingest_container(
    workspace: Workspace,
    registry: Registry,
    src: _InstanceSource,
    store: PageviewStore,
) -> None:
    """尽力摄入容器实例访问行（docker compose logs，近 N 行 + since 游标）。

    BUG-088 修复：``--since`` 直接用完整 ``last_ts``（RFC3339），不再截到日——
    否则同一天再次摄入会把当天旧日志整日重拉。docker ``--since`` 边界对上一秒
    的行会重复返回，故再用 ``container_seen`` 按原始行哈希去重，保证至多一次。
    """
    from local_webpage_access.docker_runtime import DockerRuntime

    if not DockerRuntime.is_available():
        return
    runtime = DockerRuntime(workspace, registry)
    cursor_key = f"container:{src.instance_id}"
    _, last_ts = store.get_cursor(cursor_key)
    since = last_ts  # 完整 RFC3339，不再截到日
    try:
        text = runtime.logs(src.instance_id, tail=_DOCKER_LOG_TAIL, since=since)
    except Exception as exc:  # noqa: BLE001
        log.debug("读取容器 %s 日志失败：%s", src.instance_id, exc)
        return
    raw_lines = text.splitlines()
    pairs: list[tuple[str, AccessHit]] = []
    for ln in raw_lines:
        h = parse_container_log_line(ln)
        if h is not None:
            pairs.append((_line_hash(ln), h))
    if not pairs:
        return
    store.record_container_batch(src.instance_id, pairs, cursor_key)


def clear_instance_pageviews(workspace: Workspace, instance_id: str) -> None:
    """删除实例时清空其浏览量数据（BUG-090 / BUG-363）。

    复用进程内共享 :class:`PageviewStore`，避免临时连接与管理页单例并发写
    同一 ``pageviews.db`` 触发 ``database is locked``。任何异常只记 DEBUG，
    绝不阻断实例删除主流程。CLI 与管理页两条删除路径都应调用此函数。
    """
    try:
        store = PageviewStore.shared_for_workspace(workspace)
        store.clear_instance(instance_id)
    except Exception as exc:  # noqa: BLE001
        log.debug("清理实例 %s 浏览量失败（忽略）：%s", instance_id, exc)


__all__ = [
    "PAGEVIEW_DB_FILENAME",
    "ACCESS_LOG_REL",
    "AccessHit",
    "PageviewStore",
    "clear_instance_pageviews",
    "parse_clf_line",
    "parse_caddy_json_line",
    "parse_container_log_line",
    "ingest_all",
]
