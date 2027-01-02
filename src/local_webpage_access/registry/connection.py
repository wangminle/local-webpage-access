"""SQLite 连接管理与 schema 迁移。

- 连接默认启用 WAL 模式，适合 daemon 与 CLI 交替访问。
- 迁移基于 ``schema_version`` 表，按版本号顺序执行 DDL。
- DDL 对应 V1 设计说明第 9 节的七张表。
"""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from local_webpage_access.errors import RegistryError
from local_webpage_access.logging import get_logger

log = get_logger("registry")

CURRENT_SCHEMA_VERSION = 11
# 可见范围模型引入版本：<=8 为旧模型，9 起为新模型。与 CURRENT 解耦，
# 避免后续新增列/表（如 v10）时误把已有 v9 新模型工作区降级为旧模型。
VISIBILITY_SCHEMA_VERSION = 9

# ---- DDL --------------------------------------------------------------------

_SCHEMAS: dict[int, list[str]] = {
    1: [
        # 版本记录
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version     INTEGER PRIMARY KEY,
            applied_at  TEXT NOT NULL
        )
        """,
        # 实例主表
        """
        CREATE TABLE IF NOT EXISTS instances (
            id                     TEXT PRIMARY KEY,
            name                   TEXT NOT NULL,
            version                TEXT NOT NULL,
            kind                   TEXT NOT NULL,
            runtime                TEXT NOT NULL,
            serving_mode           TEXT NOT NULL,
            resource_profile       TEXT NOT NULL DEFAULT 'small',
            stack_json             TEXT NOT NULL DEFAULT '[]',
            has_database           INTEGER NOT NULL DEFAULT 0,
            database_type          TEXT,
            database_json          TEXT,
            desired_state          TEXT NOT NULL DEFAULT 'stopped',
            status                 TEXT NOT NULL DEFAULT 'pending',
            app_path               TEXT,
            source_zip_path        TEXT,
            created_at             TEXT NOT NULL,
            updated_at             TEXT NOT NULL,
            last_started_at        TEXT,
            last_health_check_at   TEXT,
            last_error             TEXT
        )
        """,
        # 容器配置
        """
        CREATE TABLE IF NOT EXISTS containers (
            instance_id     TEXT PRIMARY KEY REFERENCES instances(id) ON DELETE CASCADE,
            compose_project TEXT NOT NULL,
            service_name    TEXT NOT NULL DEFAULT 'app',
            image           TEXT,
            image_id        TEXT,
            container_id    TEXT,
            internal_port   INTEGER,
            host_port       INTEGER,
            route_mode      TEXT NOT NULL DEFAULT 'port',
            route_host      TEXT,
            compose_path    TEXT,
            dockerfile_path TEXT,
            memory_limit    TEXT,
            cpu_limit       TEXT
        )
        """,
        # 静态站点
        """
        CREATE TABLE IF NOT EXISTS static_sites (
            instance_id          TEXT PRIMARY KEY REFERENCES instances(id) ON DELETE CASCADE,
            root_path            TEXT NOT NULL DEFAULT 'public',
            gateway              TEXT NOT NULL DEFAULT 'caddy',
            route_mode           TEXT NOT NULL DEFAULT 'port',
            host_port            INTEGER,
            route_host           TEXT,
            gateway_config_path  TEXT,
            enabled              INTEGER NOT NULL DEFAULT 1
        )
        """,
        # 端口占用
        """
        CREATE TABLE IF NOT EXISTS ports (
            port         INTEGER PRIMARY KEY,
            instance_id  TEXT NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
            status       TEXT NOT NULL DEFAULT 'allocated',
            created_at   TEXT NOT NULL
        )
        """,
        # 事件
        """
        CREATE TABLE IF NOT EXISTS events (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            instance_id  TEXT REFERENCES instances(id) ON DELETE CASCADE,
            event_type   TEXT NOT NULL,
            message      TEXT NOT NULL,
            created_at   TEXT NOT NULL
        )
        """,
        # 构建记录
        """
        CREATE TABLE IF NOT EXISTS builds (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            instance_id    TEXT NOT NULL REFERENCES instances(id) ON DELETE CASCADE,
            status         TEXT NOT NULL,
            started_at     TEXT,
            finished_at    TEXT,
            log_path       TEXT,
            error_summary  TEXT
        )
        """,
        # 资源快照
        """
        CREATE TABLE IF NOT EXISTS resources (
            instance_id          TEXT PRIMARY KEY REFERENCES instances(id) ON DELETE CASCADE,
            source_size_bytes    INTEGER,
            public_size_bytes    INTEGER,
            data_size_bytes      INTEGER,
            image_size_bytes     INTEGER,
            last_memory_bytes    INTEGER,
            last_cpu_percent     REAL,
            updated_at           TEXT NOT NULL
        )
        """,
        # 常用索引
        "CREATE INDEX IF NOT EXISTS idx_instances_status ON instances(status)",
        "CREATE INDEX IF NOT EXISTS idx_events_instance ON events(instance_id)",
        "CREATE INDEX IF NOT EXISTS idx_builds_instance ON builds(instance_id)",
        "CREATE INDEX IF NOT EXISTS idx_ports_instance ON ports(instance_id)",
    ],
    # IMP-033 / 033.02：观测态与最后可信状态（兼容保留 status）
    2: [
        "ALTER TABLE instances ADD COLUMN observed_state TEXT",
        "ALTER TABLE instances ADD COLUMN observation_error TEXT",
        "ALTER TABLE instances ADD COLUMN last_trusted_state TEXT",
        "ALTER TABLE instances ADD COLUMN last_observed_at TEXT",
        "ALTER TABLE instances ADD COLUMN runtime_access TEXT",
    ],
    # AGC-W05：Agent 协作存储——工作区稳定身份、部署计划、持久操作。
    # 不在既有 builds 表混装业务 operation（设计 §4.2）：一次 deploy 的
    # operationId 与 buildToken 在 agent_operations 内关联保存。
    3: [
        """
        CREATE TABLE IF NOT EXISTS workspace_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_plans (
            plan_id            TEXT PRIMARY KEY,
            principal_id       TEXT NOT NULL,
            workspace_id       TEXT NOT NULL,
            intent             TEXT NOT NULL,
            source_json        TEXT NOT NULL,
            source_digest      TEXT NOT NULL,
            target_instance_id TEXT,
            expected_revision  INTEGER,
            display_name       TEXT,
            options_json       TEXT NOT NULL DEFAULT '{}',
            policy_version     TEXT NOT NULL,
            request_hash       TEXT NOT NULL,
            created_at         TEXT NOT NULL,
            expires_at         TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_operations (
            operation_id       TEXT PRIMARY KEY,
            principal_id       TEXT NOT NULL,
            workspace_id       TEXT NOT NULL,
            action             TEXT NOT NULL,
            target_instance_id TEXT,
            request_hash       TEXT NOT NULL,
            idempotency_key    TEXT NOT NULL,
            plan_id            TEXT,
            status             TEXT NOT NULL,
            phase              TEXT,
            created_at         TEXT NOT NULL,
            updated_at         TEXT NOT NULL,
            worker_identity    TEXT,
            lease_until        TEXT,
            build_token        TEXT,
            result_json        TEXT,
            error_json         TEXT,
            UNIQUE (principal_id, workspace_id, idempotency_key)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_agent_operations_plan ON agent_operations(plan_id)",
    ],
    # AGC-W08/W09：实例 revision CAS；计划落盘风险与能力缺口。
    4: [
        "ALTER TABLE instances ADD COLUMN revision INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE agent_plans ADD COLUMN risks_json TEXT NOT NULL DEFAULT '{}'",
        "ALTER TABLE agent_plans ADD COLUMN required_capabilities_json TEXT NOT NULL DEFAULT '[]'",
    ],
    # AGC-W10/W11：操作请求载荷持久化（worker 执行/恢复所需）；按状态轮询索引。
    5: [
        "ALTER TABLE agent_operations ADD COLUMN payload_json TEXT",
        "CREATE INDEX IF NOT EXISTS idx_agent_operations_status ON agent_operations(status)",
    ],
    # S2-02 / BUG-750 / #57-2（D4）：操作态 lastOperation 持久化。
    # 实例 status 只由观测决定；构建/排队/验证结果写该 JSON 列（形状同
    # manifest.lastOperation：{kind, status, buildId, startedAt, finishedAt,
    # error, source}），与 stack_json 同为单列 JSON 先例。
    6: [
        "ALTER TABLE instances ADD COLUMN last_operation_json TEXT",
    ],
    # S3-01 / DEV-157 / issue #51 远期（D8）：镜像版本留档。成功构建打
    # ``lwa-<id>-app:b<build_id>`` 标签后，把镜像引用、镜像 ID、源码哈希与
    # 生成物快照路径（apps/<id>/docker/builds/<build_id>/）回写到对应行，
    # 供 ``lwa versions`` / 有限回滚 / GC 使用。全部为可空列，存量行不受影响。
    7: [
        "ALTER TABLE builds ADD COLUMN image_ref TEXT",
        "ALTER TABLE builds ADD COLUMN image_id TEXT",
        "ALTER TABLE builds ADD COLUMN source_hash TEXT",
        "ALTER TABLE builds ADD COLUMN config_snapshot TEXT",
    ],
    # S3-04 / DEV-160 / issue #59：事件记录发起方（cli/manager/daemon/agent），
    # 操作时间线据此标注来源。存量事件为 NULL，时间线显示为「未知来源」。
    8: [
        "ALTER TABLE events ADD COLUMN source TEXT",
    ],
    # W01（可见范围首版）：稳定实例身份、私网/公网授权绑定、操作阶段与撤回资源保留。
    # 这些表不对 instances 建外键：实例删除后墓碑与保留记录仍保留供审计/防复用。
    9: [
        """
        CREATE TABLE IF NOT EXISTS visibility_identities (
            instance_id         TEXT PRIMARY KEY,
            identity            TEXT NOT NULL UNIQUE,
            workspace_id        TEXT NOT NULL,
            source_identity     TEXT,
            private_scope_json  TEXT NOT NULL DEFAULT '[]',
            public_mode         TEXT CHECK (public_mode IS NULL OR public_mode IN ('direct','loopback')),
            policy_revision     INTEGER NOT NULL DEFAULT 1,
            route_version       INTEGER NOT NULL DEFAULT 0,
            operation_stage     TEXT NOT NULL DEFAULT 'stable',
            state               TEXT NOT NULL DEFAULT 'active'
                                CHECK (state IN ('active','deleted','retracted_pending','migrating','recovery_required')),
            created_at          TEXT NOT NULL,
            updated_at          TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS visibility_grants (
            grant_id          TEXT PRIMARY KEY,
            workspace_id      TEXT NOT NULL,
            instance_id       TEXT NOT NULL,
            instance_identity TEXT NOT NULL,
            scope             TEXT NOT NULL CHECK (scope IN ('lan','tailscale','public')),
            public_mode       TEXT CHECK (public_mode IS NULL OR public_mode IN ('direct','loopback')),
            protocol          TEXT NOT NULL DEFAULT 'http',
            address_family    TEXT CHECK (address_family IS NULL OR address_family IN ('ipv4','ipv6')),
            listen_host       TEXT,
            listen_port       INTEGER,
            status            TEXT NOT NULL DEFAULT 'active'
                              CHECK (status IN ('pending','active','revoking','revoked')),
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL,
            CHECK (
                (scope = 'public' AND public_mode IS NOT NULL)
                OR (scope <> 'public' AND public_mode IS NULL)
            )
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_visibility_grants_binding
            ON visibility_grants(
                instance_identity,
                scope,
                COALESCE(public_mode, ''),
                COALESCE(listen_host, ''),
                COALESCE(listen_port, 0)
            ) WHERE status IN ('pending','active','revoking')
        """,
        """
        CREATE TABLE IF NOT EXISTS visibility_operations (
            operation_id      TEXT PRIMARY KEY,
            workspace_id      TEXT NOT NULL,
            kind              TEXT NOT NULL,
            instance_id       TEXT,
            instance_identity TEXT,
            request_hash      TEXT NOT NULL,
            payload_json      TEXT NOT NULL,
            stage             TEXT NOT NULL,
            status            TEXT NOT NULL
                              CHECK (status IN ('pending','running','succeeded','failed','rejected','rolled_back')),
            expected_revision INTEGER,
            result_json       TEXT,
            error_json        TEXT,
            created_at        TEXT NOT NULL,
            updated_at        TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS visibility_reservations (
            port                 INTEGER NOT NULL,
            address_family       TEXT NOT NULL DEFAULT 'ipv4',
            listen_host          TEXT NOT NULL DEFAULT '',
            instance_id          TEXT NOT NULL,
            instance_identity    TEXT,
            alias                TEXT NOT NULL DEFAULT '',
            purpose              TEXT NOT NULL DEFAULT 'public',
            reason               TEXT NOT NULL,
            state                TEXT NOT NULL DEFAULT 'reserved'
                                 CHECK (state IN ('reserved','released')),
            reserved_at          TEXT NOT NULL,
            released_at          TEXT,
            release_confirmed_by TEXT,
            release_reason       TEXT,
            PRIMARY KEY (port, address_family, listen_host, alias)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_visibility_reservations_instance ON visibility_reservations(instance_id)",
        "CREATE INDEX IF NOT EXISTS idx_visibility_operations_instance ON visibility_operations(instance_id)",
    ],
    # M22（状态观测与错误分离）：观测错误的可公开说明独立保存，避免覆盖
    # 最近一次部署/操作失败原因；观测恢复只清理观测自身留下的错误。
    10: [
        "ALTER TABLE instances ADD COLUMN observation_message TEXT",
    ],
    # M13/B10（异步回调持久化期望版本）：区分合法幂等重放与错参/乱序回调。
    11: [
        "ALTER TABLE visibility_operations ADD COLUMN expected_route_version INTEGER",
    ],
}


# ---- 连接 -------------------------------------------------------------------


def connect(db_path: Path, *, wal: bool = True) -> sqlite3.Connection:
    """创建并配置 SQLite 连接（WAL + 外键 + Row 工厂）。

    ``wal=False`` 用于旧模型工作区：不得因打开数据库而切换日志模式或生成
    ``-wal`` 旁路文件，避免破坏旧版只读/迁移预览契约。
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path),
        check_same_thread=False,
        isolation_level=None,  # 手动事务
    )
    conn.row_factory = sqlite3.Row
    # BUG-363：显式 busy_timeout，避免与 pageviews 等并发写时立即抛 database is locked。
    # 必须在 journal_mode=WAL 之前设置：并发首次打开/切 WAL 时该 PRAGMA 同样会
    # 争用写锁，若先切 WAL 尚未启用 busy 等待，会在启动瞬间直接抛 locked。
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    if wal:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                break
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" not in msg and "busy" not in msg) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """事务上下文：成功 commit，异常 rollback。"""
    lock = _get_lock(conn)
    with lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield conn
            conn.execute("COMMIT")
        except Exception:
            # 评审-组7：COMMIT 失败后事务可能已不存在，裸 ROLLBACK 再抛会
            # 掩盖原始异常（磁盘 I/O 等）；抑制回滚失败、保留原错误上抛。
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise


# 每个连接绑定一个锁，避免同连接并发写。
# sqlite3.Connection 既不可弱引用、也不可 setattr，故用 id(conn) 字典。
# 实践中每个 Registry 长持一个连接，条目≈活跃 Registry；短生命周期测试
# 场景下泄漏有限，可接受（无法用 WeakKeyDictionary / 实例属性）。
_LOCKS: dict[int, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _get_lock(conn: sqlite3.Connection) -> threading.RLock:
    key = id(conn)
    with _LOCKS_GUARD:
        if key not in _LOCKS:
            _LOCKS[key] = threading.RLock()
        return _LOCKS[key]


def release_connection_lock(conn: sqlite3.Connection) -> None:
    """连接关闭时清理对应锁条目，避免 ``_LOCKS`` 无限增长。"""
    key = id(conn)
    with _LOCKS_GUARD:
        _LOCKS.pop(key, None)


@contextmanager
def locked_connection(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """串行化同一 SQLite 连接上的所有访问（读/写）。

    ``transaction()`` 已用连接级锁保护写事务；裸 ``conn.execute`` 读操作
    也必须走此锁，否则管理页多线程并发 ``/api/stats`` + ``/api/instances``
    时会触发 ``InterfaceError`` 并把运行中实例误判为 stopped（BUG-052）。
    """
    with _get_lock(conn):
        yield conn


# ---- 迁移 -------------------------------------------------------------------


def get_schema_version(conn: sqlite3.Connection) -> int:
    """读取当前 schema 版本；未初始化时返回 0。"""
    try:
        row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    except sqlite3.OperationalError:
        return 0
    if row is None or row["v"] is None:
        return 0
    return int(row["v"])


LEGACY_SCHEMA_VERSION = 8


def migrate(conn: sqlite3.Connection, *, target_version: int | None = None) -> int:
    """执行所有待应用的迁移，返回应用后的版本号。

    旧模型工作区以 ``target_version=LEGACY_SCHEMA_VERSION`` 退化到可见范围 v9
    之前的基础 schema：不自动创建新模型表，也不触发后续迁移预览阻塞。
    """
    from local_webpage_access.logging import now_iso

    target = max(_SCHEMAS) if target_version is None else min(int(target_version), max(_SCHEMAS))
    while True:
        applied: list[int] = []
        with transaction(conn) as tx:
            # BUG-294：版本读取必须在 BEGIN IMMEDIATE 之后；否则两个进程都读到
            # 旧版本，后获得写锁者会重复执行 ALTER TABLE。
            current = get_schema_version(tx)
            if current >= target:
                log.debug("schema 已是最新版本 %d", current)
                return current
            if current == 0:
                # 全新空库在单事务内批量应用 v1..target（10 次提交收敛为 1 次，等价且更原子）。
                ts = now_iso()
                for version in range(1, target + 1):
                    for stmt in _SCHEMAS[version]:
                        tx.execute(stmt)
                    tx.execute(
                        "INSERT OR REPLACE INTO schema_version(version, applied_at) VALUES (?, ?)",
                        (version, ts),
                    )
                    applied.append(version)
            else:
                version = current + 1
                for stmt in _SCHEMAS[version]:
                    tx.execute(stmt)
                # schema_version 表在 v1 第一批 DDL 中创建
                tx.execute(
                    "INSERT OR REPLACE INTO schema_version(version, applied_at) VALUES (?, ?)",
                    (version, now_iso()),
                )
                applied.append(version)
        for version in applied:
            log.info("已应用 schema 迁移到版本 %d", version)
        if applied and applied[-1] >= target:
            return applied[-1]


def init_db(
    db_path: Path, *, wal: bool = True, target_version: int | None = None
) -> sqlite3.Connection:
    """连接数据库并迁移到指定版本（默认最新）。"""
    conn: sqlite3.Connection | None = None
    try:
        conn = connect(db_path) if wal else connect(db_path, wal=False)
        migrate(conn, target_version=target_version)
    except (OSError, sqlite3.Error) as exc:
        if conn is not None:
            release_connection_lock(conn)  # 评审-组7：与 Registry.close 对齐，防 _LOCKS 泄漏
            conn.close()
        # BUG-316：包装原生 sqlite3/OSError，附路径与排查建议，避免 traceback 直抛用户。
        raise RegistryError(
            f"数据库初始化失败：{exc}；请检查路径权限、磁盘空间与是否被其他进程占用",
            path=str(db_path),
        ) from exc
    assert conn is not None
    return conn


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "VISIBILITY_SCHEMA_VERSION",
    "LEGACY_SCHEMA_VERSION",
    "connect",
    "transaction",
    "get_schema_version",
    "migrate",
    "init_db",
]
