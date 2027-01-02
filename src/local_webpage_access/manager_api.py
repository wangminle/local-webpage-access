"""管理页后端 API（WBS-22）。

基于 FastAPI，提供管理页所需的数据与操作接口：

* ``GET  /api/stats``            —— 顶部统计（WBS-22.05/06）
* ``GET  /api/instances``        —— 实例列表（WBS-22.03）
* ``GET  /api/instances/{id}``   —— 实例详情（WBS-22.04）
* ``GET  /api/instances/{id}/logs?category=&tail=``（WBS-22.07）
* ``GET  /api/instances/{id}/resources``
* ``POST /api/instances/{id}/{start|stop|restart|rebuild}``（WBS-22.08）
* ``POST /api/instances/{id}/recover``             —— 一键恢复（DEV-043）
* ``POST /api/instances/{id}/remove``              —— 移除实例（IMP-019）
* ``GET  /api/pending``          —— pending / 导入队列（WBS-22.09）
* ``GET  /api/port-pool``        —— 端口池占用（WBS-22.10）
* ``GET  /api/redundant``        —— 冗余实例列表（IMP-019 / WBS-22.13）
* ``POST /api/redundant/remove`` —— 批量移除冗余实例（IMP-019 / WBS-22.13）
* ``GET  /api/health``           —— 轻量存活（能力片段来自启动缓存，BUG-254）
* ``GET  /api/capability``       —— 鉴权能力报告（``?refresh=true`` 同步重探）

所有 ``/api/*`` 路由（除 ``/api/health`` 外）都要求 API token（WBS-22.12）。
静态资源（管理页前端）由 ``/`` 托管（WBS-22.02），前端实现在 WBS-23。

设计要点：

* **复用 lifecycle**：start/stop/restart/rebuild 直接调用
  :mod:`local_webpage_access.lifecycle` 的同名函数，确保管理页操作与 CLI 走同一套
  逻辑（验收标准 3）。
* **WAL + 单连接**：registry 在 manager 进程内打开一个连接，借助 SQLite WAL
  与 :func:`~local_webpage_access.registry.connection.transaction` 的连接级锁，
  跨请求线程安全共享（验收标准 3 的并发前提）。
* **错误格式**：统一 ``{"error": {"code": "...", "message": "..."}}``（WBS-22.11）。
"""

from __future__ import annotations

import contextlib
import hmac
import ipaddress
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from local_webpage_access.capability import (
    CAPABILITY_RETRY_BACKOFF_BASE,
    CAPABILITY_RETRY_BACKOFF_MAX,
    next_capability_probe_delay,
)
from local_webpage_access.config import MANAGER_TLS_PORT_DEFAULT, Config
from local_webpage_access.errors import (
    BuildError,
    ConfigError,
    DataNonemptyError,
    DestructiveBuildHooksError,
    DirectoryPickerError,
    DockerError,
    FolderSourceError,
    GatewayError,
    GitSourceError,
    HostingError,
    LifecycleError,
    LwaError,
    PathError,
    PortError,
    RecognitionError,
    RegistryError,
    SchemaError,
    ZipImportError,
)
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry

log = get_logger("manager")

MANAGER_API_VERSION = "1"

# ---- 常量 -------------------------------------------------------------------

TOKEN_FILENAME = "manager-token.json"  # 相对 run/
AGENT_TOKEN_FILENAME = "agent-token.json"  # 相对 run/：受限 Agent/MCP 凭据，不能调用管理写 API
MANAGER_STATIC_DIR = "manager_static"  # 相对包目录
# BUG-379：首次延后刷新（等 gateway 晚于 manager 就绪），之后周期刷新完整能力。
# 默认 300s 与 §23 / gateway 前台周期同量级，降低 Docker/Caddy 子进程开销。
_CAPABILITY_INITIAL_DELAY = 15.0
_CAPABILITY_REFRESH_INTERVAL = 300.0
_CAPABILITY_STOP_JOIN_TIMEOUT = 2.0
_CAPABILITY_ERROR_LOG_INTERVAL = 300.0
# issue #29：短退避缺省与 capability.CAPABILITY_RETRY_BACKOFF_* 对齐。
_CAPABILITY_RETRY_BASE = CAPABILITY_RETRY_BACKOFF_BASE
_CAPABILITY_RETRY_MAX = CAPABILITY_RETRY_BACKOFF_MAX


def _capability_fragment_docker_pending(frag: Any) -> bool:
    """能力片段中 Docker 相关字段是否仍未就绪（issue #29 短退避快探判据）。

    同时看 manager 自身探测（dockerAccess/managerDockerAccess）与合并进来的
    daemon 磁盘缓存（daemonDockerAccess）：后者仍 unavailable 时 manager 需
    短间隔重读，等 daemon 快探收敛。
    """
    from local_webpage_access.capability import docker_state_pending

    if not isinstance(frag, dict):
        return False
    caps = frag.get("capabilities")
    if not isinstance(caps, dict):
        return False
    return any(
        docker_state_pending(caps.get(key))
        for key in ("dockerAccess", "managerDockerAccess", "daemonDockerAccess")
    )


# ---- token 机制（WBS-22.12）-------------------------------------------------


def token_path(workspace: Workspace) -> Path:
    """token 文件路径：``run/manager-token.json``。"""
    return workspace.run / TOKEN_FILENAME


_CREDENTIAL_LOCKS_GUARD = threading.Lock()
_CREDENTIAL_THREAD_LOCKS: dict[tuple[str, str], threading.RLock] = {}


def _credential_thread_lock(workspace: Workspace, kind: str) -> threading.RLock:
    key = (str(Path(workspace.root).resolve()), kind)
    with _CREDENTIAL_LOCKS_GUARD:
        lock = _CREDENTIAL_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _CREDENTIAL_THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _credential_lock(workspace: Workspace, kind: str):
    """按凭据类型（manager/agent）串行化读、生成与替换，进程内 + 跨进程。"""
    from local_webpage_access.file_lock import (
        ensure_lockable,
        release_exclusive,
        try_acquire_exclusive,
    )

    thread_lock = _credential_thread_lock(workspace, kind)
    with thread_lock:
        lock_name = f"{kind}-credential.lock"
        path = workspace.run / lock_name
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            ensure_lockable(fd)
            deadline = time.monotonic() + 10.0
            while True:
                try:
                    try_acquire_exclusive(fd)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("等待凭据锁超时") from None
                    time.sleep(0.02)
            yield
        finally:
            release_exclusive(fd)
            with contextlib.suppress(OSError):
                os.close(fd)


def _ensure_token_locked(workspace: Workspace) -> str:
    import json

    path = token_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            token = str(data.get("token", "")).strip()
            if token:
                return token
        except (OSError, ValueError):
            pass  # 损坏则重新生成
    return _write_token(workspace, secrets.token_urlsafe(24))


def _rotate_token_locked(workspace: Workspace) -> str:
    return _write_token(workspace, secrets.token_urlsafe(24))


def _ensure_agent_token_locked(workspace: Workspace) -> str:
    existing = read_agent_token(workspace)
    management = read_token(workspace)
    if existing and existing != management:
        return existing
    new_token = secrets.token_urlsafe(24)
    while new_token == management:
        new_token = secrets.token_urlsafe(24)
    return _write_agent_token(workspace, new_token)


def ensure_token(workspace: Workspace) -> str:
    """读取或生成管理页 API token（幂等，按凭据类型串行化）。

    token 以明文存于 ``run/manager-token.json``，仅工作区所有者可读。
    首次调用生成一个 URL-safe 随机串；后续调用返回已存在的 token。
    """
    with _credential_lock(workspace, "manager"):
        token = _ensure_token_locked(workspace)
    ensure_agent_token(workspace)
    return token


def rotate_token(workspace: Workspace) -> str:
    """轮换管理页 API token（BUG-118 / IMP-046）。

    锁内生成并原子替换；手动轮换总是成为当前有效代次。``_verify_token``
    每次请求读盘，故轮换后新 token 立即生效、旧 token 立即失效。
    """
    with _credential_lock(workspace, "manager"):
        return _rotate_token_locked(workspace)


# IMP-046：7×24h 自动轮换常量
TOKEN_ROTATE_HOURS_DEFAULT = 168
_TOKEN_ROTATE_TICK_INTERVAL = 1800.0  # 30 min


def _write_token(workspace: Workspace, token: str) -> str:
    import contextlib
    import json
    import os

    path = token_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps({"token": token, "createdAt": _now_iso()}, ensure_ascii=False, indent=2) + "\n"
    )
    # BUG-447：先写临时文件再 os.replace，避免 O_TRUNC 窗口并发读到空/残缺 → 401。
    # BUG-334：临时文件一步以 0o600 创建，避免 write_text 后 chmod 的权限窗口。
    tmp_path = path.with_name(f".manager-token.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
        tmp_path = None  # type: ignore[assignment]
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return token


def read_token(workspace: Workspace) -> str | None:
    """读取已存在的 token；不存在返回 ``None``。"""
    import json

    path = token_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    token = str(data.get("token", "")).strip()
    return token or None


def read_token_for_root(root: Path) -> str | None:
    """按工作区根目录读取 token（BUG-980：归属探测方只有 root ``Path`` 时使用）。

    WSL NAT 下回环免鉴权停用后，``/api/health`` 的 ``workspaceRoot`` 需凭有效
    token 解锁；manager_service 的归属探测以此取本工作区 token 随请求携带。
    """
    try:
        return read_token(Workspace(Path(root)))
    except Exception:  # noqa: BLE001 — 根目录异常按无 token 处理
        return None


def agent_token_path(workspace: Workspace) -> Path:
    """Agent/MCP 专用凭据路径：``run/agent-token.json``。

    与管理工作区管理 token 分离：Agent 通道只接受本机回环 + 该凭据，
    管理 API（含 ``/api/visibility/*`` 写入）只认管理 token。
    """
    return workspace.run / AGENT_TOKEN_FILENAME


def _write_agent_token(workspace: Workspace, token: str) -> str:
    import contextlib
    import json
    import os

    path = agent_token_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"token": token, "createdAt": _now_iso()}, ensure_ascii=False, indent=2) + "\n"
    tmp_path = path.with_name(f".agent-token.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(payload)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        os.replace(str(tmp_path), str(path))
        tmp_path = None  # type: ignore[assignment]
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return token


def read_agent_token(workspace: Workspace) -> str | None:
    """读取 Agent/MCP 凭据；未颁发返回 ``None``。"""
    import json

    path = agent_token_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    token = str(data.get("token", "")).strip()
    return token or None


def ensure_agent_token(workspace: Workspace) -> str:
    """读取或生成 Agent/MCP 专用凭据（与管理 token 不同，独立串行化）。"""
    with _credential_lock(workspace, "agent"):
        return _ensure_agent_token_locked(workspace)


def read_token_metadata(workspace: Workspace) -> dict[str, str | None]:
    """IMP-046：读取 token 文件元数据（token + createdAt）。

    返回 ``{"token": str | None, "createdAt": str | None}``。
    文件不存在或损坏时两个字段均为 ``None``。
    旧文件缺少 ``createdAt`` 时该字段为 ``None``（调用方可据此补写）。
    """
    import json

    path = token_path(workspace)
    if not path.is_file():
        return {"token": None, "createdAt": None}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"token": None, "createdAt": None}
    token = str(data.get("token", "")).strip() or None
    created = data.get("createdAt")
    created_str = str(created).strip() if created else None
    return {"token": token, "createdAt": created_str}


def should_rotate_token(
    created_at: str | None, *, now: str, hours: int = TOKEN_ROTATE_HOURS_DEFAULT
) -> bool:
    """IMP-046：判定 token 是否到期需要轮换（纯函数，无 IO）。

    * ``created_at`` 为 ``None`` 或非法时间 -> ``True``（视为需补写/轮换）。
    * ``now`` 必须为合法 ISO 时间戳。
    * ``hours`` 默认 168（7×24）；差 1 秒未到期返回 ``False``。
    """
    from datetime import datetime

    if not created_at:
        return True
    try:
        created_dt = datetime.fromisoformat(created_at)
        now_dt = datetime.fromisoformat(now)
    except (ValueError, TypeError):
        return True
    # 确保-aware 比较：naive 时间补本地时区
    if created_dt.tzinfo is None:
        created_dt = created_dt.astimezone()
    if now_dt.tzinfo is None:
        now_dt = now_dt.astimezone()
    elapsed = now_dt - created_dt
    return elapsed.total_seconds() >= hours * 3600


@contextmanager
def _token_rotation_lock(workspace: Workspace):
    """兼容旧调用点：与手动/首次凭据读写共用同一 manager 凭据锁。"""
    with _credential_lock(workspace, "manager"):
        yield


def maybe_rotate_token(
    workspace: Workspace,
    *,
    hours: int = TOKEN_ROTATE_HOURS_DEFAULT,
    now: str | None = None,
) -> dict[str, Any]:
    """IMP-046：检查 token 是否到期，到期则轮换。

    返回 ``{"rotated": bool, "token": str, "createdAt": str | None}``。
    若 token 文件不存在，调用 :func:`ensure_token` 颁发。
    若 ``createdAt`` 缺失但 token 有效，补写 ``createdAt`` 且不视为轮换。

    ``now`` 用于测试注入；默认取当前时间。
    """
    with _token_rotation_lock(workspace):
        meta = read_token_metadata(workspace)
        current_token = meta["token"]
        created_at = meta["createdAt"]
        now_str = now or _now_iso()

        # token 不存在 -> 在已持锁路径调用内部函数（避免重复加锁）
        if not current_token:
            new_token = _ensure_token_locked(workspace)
            ensure_agent_token(workspace)
            return {"rotated": True, "token": new_token, "createdAt": _now_iso()}

        # createdAt 缺失 -> 补写但不换 token（避免旧文件触发无谓轮换）
        if not created_at:
            _write_token(workspace, current_token)
            return {"rotated": False, "token": current_token, "createdAt": _now_iso()}

        # 到期检查
        if should_rotate_token(created_at, now=now_str, hours=hours):
            new_token = _rotate_token_locked(workspace)
            log.info("管理页 token 已自动轮换（上次颁发：%s）", created_at)
            return {"rotated": True, "token": new_token, "createdAt": _now_iso()}

        return {"rotated": False, "token": current_token, "createdAt": created_at}


def _verify_token(workspace: Workspace, candidate: str | None) -> bool:
    """常数时间比较 token。

    BUG-281：``hmac.compare_digest`` 对含非 ASCII 的 ``str`` 会抛 ``TypeError``；
    统一转为 UTF-8 bytes 再比较，非法/不可比候选一律视为未通过（调用方→401）。
    """
    expected = read_token(workspace)
    if not expected:
        return False
    if not candidate or not isinstance(candidate, str):
        return False
    try:
        left = expected.encode("utf-8")
        right = candidate.encode("utf-8")
    except (AttributeError, TypeError, UnicodeEncodeError):
        return False
    try:
        return hmac.compare_digest(left, right)
    except (TypeError, ValueError):
        return False


def _verify_agent_token(workspace: Workspace, candidate: str | None) -> bool:
    """常数时间比较受限 Agent/MCP 凭据。"""
    expected = read_agent_token(workspace)
    if not expected or not candidate or not isinstance(candidate, str):
        return False
    try:
        return hmac.compare_digest(expected.encode("utf-8"), candidate.encode("utf-8"))
    except (AttributeError, TypeError, UnicodeEncodeError, ValueError):
        return False


def _now_iso() -> str:
    from local_webpage_access.logging import now_iso

    return now_iso()


# ---- 错误响应（WBS-22.11）---------------------------------------------------

# 错误码 → HTTP 状态
_ERROR_STATUS: dict[str, int] = {
    "not_found": status.HTTP_404_NOT_FOUND,
    "bad_request": status.HTTP_400_BAD_REQUEST,
    "conflict": status.HTTP_409_CONFLICT,
    # S2-09 / BUG-751：乐观并发——实例 revision 与期望不符
    "revision_conflict": status.HTTP_409_CONFLICT,
    "state_conflict": status.HTTP_409_CONFLICT,
    "data_nonempty": status.HTTP_409_CONFLICT,  # IMP-035：purge 非空 data/
    "destructive_build_hooks": status.HTTP_409_CONFLICT,  # issue #141
    "unauthorized": status.HTTP_401_UNAUTHORIZED,
    "loopback_required": status.HTTP_403_FORBIDDEN,  # IMP-051
    "cancelled": status.HTTP_400_BAD_REQUEST,  # IMP-051 pick-directory
    "unavailable": status.HTTP_400_BAD_REQUEST,
    "timeout": status.HTTP_400_BAD_REQUEST,
    "service_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "internal": status.HTTP_500_INTERNAL_SERVER_ERROR,
    # W10 可见范围/来源守卫业务错误码
    "public_forbidden": status.HTTP_403_FORBIDDEN,
    "visibility_confirmation_required": status.HTTP_409_CONFLICT,
    "source_change_confirm": status.HTTP_409_CONFLICT,
    "continue_public_confirm": status.HTTP_409_CONFLICT,
    "ref_change_requires_allow": status.HTTP_409_CONFLICT,
    "review_required": status.HTTP_409_CONFLICT,
    "public_binding_missing": status.HTTP_409_CONFLICT,
    "visibility_blocked": status.HTTP_409_CONFLICT,
    "visibility_conflict": status.HTTP_409_CONFLICT,
    "old_workspace": status.HTTP_409_CONFLICT,
    "missing_confirmation": status.HTTP_409_CONFLICT,
    "stale_preview": status.HTTP_409_CONFLICT,
    "confirmation_required": status.HTTP_409_CONFLICT,
}


_PUBLIC_INTERNAL_MESSAGE = "服务器内部错误；请凭错误响应中的 traceId 关联服务端日志"


def error_response(
    code: str,
    message: str,
    *,
    status_code: int | None = None,
    detail: Any = None,
    trace_id: str | None = None,
    workspace_root: str | None = None,
) -> JSONResponse:
    """构造统一公开错误响应（WBS-22.11 / M8）。

    对外只保留错误码、可公开说明与追踪 ID；说明与 detail 经统一 M7 脱敏，
    5xx 不再透出内部异常原文。响应头同样携带 X-LWA-Trace-ID 供日志关联。
    """
    from local_webpage_access.redaction import redact_payload, redact_text
    from local_webpage_access.request_context import (
        current_trace_id,
        current_workspace_root,
        new_trace_id,
    )

    http_status = (
        status_code
        if status_code is not None
        else _ERROR_STATUS.get(code, status.HTTP_500_INTERNAL_SERVER_ERROR)
    )
    trace = trace_id or current_trace_id() or new_trace_id()
    root = workspace_root or current_workspace_root()
    if http_status >= 500:
        safe_message: Any = _PUBLIC_INTERNAL_MESSAGE
    else:
        safe_message = redact_text(message, root)
    body: dict[str, Any] = {
        "error": {
            "code": code,
            "message": safe_message if isinstance(safe_message, str) else message,
            "traceId": trace,
        }
    }
    if detail is not None:
        body["error"]["detail"] = redact_payload(detail, root)
    return JSONResponse(
        status_code=http_status,
        content=body,
        headers={"X-LWA-Trace-ID": trace},
    )


# ---- app 上下文 -------------------------------------------------------------


class _Ctx:
    """请求级别的共享上下文（从 ``app.state`` 取）。"""

    def __init__(self, app: FastAPI) -> None:
        from local_webpage_access.lan_policy import config_with_latest_lan_policy

        self.workspace: Workspace = app.state.workspace
        self.config = config_with_latest_lan_policy(self.workspace, app.state.config)
        self.registry: Registry = app.state.registry

    @classmethod
    def from_request(cls, request: Request) -> _Ctx:
        return cls(request.app)


# ---- token 依赖 -------------------------------------------------------------

_LOCALHOST_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _normalize_client_host(host: str) -> str:
    """剥除 IPv4-mapped IPv6 的 ``::ffff:`` 前缀（BUG-194）。

    双栈（``::``）监听下，IPv4 回环连接的 client.host 形如 ``::ffff:127.0.0.1``，
    直接比对 ``_LOCALHOST_HOSTS`` 永不命中；剥前缀后与 IPv4 回环统一判定。
    """
    if host.startswith("::ffff:"):
        return host[len("::ffff:") :]
    return host


def _is_loopback_host(host: str) -> bool:
    """host 是否为本机回环（含 IPv4-mapped IPv6 与整个 ``127.0.0.0/8``，BUG-194）。

    ``ipaddress`` 的 ``is_loopback`` 已正确识别 ``::ffff:127.0.0.1``、``::1``、
    ``127.x.x.x`` 全段；字面量 ``localhost`` 单独兜底。
    """
    if host in _LOCALHOST_HOSTS or _normalize_client_host(host) in _LOCALHOST_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _compute_loopback_identity_trusted() -> bool:
    """BUG-980：当前平台上回环 peer 能否证明「本机」身份（进程启动时判定一次）。

    WSL NAT 下项目官方指引的 portproxy → ``127.0.0.1`` 经 localhostForwarding
    进入 guest，远端流量的 peer 与本机连接完全同形，Host/XFF/Origin/Fetch-Site
    又全部可伪造——回环不再能证明本机身份，回环免鉴权必须整体停用（一律要求
    token）。mirrored 模式 loopback 与 Windows 宿主共享、来源保留，维持既有
    豁免；非 WSL 平台行为不变。网络模式切换需要 ``wsl --shutdown``，manager
    进程随之退出，故启动时判定一次足够。

    BUG-982：此处运行在 ``create_app`` 内、uvicorn 开始监听之前，而
    ``start_manager`` 的健康等待预算只有 15 秒。完整快照采集串行十余条 Windows
    互操作命令、单条可等 5 秒，慢互操作下会在尚未监听时就被父进程判启动失败。
    因此只做轻量探测（单条 ``wslinfo``、短超时）；探测失败/超时/未识别一律
    fail-closed（回环不可信、一律要求 token），不得在未取得证据时先启用豁免。
    """
    from local_webpage_access.platform_detect import PLATFORM_WSL, detect_platform

    try:
        if detect_platform() != PLATFORM_WSL:
            return True
    except Exception:  # noqa: BLE001 — 平台判定失败不改变 macOS/Linux 既有行为
        return True
    from local_webpage_access.wsl_network import (
        MODE_MIRRORED,
        probe_networking_mode_light,
    )

    try:
        mode = probe_networking_mode_light()
    except Exception:  # noqa: BLE001 — 已确认 WSL 但探测本身异常：fail-closed
        log.warning(
            "WSL 网络模式轻量探测异常，回环免鉴权暂停（所有 /api/* 请求需携带 token）",
            exc_info=True,
        )
        return False
    if mode == MODE_MIRRORED:
        return True
    log.warning(
        "WSL 网络模式判定为 %s，回环连接可能来自 Windows 回环转发，回环免 token "
        "已停用（BUG-980）；本机访问管理页请携带 token（lwa manager token 查看），"
        "Agent M1 通道同期暂停（BUG-983）",
        mode or "unknown（wslinfo 不可用或超时）",
    )
    return False


def _is_self_connection(request: Request, config: Config) -> bool:
    """请求是否为 manager 经自身绑定地址的自连（managerHost=LAN IP 时探活，BUG-194）。

    ``managerHost`` 配具体 LAN IP 时，manager_service 必须经该地址探活（绑定未覆盖
    回环）。本机连自己的 LAN IP 时连接源地址等于绑定地址；局域网他机源 IP 不同，
    故比对相等即可识别"manager 探自己"，安全地返回 workspaceRoot 做归属校验。
    通配绑定（``0.0.0.0``/``::``）由 :func:`_is_localhost_client` 覆盖，此处跳过。
    """
    # BUG-980：回环身份不可信（WSL NAT）时，回环绑定下的"自连"同样不可证。
    if not getattr(request.app.state, "loopback_identity_trusted", True):
        return False
    client = request.client
    if client is None:
        return False
    bind = getattr(config, "managerHost", "") or ""
    if not bind or bind in {"0.0.0.0", "::"}:
        return False
    return _normalize_client_host(client.host) == _normalize_client_host(bind)


def _body_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    """评审-组4：body 布尔字段严格解析。

    ``bool(payload.get(...))`` 会把字符串 ``"false"`` 判为 True（畸形输入静默
    反转语义，如 restart/dryRun）。键缺失时取默认值；键存在但类型不是 bool
    时直接 400，绝不回落默认值——否则 default=True 的字段（restart/keepData）
    收到字符串 "false" 仍是 True，default=False 的字段（dryRun）收到 "true"
    仍是 False，语义在两个方向都会被静默反转。
    """
    if key not in payload:
        return default
    value = payload[key]
    if isinstance(value, bool):
        return value
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "error": {
                "code": "bad_request",
                "message": f"{key} 必须是布尔值（true/false），实际为 {type(value).__name__}",
            }
        },
    )


def _body_optional_int(payload: dict[str, Any], key: str) -> int | None:
    """S2-09 / BUG-751：可选整数字段（如 ``expectedRevision``）。

    键缺失或显式 ``null`` 返回 None（保持兼容）；键存在但类型不是 int
    （含 bool——bool 是 int 子类，必须排除）直接 400。
    """
    if key not in payload or payload[key] is None:
        return None
    value = payload[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": {
                    "code": "bad_request",
                    "message": f"{key} 必须是整数，实际为 {type(value).__name__}",
                }
            },
        )
    return value


def _post_update_revision_kwargs(
    registry: Registry, instance_id: str, expected_revision: int | None
) -> dict[str, int]:
    """S2-09 / BUG-751/838：更新流程后续 rebuild/restart 的 revision 基线。

    调用方提供 ``expectedRevision`` 时，update 已按该值 CAS 递增一次
    （importer 三类更新共用路径仅此一次）——本次更新产生的新 revision 就是
    ``expected + 1``。后续 rebuild/restart 以它为基线：对本操作自己的递增
    不误报，而「更新落地后到 rebuild/restart 持锁之间又被其它通道变更」
    （revision 已超过 expected+1）会正确 409。BUG-838：不能现读最新
    revision 作基线——那会接纳插队更新的递增，绕过冲突保护。未提供则返回
    空 dict，调用完全保持旧签名（兼容既有 monkeypatch 桩与旧前端）。
    """
    if expected_revision is None:
        return {}
    return {"expected_revision": int(expected_revision) + 1}


def _hostname_from_host_header(host: str) -> str:
    """从 Host 头取出主机名。支持 ``[::1]:17800`` 标准 IPv6 括号形式（BUG-657）。"""
    raw = host.strip()
    if raw.startswith("["):
        close = raw.find("]")
        if close == -1:
            return raw.strip("[]").lower()
        return raw[1:close].lower()
    if raw.count(":") == 1:
        name, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit():
            return name.lower()
    return raw.lower()


def _host_header_is_local(request: Request) -> bool:
    """评审-组4：Host 头主机名是否为本机（DNS rebinding 加固）。

    rebinding 场景：攻击者域名解析到 127.0.0.1，浏览器视为同源（sec-fetch-site
    == same-origin）即可免 token 写。对 loopback 免鉴权路径追加 Host 校验，
    仅接受 127.0.0.1 / localhost / ::1（缺 Host 头的非浏览器客户端放行）。
    """
    host = (request.headers.get("host") or "").strip()
    if not host:
        return True
    hostname = _hostname_from_host_header(host)
    return hostname in {"127.0.0.1", "localhost", "::1"}


def _is_localhost_client(request: Request) -> bool:
    """请求是否来自本机 loopback（IMP-003：本机免 token）。

    评审-组4：client 地址是 loopback **且** Host 头也是本机名——后者挡 DNS
    rebinding（外部域名解析到 127.0.0.1 冒充同源）。

    HTTPS 首版交付（W09）：TLS 模式下 manager 在 Caddy 反代之后，直连 peer
    恒为 127.0.0.1——「peer 回环」不再等价「客户端本机」。此时追加
    X-Forwarded-For 链校验：仅当链不存在（直连）或全链回环（本机客户端经
    反代）才按本机对待；LAN 客户端伪造 ``Host: 127.0.0.1`` 不得免鉴权。
    """
    client = request.client
    if client is None:
        return False
    if not _is_loopback_host(client.host):
        return False
    # BUG-980：WSL NAT 下回环 peer 可能来自 Windows portproxy → 127.0.0.1 转发，
    # 与本机连接不可区分；此时回环不再证明本机身份，不享受免 token 豁免。
    if not getattr(request.app.state, "loopback_identity_trusted", True):
        return False
    if _request_from_trusted_proxy_chain(request):
        return _host_header_is_local(request)
    return False


def _parse_forwarded_hop(token: str) -> str | None:
    """解析单个代理跳地址（IPv4/域名/可选端口、``[IPv6]``、裸 IPv6）。"""
    raw = token.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1].strip()
    if not raw:
        return None
    if raw.lower() == "unknown" or raw.startswith("_"):
        return None
    if raw.startswith("["):
        close = raw.find("]")
        if close == -1:
            return None
        return raw[1:close].strip()
    if raw.count(":") == 1:
        host, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit():
            return host.strip()
    return raw


def _proxy_source_hops(values: list[tuple[str, str]]) -> tuple[bool, bool, bool]:
    """返回 ``(valid, saw_source_header, all_loopback)``。"""
    saw = False
    for kind, raw in values:
        if kind in {"xff", "real_ip"}:
            saw = True
            if raw is None or not raw.strip():
                return False, saw, False
            hops = raw.split(",")
            for hop in hops:
                parsed = _parse_forwarded_hop(hop)
                if parsed is None or not _is_loopback_host(parsed):
                    return False, saw, False
        elif kind == "forwarded":
            saw = True
            if raw is None or not raw.strip():
                return False, saw, False
            for element in raw.split(","):
                if not element.strip():
                    return False, saw, False
                found_for = False
                for part in element.split(";"):
                    key, sep, value = part.partition("=")
                    if not sep or key.strip().lower() != "for":
                        continue
                    found_for = True
                    parsed = _parse_forwarded_hop(value)
                    if parsed is None or not _is_loopback_host(parsed):
                        return False, saw, False
                # Forwarded 元素缺少 for= 时无法证明客户端来源，按证据不全处理。
                if not found_for:
                    return False, saw, False
    return True, saw, True


def _header_values(headers: Any, name: str) -> list[str]:
    """返回同名头全部值（ASGI/Starlette Headers 支持 getlist）。"""
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        return [str(item) for item in (getlist(name) or [])]
    raw = headers.get(name)
    return [] if raw is None else [str(raw)]


def _joined_header(headers: Any, name: str) -> str | None:
    values = _header_values(headers, name)
    return ",".join(values) if values else None


def _request_from_trusted_proxy_chain(request: Request) -> bool:
    """判断经受信反代/直连到达 manager 的请求是否具备完整本机来源证据。

    部署模式 ``gateway_tls`` 打开时 manager 位于 Caddy 反代之后：
    - 完全没有任何转发头：明确的直连本机路径，允许后续回环判定；
    - 出现任一转发头：必须同时具备完整来源证据，且所有来源跳均为回环；
      只有 Proto/Host 缺少 For、空值、未知/混淆值、多跳中任一非回环或
      ``Forwarded`` 元素缺少 ``for=`` 都视为证据不全，取消本机豁免。
    ``gateway_tls`` 关闭时无受信反代部署，XFF 不参与本机判定（保持旧语义）。
    """
    if not getattr(request.app.state, "gateway_tls", False):
        return True  # 非反代部署：维持既有「peer 即客户端」语义
    headers = request.headers
    names = (
        "x-forwarded-for",
        "x-real-ip",
        "forwarded",
        "x-forwarded-host",
        "x-forwarded-proto",
    )
    present: list[tuple[str, str]] = []
    for name in names:
        values = _header_values(headers, name)
        if not values:
            continue
        # B04：重复单值转发头（尤其 XFF/Forwarded 首条回环、次条公网）必须逐条
        # 校验；仅取首值会被伪造请求绕过 fail-closed。单值头出现冲突值同样拒绝。
        if name in ("x-real-ip", "x-forwarded-host", "x-forwarded-proto") and len(
            {item.strip() for item in values}
        ) > 1:
            return False
        for raw in values:
            present.append((name, raw))
    if not present:
        return True  # 明确直连本机（无反代头）
    source_values: list[tuple[str, str]] = []
    for name, raw in present:
        if name == "x-forwarded-for":
            source_values.append(("xff", raw))
        elif name == "x-real-ip":
            source_values.append(("real_ip", raw))
        elif name == "forwarded":
            source_values.append(("forwarded", raw))
        elif not raw.strip():
            # 转发 Host/Proto 为空同样属于不完整代理证据。
            return False
    if not source_values:
        return False  # 仅有 Proto/Host，无法证明客户端地址
    valid, saw_source, all_loopback = _proxy_source_hops(source_values)
    return bool(valid and saw_source and all_loopback)


def require_token(request: Request) -> None:
    """校验 API token（WBS-22.12）。

    支持三种传递方式：``Authorization: Bearer <token>``、
    ``X-LWA-Token`` 头、``?token=`` 查询参数。

    ``?token=`` 为便利通道（管理页新标签等），会进入浏览器历史与可能的
    访问日志；日常请求优先使用 Header。详见 docs/manager-page.md。

    从 ``127.0.0.1`` / ``localhost`` / ``::1`` 访问时跳过鉴权（IMP-003），
    便于本机调试；局域网 IP 访问仍必须携带有效 token。
    """
    is_local = _is_localhost_client(request)
    request_method = getattr(request, "method", "GET")
    if not isinstance(request_method, str):
        request_method = "GET"
    workspace: Workspace = request.app.state.workspace
    candidate = _extract_token(request)
    if is_local and request_method.upper() in {"GET", "HEAD", "OPTIONS"}:
        # 本机读免 token；但显式携带错误 token 时仍按 401 处理，便于管理页校验输入。
        if candidate is not None and not _verify_token(workspace, candidate):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={"error": {"code": "unauthorized", "message": "API token 无效或缺失"}},
            )
        return
    if candidate is not None and _verify_token(workspace, candidate):
        return
    if is_local:
        # 不再信任可伪造的 Origin / Sec-Fetch-Site 头：本机任意进程都能自报同源，
        # 回环写请求同样必须携带有效管理 token，确保 Agent 通道凭据无法调用管理写接口。
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": {
                    "code": "csrf_forbidden",
                    "message": "回环地址的写请求需要 API token（Authorization: Bearer 或 X-LWA-Token）",
                }
            },
        )
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail={"error": {"code": "unauthorized", "message": "API token 无效或缺失"}},
    )


def _extract_token(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip() or None
    x_token = request.headers.get("x-lwa-token")
    if x_token:
        return x_token.strip() or None
    qp = request.query_params.get("token")
    if qp:
        return qp.strip() or None
    return None


def _refresh_visibility_from_disk(app: FastAPI, workspace: Workspace) -> None:
    """配置文件变化时重读 visibility 段（仅该段，避免整体替换运行期配置）。

    读失败（文件缺失/暂时损坏）时保留内存中的旧策略，不放宽也不抛错。
    """
    try:
        stat = Path(workspace.config_path).stat()
    except OSError:
        return
    stamp = (stat.st_mtime_ns, stat.st_size)
    if getattr(app.state, "_visibility_config_stamp", None) == stamp:
        return
    try:
        from local_webpage_access.config import load_config

        fresh = load_config(workspace)
    except Exception:  # noqa: BLE001
        return
    if getattr(fresh, "visibility", None) is not None:
        app.state.config.visibility = fresh.visibility
    try:
        from local_webpage_access.config import tls_enabled

        app.state.gateway_tls = tls_enabled(fresh)
    except Exception:  # noqa: BLE001
        pass
    app.state._visibility_config_stamp = stamp


def refresh_visibility_runtime_state(app: FastAPI, workspace: Workspace) -> None:
    """可见范围写操作后立即刷新常驻 manager 的 visibility/gateway_tls 状态。

    仅替换既有 config 对象的 visibility 字段，保持 AgentWorker 等持有的配置引用
    同步看到新策略（不整体替换 app.state.config）。
    """
    try:
        from local_webpage_access.config import load_config, tls_enabled

        fresh = load_config(workspace)
    except Exception:  # noqa: BLE001
        return
    try:
        if getattr(fresh, "visibility", None) is not None:
            app.state.config.visibility = fresh.visibility
        elif hasattr(app.state.config, "visibility"):
            app.state.config.visibility = getattr(fresh, "visibility", None)
        app.state.gateway_tls = tls_enabled(fresh)
    except Exception:  # noqa: BLE001
        pass
    try:
        st = Path(workspace.config_path).stat()
        app.state._visibility_config_stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        pass


# ---- app 工厂 ---------------------------------------------------------------


def create_app(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    token: str,
) -> FastAPI:
    """构建管理页 FastAPI 应用（WBS-22.01）。"""
    from local_webpage_access.capability import (
        collect_capability_report,
        log_capability_probe,
        read_capability_health_fragment,
        write_capability_cache,
    )
    from local_webpage_access.logging import setup_logging
    from local_webpage_access.version_info import bind_process_version

    from local_webpage_access.tailscale_network import NetworkContextCache

    setup_logging(level=config.logLevel)  # type: ignore[arg-type]
    # BUG-451：应用构建时固定版本；/api/health 与 OpenAPI version 共用，不随
    # 长驻进程内后续 git/元数据变化「静默变版」。
    app_version = bind_process_version()

    # create_app 内共享状态：供 lifespan / refresh 闭包使用（单飞锁等）。
    import threading as _threading

    app_state_holder: dict[str, Any] = {
        "refresh_cond": _threading.Condition(),
        "refresh_inflight": False,
        "refresh_result": None,
        "refresh_error": None,
        "last_error_log_at": float("-inf"),
    }

    def _refresh_capability_cache() -> dict[str, Any]:
        """后台探测并刷新 capability-manager.json / 内存片段（BUG-254）。

        BUG-271：``include_backend_cached=True``，与 CLI/doctor 及「完整能力报告/
        刷新」契约一致，合并 daemon/gateway 缓存字段；manager 自身仍以实时探测为准。

        BUG-379：进程内单飞——周期线程与 ``/api/capability?refresh=true`` 并发时
        只跑一次探测，等待方共享同一结果，避免交错写缓存。
        """
        lock: _threading.Condition = app_state_holder["refresh_cond"]
        with lock:
            if app_state_holder["refresh_inflight"]:
                while app_state_holder["refresh_inflight"]:
                    lock.wait(timeout=120.0)
                exc = app_state_holder.get("refresh_error")
                if exc is not None:
                    raise exc
                result = app_state_holder.get("refresh_result")
                if not isinstance(result, dict):
                    raise RuntimeError("capability refresh finished without result")
                return dict(result)
            app_state_holder["refresh_inflight"] = True
            app_state_holder["refresh_result"] = None
            app_state_holder["refresh_error"] = None
        try:
            report = collect_capability_report(
                workspace_root=workspace.root,
                role="manager",
                config_profile=getattr(config, "profile", None),
                include_backend_cached=True,
            )
            level = "WARNING" if report.docker_access == "permission_denied" else "INFO"
            log_capability_probe("manager", report, level=level)
            write_capability_cache(workspace.root, "manager", report)
            frag = report.to_health_fragment()
            with lock:
                app_state_holder["refresh_result"] = frag
            return frag
        except Exception as exc:
            with lock:
                app_state_holder["refresh_error"] = exc
            raise
        finally:
            with lock:
                app_state_holder["refresh_inflight"] = False
                lock.notify_all()

    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        # BUG-254：能力探测放到后台，保证 /api/health 立即可用、不阻塞 start 轮询。
        # BUG-379：启动后周期刷新完整能力；停止事件在 lifespan 退出时置位收尾。
        import time as _time

        network_context = NetworkContextCache()
        app.state.network_context = network_context
        network_context.start()
        stop_event = _threading.Event()
        app.state.capability_stop_event = stop_event

        def _mark_probe_failed(exc: BaseException, *, force_log: bool = False) -> None:
            """探测异常：不覆盖磁盘快照；Full/内存片段不得无限保留旧 ready。"""
            prev = getattr(app.state, "capability_fragment", None) or {}
            frag = dict(prev) if isinstance(prev, dict) else {}
            frag["overall"] = "unknown"
            frag["action"] = (
                "capability_probe_failed；请查 manager.log 或 GET /api/capability?refresh=true"
            )
            from local_webpage_access.redaction import redact_text

            sanitized_probe_error = redact_text(str(exc), str(workspace.root))
            frag["probeError"] = str(sanitized_probe_error)[:200]
            caps = dict(frag.get("capabilities") or {})
            # 保留上次字段供排障对照，但 overall 已 unknown，避免假绿。
            frag["capabilities"] = caps
            app.state.capability_fragment = frag
            now = _time.monotonic()
            if force_log or (
                now - float(app_state_holder["last_error_log_at"]) >= _CAPABILITY_ERROR_LOG_INTERVAL
            ):
                app_state_holder["last_error_log_at"] = now
                log.exception("manager 能力自检失败")

        def _bg_probe() -> None:
            # BUG-627：首轮用固定初始延迟（BUG-277：吸收 gateway 就绪窗口），
            # 之后**先按本轮探测结果计算下一周期、再等待**——原实现先等旧
            # delay 再更新，ready→unavailable 转换后仍先空等一个 300s 周期。
            first_wait = True
            retry_streak = 0
            while True:
                frag: dict[str, Any] | None = None
                try:
                    frag = _refresh_capability_cache()
                    app.state.capability_fragment = frag
                except Exception as exc:  # noqa: BLE001 — 探测失败不阻断管理页
                    _mark_probe_failed(exc)
                delay, retry_streak, first_wait = next_capability_probe_delay(
                    pending=_capability_fragment_docker_pending(frag),
                    streak=retry_streak,
                    first_wait=first_wait,
                    initial_delay=_CAPABILITY_INITIAL_DELAY,
                    refresh_interval=_CAPABILITY_REFRESH_INTERVAL,
                    retry_base=_CAPABILITY_RETRY_BASE,
                    retry_max=_CAPABILITY_RETRY_MAX,
                )
                if stop_event.wait(timeout=delay):
                    break

        probe_thread = _threading.Thread(target=_bg_probe, name="lwa-capability-probe", daemon=True)
        probe_thread.start()
        app.state.capability_probe_thread = probe_thread

        # IMP-046：Token 7×24h 自动轮换。
        # BUG-446：yield 前主线程同步 maybe_rotate，避免冷启动窗口打印/使用已失效 token。
        # 046.05：后台 tick 守护线程，默认每 30 min 检查一次。
        # 046.06：_verify_token 每次请求读盘，轮换后新 token 立即生效、旧 token 立即 401。
        rotate_hours = (
            getattr(config, "managerTokenRotateHours", TOKEN_ROTATE_HOURS_DEFAULT)
            or TOKEN_ROTATE_HOURS_DEFAULT
        )
        try:
            maybe_rotate_token(workspace, hours=rotate_hours)
        except Exception:  # noqa: BLE001 - 轮换失败不阻断管理页
            log.warning("启动时 token 轮换检查失败", exc_info=True)

        token_stop_event = _threading.Event()
        app.state.token_rotate_stop_event = token_stop_event

        def _bg_token_rotate() -> None:
            while True:
                if token_stop_event.wait(timeout=_TOKEN_ROTATE_TICK_INTERVAL):
                    break
                try:
                    maybe_rotate_token(workspace, hours=rotate_hours)
                except Exception:  # noqa: BLE001
                    log.warning("周期 token 轮换检查失败", exc_info=True)

        token_thread = _threading.Thread(
            target=_bg_token_rotate, name="lwa-token-rotate", daemon=True
        )
        token_thread.start()
        app.state.token_rotate_thread = token_thread

        # AGC-W10/W11：Agent 持久操作 worker（单线程轮询 registry 租约，
        # 不占 FastAPI 事件循环；崩溃恢复与过期清理由其周期执行）。
        from local_webpage_access.agent.operations import AgentWorker

        agent_worker = AgentWorker(workspace, config, registry)
        agent_worker_stop = _threading.Event()
        agent_worker_thread = _threading.Thread(
            target=agent_worker.run_forever,
            args=(agent_worker_stop,),
            name="lwa-agent-worker",
            daemon=True,
        )
        agent_worker_thread.start()
        app.state.agent_worker = agent_worker
        app.state.agent_worker_stop = agent_worker_stop

        try:
            yield
        finally:
            network_context.stop()
            agent_worker_stop.set()
            agent_worker_thread.join(timeout=2.0)
            stop_event.set()
            probe_thread.join(timeout=_CAPABILITY_STOP_JOIN_TIMEOUT)
            token_stop_event.set()
            token_thread.join(timeout=2.0)
            with _suppress_close():
                registry.close()

    app = FastAPI(
        title="Local Webpage Access Manager",
        version=app_version,
        lifespan=_lifespan,
        # 统一错误响应由下方异常处理器实现
    )
    app.state.network_context = NetworkContextCache()
    app.state.workspace = workspace
    app.state.config = config
    app.state.registry = registry
    app.state.token = token
    app.state.app_version = app_version  # BUG-451：供 /api/health 闭包外读取
    app.state.pageview_store = None  # IMP-024：懒加载的 PageviewStore 单例
    # W09：TLS 模式标志——manager 位于 Caddy 反代之后，回环免鉴权判定
    # 需追加 X-Forwarded-For 链校验（防 LAN 客户端伪造 Host 冒充本机）。
    from local_webpage_access.config import tls_enabled as _tls_enabled

    app.state.gateway_tls = _tls_enabled(config)
    # BUG-980：WSL NAT 下回环 peer 不再证明本机身份（portproxy 回环转发不可区分），
    # 启动时判定一次并固化到 app.state；判定为不可信时所有 /api/* 一律要求 token。
    app.state.loopback_identity_trusted = _compute_loopback_identity_trusted()
    # BUG-254：health 只读缓存；优先已有 capability-manager.json，否则 unknown 占位
    app.state.capability_fragment = read_capability_health_fragment(workspace.root) or {
        "profile": getattr(config, "profile", None) or "default",
        "overall": "unknown",
        "serviceUser": None,
        "capabilities": {},
        "action": None,
    }
    app.state.refresh_capability_cache = _refresh_capability_cache

    # ---- 异常处理器：统一公开错误结构 + 追踪 ID + M7 脱敏（M8）----
    from local_webpage_access.redaction import redact_payload, redact_text
    from local_webpage_access.request_context import current_trace_id

    def _request_root(request: Request) -> str | None:
        try:
            return str(request.app.state.workspace.root)
        except Exception:  # noqa: BLE001
            return None

    from local_webpage_access.request_context import normalize_trace_id as _normalize_trace_id

    def _request_trace(request: Request) -> str:
        # TraceIdMiddleware 可能在异常传播时已 finally 清理 contextvar；scope
        # 中保存的同一 ID 让外层错误处理器仍能关联原始请求追踪。
        trace = current_trace_id()
        if trace:
            return trace
        scope = getattr(request, "scope", None) or {}
        saved = scope.get("lwa_trace_id")
        if saved:
            return str(saved)
        raw = request.headers.get("x-lwa-trace-id")
        return _normalize_trace_id(raw) if raw else _normalize_trace_id(None)

    @app.exception_handler(LwaError)
    async def _handle_lwa_error(request: Request, exc: LwaError):
        code = _lwa_error_code(exc)
        root = _request_root(request)
        trace = _request_trace(request)
        if code in {"internal"} or _ERROR_STATUS.get(code, 500) >= 500:
            log.error(
                "management error traceId=%s type=%s detail=%s",
                trace,
                type(exc).__name__,
                redact_text(str(exc), root),
            )
        return error_response(
            code,
            exc.message or str(exc),
            detail=exc.context or None,
            trace_id=trace,
            workspace_root=root,
        )

    from local_webpage_access.visibility_policy import VisibilityPolicyError as _VisPolicyError
    from local_webpage_access.manager_visibility_routes import (
        visibility_error_code as _vis_error_code,
        visibility_error_status as _vis_error_status,
    )

    @app.exception_handler(_VisPolicyError)
    async def _handle_visibility_policy_error(request: Request, exc: _VisPolicyError):
        return error_response(
            _vis_error_code(exc),
            str(exc),
            status_code=_vis_error_status(exc),
            trace_id=_request_trace(request),
            workspace_root=_request_root(request),
        )

    from fastapi.exceptions import RequestValidationError as _RequestValidationError
    from starlette.exceptions import HTTPException as _StarletteHTTPException

    @app.exception_handler(_StarletteHTTPException)
    async def _handle_http_exception(request: Request, exc: _StarletteHTTPException):
        root = _request_root(request)
        trace = _request_trace(request)
        if isinstance(exc.detail, dict) and "error" in exc.detail:
            cleaned = redact_payload(exc.detail, root)
            if isinstance(cleaned, dict) and isinstance(cleaned.get("error"), dict):
                cleaned["error"].setdefault("traceId", trace)
            headers = {"X-LWA-Trace-ID": trace} if trace else None
            return JSONResponse(
                status_code=exc.status_code,
                content=cleaned,
                headers=headers,
            )
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            code = "not_found"
        elif exc.status_code == status.HTTP_405_METHOD_NOT_ALLOWED:
            code = "method_not_allowed"
        elif exc.status_code < 500:
            code = "bad_request"
        else:
            code = "internal"
        return error_response(
            code,
            str(exc.detail),
            status_code=exc.status_code,
            trace_id=trace,
            workspace_root=root,
        )

    @app.exception_handler(_RequestValidationError)
    async def _handle_request_validation_error(
        request: Request, exc: _RequestValidationError
    ):
        """M8：422 统一错误信封，不回显 input/ctx 原始请求内容。"""
        root = _request_root(request)
        trace = _request_trace(request)
        issues: list[dict[str, Any]] = []
        for item in exc.errors():
            issue: dict[str, Any] = {
                "loc": [str(part) for part in (item.get("loc") or ())],
                "msg": str(item.get("msg") or ""),
                "type": str(item.get("type") or ""),
            }
            issues.append(issue)
        return error_response(
            "bad_request",
            "请求参数不符合接口规范",
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"issues": issues},
            trace_id=trace,
            workspace_root=root,
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected_error(request: Request, exc: Exception):
        """兜底异常：内部必要上下文经 M7 脱敏记录，响应只给公开说明与 traceId。"""
        root = _request_root(request)
        trace = _request_trace(request)
        log.error(
            "management unexpected error traceId=%s type=%s detail=%s",
            trace,
            type(exc).__name__,
            redact_text(str(exc), root),
        )
        return error_response(
            "internal",
            _PUBLIC_INTERNAL_MESSAGE,
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            trace_id=trace,
            workspace_root=root,
        )

    # W05：新可见范围模型下，管理 HTML、静态资源、API 与健康端点都服从同一入口
    # 范围（local/lan/tailscale），经网关转入或 WSL NAT 边界不得获得本机豁免。
    # 中间件始终注册：长驻 manager 启动时可能还是旧模型，热迁移/配置写入新
    # visibility 段后必须立即生效，不能等重启。
    from local_webpage_access.visibility_runtime import uses_visibility_model as _uses_vis

    try:
        _st = Path(workspace.config_path).stat()
        app.state._visibility_config_stamp = (_st.st_mtime_ns, _st.st_size)
    except OSError:
        app.state._visibility_config_stamp = None

    def _management_manifest_hosts() -> list[str]:
        try:
            from local_webpage_access.visibility_routes import load_route_manifest

            plan = load_route_manifest(workspace)
        except Exception:  # noqa: BLE001
            return []
        if plan is None:
            return []
        hosts: list[str] = []
        for route in plan.routes:
            if getattr(route, "scope", None) != "management":
                continue
            for value in (*tuple(getattr(route, "hosts", ()) or ()), *tuple(getattr(route, "tls_names", ()) or ())):
                text = str(value).strip()
                if text and text not in hosts:
                    hosts.append(text)
            listen_host = str(getattr(route, "listen_host", "") or "").strip()
            if listen_host and listen_host not in hosts:
                hosts.append(listen_host)
        return hosts

    def _management_route_ready(scope: str) -> bool:
        if scope == "local":
            return True
        try:
            from local_webpage_access.visibility_apply import read_apply_state
            from local_webpage_access.visibility_routes import load_route_manifest

            plan = load_route_manifest(workspace)
            state = read_apply_state(workspace) or {}
        except Exception:  # noqa: BLE001
            return False
        if plan is None or state.get("block_reuse"):
            return False
        if not any(
            route.scope == "management" and route.access_mode == scope
            for route in plan.routes
        ):
            return False
        return bool(
            state.get("status") == "verified"
            and state.get("applied_digest") == plan.digest()
        )

    def _with_api_version(response: Any) -> Any:
        try:
            response.headers["X-LWA-API-Version"] = MANAGER_API_VERSION
            response.headers["X-API-Version"] = MANAGER_API_VERSION
        except Exception:  # noqa: BLE001
            pass
        return response

    @app.middleware("http")
    async def _visibility_manager_scope_guard(request: Request, call_next):  # type: ignore[no-untyped-def]
        from local_webpage_access.visibility_manager import (
            ManagerRequestContext as _MgrCtx,
            consume_management_probe,
            evaluate_manager_request as _eval_mgr,
        )

        # CLI/Agent 在管理进程之外写入的 visibility 变更（尤其收窄/撤回管理范围）
        # 必须即时生效，不能等到重启；旧模型热迁移到新模型后同样立即启用守卫。
        _refresh_visibility_from_disk(app, workspace)
        cfg: Config = app.state.config
        if not _uses_vis(cfg):
            return _with_api_version(await call_next(request))
        client_host = request.client.host if request.client is not None else ""
        scoped_mgmt = getattr(getattr(cfg, "visibility", None), "management", None)
        allowed_hosts = (
            _management_manifest_hosts()
            if getattr(scoped_mgmt, "scope", "local") != "local"
            else []
        )
        ctx = _MgrCtx(
            client_host=client_host,
            host_header=request.headers.get("host", ""),
            method=request.method,
            origin=request.headers.get("origin"),
            scheme=request.url.scheme,
            path=request.url.path,
            forwarded_for=_joined_header(request.headers, "x-forwarded-for"),
            forwarded_proto=_joined_header(request.headers, "x-forwarded-proto"),
            forwarded_host=_joined_header(request.headers, "x-forwarded-host"),
            forwarded=_joined_header(request.headers, "forwarded"),
            real_ip=_joined_header(request.headers, "x-real-ip"),
            fetch_site=request.headers.get("sec-fetch-site"),
            token_valid=_verify_token(workspace, _extract_token(request)),
            wsl_boundary=not getattr(app.state, "loopback_identity_trusted", True),
        )
        try:
            if (
                scoped_mgmt.scope in ("lan", "tailscale")
                and consume_management_probe(
                    workspace, ctx, request.headers.get("authorization", ""), cfg.managerTlsPort
                )
            ):
                request.state.management_probe = True
                return _with_api_version(await call_next(request))
            tailscale_verified: bool | None = None
            if getattr(scoped_mgmt, "scope", "local") == "tailscale":
                # 路径证据探测可能起子进程，放线程池，避免阻塞事件循环。
                from starlette.concurrency import run_in_threadpool

                from local_webpage_access.visibility_sources import tailscale_path_evidence

                tailscale_verified = (await run_in_threadpool(tailscale_path_evidence)).allowed
            decision = _eval_mgr(
                cfg.visibility.management,
                ctx,
                allowed_hosts=allowed_hosts or None,
                manager_port=int(getattr(cfg, "managerPort", 17800)),
                management_tls_port=int(
                    getattr(cfg, "managerTlsPort", MANAGER_TLS_PORT_DEFAULT)
                ),
                tailscale_evidence_verified=tailscale_verified,
                manage_route_ready=_management_route_ready(
                    getattr(scoped_mgmt, "scope", "local")
                ),
            )
            # 供可见范围 API 使用同一服务端核验会话身份（预览/确认一致）。
            request.state.manager_decision = decision
            request.state.manager_entry_host = request.headers.get("host", "")
            request.state.manager_session = (
                decision.source_ip,
                decision.source_kind
                if decision.source_kind in ("local", "lan", "tailscale")
                else ("local" if decision.local_session else "lan"),
            )
        except Exception as exc:  # noqa: BLE001 — 策略异常时 fail-closed
            from local_webpage_access.redaction import redact_text
            from local_webpage_access.request_context import current_trace_id

            log.error(
                "visibility scope guard failed traceId=%s detail=%s",
                current_trace_id() or "-",
                redact_text(str(exc), str(workspace.root)),
            )
            return _with_api_version(error_response(
                "visibility_scope_error",
                "管理入口范围策略校验失败；请凭 traceId 关联服务端日志",
                status_code=503,
                workspace_root=str(workspace.root),
            ))
        if (
            not decision.allowed
            and decision.code == "unauthorized"
            and decision.source_kind in {"lan", "tailscale"}
            and request.method in {"GET", "HEAD"}
            and (not request.url.path.startswith("/api/") or request.url.path == "/api/health")
        ):
            # 来源范围已通过：管理 HTML/静态资源与健康端点浏览器无法携带令牌，
            # 与旧行为一致不要求令牌；/api/* 业务端点仍由 require_token 依赖强制。
            return _with_api_version(await call_next(request))
        if not decision.allowed:
            status = 401 if decision.code == "unauthorized" else 403
            return _with_api_version(error_response(
                decision.code,
                decision.reason,
                status_code=status,
                workspace_root=str(workspace.root),
            ))
        return _with_api_version(await call_next(request))

    # W10.03：可见范围管理 API（先于 SPA catch-all 注册；沿用统一令牌/来源守卫）
    from local_webpage_access.manager_visibility_routes import register_visibility_routes

    register_visibility_routes(app, Depends(require_token))

    _register_routes(app)

    # Agent 产品发现入口（AGC-W03）：必须在 SPA catch-all 之前注册
    from local_webpage_access.agent.discovery import register_agent_discovery

    register_agent_discovery(app)

    # Agent HTTP API（AGC-W12，/api/agent/v1/*）：同样先于 SPA catch-all
    from local_webpage_access.agent.http_api import register_agent_api

    register_agent_api(app)

    # 请求体预算（M9）：在 FastAPI 解析 JSON/表单前按实际接收字节限制峰值。
    from local_webpage_access.request_context import TraceIdMiddleware
    from local_webpage_access.request_limits import RequestBodyLimitMiddleware

    app.add_middleware(RequestBodyLimitMiddleware)
    # 追踪 ID（M8）须位于最外层，覆盖请求体超限等早退响应。
    app.add_middleware(TraceIdMiddleware, workspace_root=str(workspace.root))

    # 静态资源（管理页前端，WBS-22.02 / WBS-23）
    _mount_static(app)
    return app


def _api_bool(payload: dict[str, Any], *keys: str, default: bool = False) -> bool:
    """统一严格布尔解析：缺省取默认值；显式 null/字符串等类型错误一律 400。

    M3：存在多个别名时逐一校验全部别名（不命中首个即短路），任何别名非法
    类型或别名之间值冲突均返回 400，避免畸形别名绕过校验或静默覆盖。
    """
    resolved: bool | None = None
    resolved_key: str | None = None
    for key in keys:
        if key not in payload:
            continue
        value = _body_bool(payload, key, default)
        if resolved is None:
            resolved = value
            resolved_key = key
        elif value != resolved:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": (
                            f"布尔字段别名冲突：{resolved_key}={resolved} 与 "
                            f"{key}={value} 不一致"
                        ),
                    }
                },
            )
    if resolved is None:
        return default
    return resolved


def _api_import_visibility(raw: Any) -> Any:
    """解析 import-from-dir/git 的 visibility 初始策略；拒绝 public。"""
    from local_webpage_access.visibility_policy import (
        VisibilityPolicyError,
        parse_instance_visibility,
    )

    if raw is None:
        return None
    try:
        if isinstance(raw, str):
            text = raw.strip().lower()
            if not text:
                raise ValueError("visibility 不能为空")
            if "public" in text:
                raise LwaError(
                    "导入时拒绝 public：公网授权必须在导入后单独预览确认发布",
                    code="public_forbidden",
                )
            if text in ("local", "lan", "tailscale", "lan+tailscale", "tailscale+lan"):
                parsed = parse_instance_visibility(text)
            else:
                parts = [p.strip() for p in text.replace("，", ",").split(",") if p.strip()]
                if not parts or any(p not in ("lan", "tailscale") for p in parts):
                    raise ValueError(
                        "visibility 仅接受 local / lan / tailscale / lan+tailscale 或逗号列表"
                    )
                parsed = parse_instance_visibility({"private": sorted(set(parts))})
        elif isinstance(raw, list):
            if any(not isinstance(item, str) or item not in ("lan", "tailscale") for item in raw):
                raise ValueError("visibility 列表仅允许 lan / tailscale")
            parsed = parse_instance_visibility({"private": list(raw)})
        elif isinstance(raw, dict):
            parsed = parse_instance_visibility(raw)
        else:
            raise ValueError("visibility 必须是字符串、列表或对象")
    except VisibilityPolicyError as exc:
        raise LwaError(str(exc), code="bad_request") from exc
    except ValueError as exc:
        raise LwaError(str(exc), code="bad_request") from exc
    if parsed.public is not None:
        raise LwaError(
            "导入时拒绝 public：公网授权必须在导入后单独预览确认发布",
            code="public_forbidden",
        )
    return parsed.model_dump(mode="json")


def _register_routes(app: FastAPI) -> None:
    """注册所有 ``/api/*`` 路由。"""
    # S3-06：历史类路由（时间线/版本/回滚）在子模块中；子模块反向依赖本模块的
    # 请求上下文与辅助函数，故在函数内惰性导入以避免循环导入。
    from local_webpage_access.manager_history_routes import (
        register_history_routes,
        timeline_payload,
        versions_payload,
    )
    from local_webpage_access.models import Status
    from local_webpage_access.status import (
        all_statuses,
        instance_status,
        sync_status,
    )
    from local_webpage_access.stats import (
        host_resources,
        instance_resources,
    )

    api = Depends(require_token)

    # ---- /api/health（无鉴权存活探测；能力细节对本机或已鉴权客户端开放）----
    @app.get("/api/health", tags=["health"])
    def health(request: Request) -> dict[str, Any]:
        ws: Workspace = app.state.workspace
        body: dict[str, Any] = {
            "ok": True,
            "version": getattr(app.state, "app_version", None) or _app_version(),
            "apiVersion": MANAGER_API_VERSION,
        }
        if getattr(request.state, "management_probe", False):
            return body
        # BUG-169：workspaceRoot 仅回环可见；局域网免鉴权客户端不得窥探绝对路径。
        # BUG-194：manager 从本机探活需拿 workspaceRoot 做归属校验。除回环外，
        # managerHost 配 LAN IP / 双栈 :: 时，本机经该地址自连的 client.host 等于
        # 绑定地址（或呈 ::ffff:127.0.0.1），也算可信——仅本机自连能命中，局域网他机源
        # IP 不同，不会泄露。
        # BUG-980：WSL NAT 下回环身份不可信，归属探测凭有效 token 解锁 workspaceRoot；
        # 仅在回环不可信时 token 可解锁（可信平台上维持「路径仅本机可见」）。
        local_ok = _is_localhost_client(request) or _is_self_connection(request, app.state.config)
        token_ok = _verify_token(ws, _extract_token(request))
        if local_ok or (token_ok and not getattr(app.state, "loopback_identity_trusted", True)):
            body["workspaceRoot"] = str(ws.root.resolve())
        # BUG-236：已鉴权局域网客户端也应拿到完整 capabilities（供管理页降级 UI）
        auth_ok = local_ok or token_ok
        # BUG-254：存活检查不得同步跑昂贵 Docker/Caddy 探测；只用启动/后台缓存。
        # BUG-277：廉价合并新鲜 gateway 缓存，纠偏 manager 早于 gateway 就绪的陈旧片段。
        from local_webpage_access.capability import overlay_gateway_access_from_cache

        frag = overlay_gateway_access_from_cache(
            getattr(app.state, "capability_fragment", None),
            ws.root,
        )
        if auth_ok:
            body.update(frag)
        else:
            body["profile"] = frag.get("profile")
            body["overall"] = frag.get("overall")
        return body

    # ---- /api/capability（鉴权；按需刷新完整能力报告）----
    @app.get("/api/capability", dependencies=[api], tags=["health"])
    def capability_report(refresh: bool = Query(False)) -> dict[str, Any]:
        """返回能力报告；``refresh=true`` 时同步重探并更新缓存。"""
        ws: Workspace = app.state.workspace
        cfg: Config = app.state.config
        if refresh:
            refresh_fn = getattr(app.state, "refresh_capability_cache", None)
            if callable(refresh_fn):
                try:
                    frag = refresh_fn()
                    app.state.capability_fragment = frag
                except Exception as exc:  # noqa: BLE001
                    from local_webpage_access.redaction import redact_text
                    from local_webpage_access.request_context import current_trace_id

                    log.error(
                        "capability refresh failed traceId=%s detail=%s",
                        current_trace_id() or "-",
                        redact_text(str(exc), str(ws.root)),
                    )
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail={
                            "error": {
                                "code": "capability_probe_failed",
                                "message": "能力探测失败；请凭 traceId 关联服务端日志",
                            }
                        },
                    ) from exc
                return {"ok": True, **frag}
        frag = getattr(app.state, "capability_fragment", None)
        if frag:
            return {"ok": True, **frag}
        from local_webpage_access.capability import collect_capability_report

        report = collect_capability_report(
            workspace_root=ws.root,
            role="manager",
            config_profile=getattr(cfg, "profile", None),
        )
        return {"ok": True, **report.to_health_fragment()}

    @app.get("/api/network-context", dependencies=[api], tags=["health"])
    def get_network_context() -> JSONResponse:
        """IMP-069：只读本机 Tailscale 快照；GET 不触发系统探测。"""
        return JSONResponse(
            app.state.network_context.snapshot(), headers={"Cache-Control": "no-store"}
        )

    # ---- 顶部统计（WBS-22.05/06）----
    @app.get("/api/stats", dependencies=[api], tags=["stats"])
    def get_stats() -> dict[str, Any]:
        ctx = _Ctx(app)
        reg = ctx.registry
        sync_status(ctx.workspace, ctx.config, ctx.registry)
        counts = reg.status_counts()
        # 类型分布
        rows = reg.list_instances()
        type_dist: dict[str, int] = {}
        db_count = 0
        for row in rows:
            kind = str(row.get("kind") or "unknown")
            type_dist[kind] = type_dist.get(kind, 0) + 1
            if row.get("has_database"):
                db_count += 1
        host = host_resources(root=ctx.workspace.root)
        return {
            "counts": {
                "total": len(rows),
                Status.RUNNING.value: counts.get(Status.RUNNING.value, 0),
                Status.STOPPED.value: counts.get(Status.STOPPED.value, 0),
                Status.PENDING.value: counts.get(Status.PENDING.value, 0),
                Status.FAILED.value: counts.get(Status.FAILED.value, 0),
                Status.BUILDING.value: counts.get(Status.BUILDING.value, 0),
                # DEV-043：可恢复的异常态也纳入统计（BUG-081）
                Status.GATEWAY_DOWN.value: counts.get(Status.GATEWAY_DOWN.value, 0),
                Status.CONFIG_INVALID.value: counts.get(Status.CONFIG_INVALID.value, 0),
            },
            "typeDistribution": type_dist,
            "databaseCount": db_count,
            "portPool": _port_pool_summary(ctx),
            "host": host.to_dict(),
        }

    # ---- 实例列表（WBS-22.03）----
    @app.get("/api/instances", dependencies=[api], tags=["instances"])
    def list_instances() -> dict[str, Any]:
        from local_webpage_access.access_workflow import maybe_throttled_lan_refresh
        from local_webpage_access.lifecycle import list_redundant_instances

        ctx = _Ctx(app)
        # 先观测回写，再取快照（状态尽量新鲜）
        sync_status(ctx.workspace, ctx.config, ctx.registry)
        # IMP-040 R2/R3：旁路漂移检测 + 节流落盘（读时合成由 status 负责）
        try:
            maybe_throttled_lan_refresh(ctx.workspace, ctx.config, ctx.registry)
        except Exception:  # noqa: BLE001 — 旁路失败不阻断列表
            log.debug("列表旁路 LAN refresh 失败", exc_info=True)
        statuses = all_statuses(ctx.workspace, ctx.config, ctx.registry)
        # IMP-019（WBS-22.13）：标注冗余实例（同 zip 指纹分组中非最早者），
        # 前端据此显示冗余徽章 / 黄色边框 / 行内删除。
        # issue #31：同时附带 configLossReasons，供「批量删除冗余」弹窗展示
        # 哪些目标携带独立配置（路径别名 / buildEnv）将被跳过。
        redundant_descs = list_redundant_instances(ctx.workspace, ctx.registry)
        reasons_map = {r["id"]: r.get("configLossReasons") or [] for r in redundant_descs}
        desc_map = {r["id"]: r for r in redundant_descs}
        items: list[dict[str, Any]] = []
        for snap in statuses:
            data = snap.to_dict()
            data["redundant"] = snap.id in reasons_map
            data["configLossReasons"] = reasons_map.get(snap.id) or []
            desc = desc_map.get(snap.id, {})
            data["skipReasons"] = desc.get("skipReasons") or []
            if desc:
                data["pathAlias"] = desc.get("pathAlias")
                data["updatedAt"] = desc.get("updatedAt")
            items.append(data)
        return {"instances": items}

    @app.patch("/api/instances/{instance_id}/settings", dependencies=[api], tags=["instances"])
    def configure_instance(instance_id: str, payload: dict[str, Any] = Body(...)) -> dict[str, Any]:
        from local_webpage_access.instance_settings import update_instance_settings

        ctx = _Ctx(app)
        try:
            manifest = update_instance_settings(ctx.workspace, ctx.registry, instance_id, payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "ok": True,
            "id": manifest.id,
            "redundancyAcknowledged": manifest.redundancyAcknowledged,
            # S3-05：挂载配置（非容器实例为 None）；改后 restart 生效
            "extraVolumes": manifest.container.extraVolumes if manifest.container else None,
        }

    # ---- IMP-040：显式刷新访问地址（薄封装 refresh_network_entries）----
    @app.post("/api/access/refresh", dependencies=[api], tags=["access"])
    def refresh_access_urls() -> dict[str, Any]:
        from local_webpage_access.access import refresh_network_entries

        ctx = _Ctx(app)
        report = refresh_network_entries(ctx.workspace, ctx.config, ctx.registry)
        return {"ok": True, **report.to_dict()}

    @app.get("/api/build-proxy", dependencies=[api], tags=["config"])
    def get_build_proxy() -> dict[str, Any]:
        from local_webpage_access.config import load_config

        ctx = _Ctx(app)
        # CLI 直接改 config.json 后内存配置已过期；按写入侧同一口径读磁盘最新值。
        proxy = load_config(ctx.workspace).buildProxy
        return {"enabled": proxy.enabled, "url": proxy.url, "network": proxy.network}

    @app.get("/api/build-proxy/detect", dependencies=[api], tags=["config"])
    def detect_build_proxy() -> dict[str, Any]:
        from local_webpage_access.build_proxy import detect_system_proxy

        try:
            return {"url": detect_system_proxy()}
        except OSError as exc:
            raise HTTPException(status_code=500, detail="读取系统代理失败，请手动填写") from exc

    @app.put("/api/build-proxy", dependencies=[api], tags=["config"])
    def put_build_proxy(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        from pydantic import ValidationError

        from local_webpage_access.build_proxy import write_build_proxy
        from local_webpage_access.config import BuildProxy

        ctx = _Ctx(app)
        try:
            proxy = BuildProxy.model_validate(
                {
                    "enabled": _body_bool(payload, "enabled", False),
                    "url": "" if payload.get("url") is None else str(payload.get("url")),
                    "network": payload.get("network"),
                }
            )
        except ValidationError as exc:
            message = "代理配置无效"
            if exc.errors():
                message = str(exc.errors()[0].get("msg") or message)
                message = message.removeprefix("Value error, ")
            raise HTTPException(status_code=400, detail=message) from exc
        saved = write_build_proxy(
            ctx.workspace.config_path, proxy, preserve_network="network" not in payload
        )
        app.state.config.buildProxy = saved
        return {"ok": True, "enabled": saved.enabled, "url": saved.url, "network": saved.network}

    @app.post(
        "/api/instances/{instance_id}/lan-observation",
        dependencies=[api],
        tags=["access"],
    )
    def record_instance_lan_observation(
        instance_id: str, payload: dict[str, Any] = Body(default={})
    ) -> dict[str, Any]:
        from local_webpage_access.access import record_lan_observation
        from local_webpage_access.errors import LwaError
        from local_webpage_access.status import instance_status

        ctx = _Ctx(app)
        vantage = str(payload.get("vantage") or "").strip()
        protocol = str(payload.get("protocol") or "").strip()
        evidence = str(payload.get("evidence") or "").strip()
        url = payload.get("url")
        status_raw = payload.get("statusCode", payload.get("status"))
        status_code: int | None = None
        if status_raw is not None:
            try:
                status_code = int(status_raw)
            except (TypeError, ValueError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": {
                            "code": "LAN_OBSERVATION_INVALID",
                            "message": "statusCode 必须是整数",
                        }
                    },
                ) from exc
        try:
            result = record_lan_observation(
                ctx.workspace,
                ctx.config,
                instance_id,
                vantage=vantage,
                protocol=protocol,
                evidence=evidence,
                status_code=status_code,
                url=str(url).strip() if url else None,
            )
        except LwaError as exc:
            code = (
                status.HTTP_404_NOT_FOUND
                if exc.code == "INSTANCE_NOT_FOUND"
                else status.HTTP_400_BAD_REQUEST
            )
            raise HTTPException(
                status_code=code,
                detail={"error": {"code": exc.code, "message": exc.message}},
            ) from exc
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {"ok": True, **result, "instance": snap.to_dict()}

    # ---- IMP-037：网关后端原子切换（薄封装 switch_gateway）----
    @app.post("/api/gateway/switch", dependencies=[api], tags=["gateway"])
    def switch_gateway_backend(payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        from local_webpage_access.gateway_switch import switch_gateway

        ctx = _Ctx(app)
        backend = str(payload.get("backend") or payload.get("target") or "").strip()
        if not backend:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "GATEWAY_BACKEND_INVALID",
                        "message": "缺少 backend（caddy|builtin）",
                    }
                },
            )
        dry_run = _body_bool(payload, "dryRun", False)
        review = _body_bool(payload, "review", True)
        result = switch_gateway(
            ctx.workspace,
            ctx.config,
            ctx.registry,
            backend,
            dry_run=dry_run,
            review=review,
        )
        body = result.to_dict()
        if not result.ok:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "gateway_switch_failed",
                        "message": result.error or "网关切换失败",
                        "result": body,
                    }
                },
            )
        return body

    # ---- 实例详情（WBS-22.04）----
    @app.get("/api/instances/{instance_id}", dependencies=[api], tags=["instances"])
    def get_instance(instance_id: str) -> dict[str, Any]:
        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap_data = snap.to_dict()
        manifest = _load_manifest_dict(ctx.workspace, instance_id)
        if manifest and not manifest.get("_error"):
            from local_webpage_access.visibility_runtime import uses_visibility_model

            if uses_visibility_model(ctx.config):
                # 新模型详情页不得把 manifest.network 里陈旧/未授权 URL 回传给前端。
                manifest = dict(manifest)
                network = manifest.get("network")
                if isinstance(network, dict):
                    sanitized = dict(network)
                    sanitized["lanUrl"] = snap_data.get("lanUrl")
                    sanitized["routeUrl"] = snap_data.get("routeUrl")
                    if "routeHost" in sanitized:
                        sanitized["routeHost"] = snap_data.get("routeHost")
                    manifest["network"] = sanitized
        builds = ctx.registry.list_builds(instance_id, limit=20)
        events = ctx.registry.list_events(instance_id, limit=30)
        resources = ctx.registry.get_resources(instance_id)
        dev_server_warning = None
        if manifest and manifest.get("runtime") == "docker-compose":
            from local_webpage_access.scanner import dev_server_fallback_warning

            entry = manifest.get("entry") or {}
            if isinstance(entry, dict):
                dev_server_warning = dev_server_fallback_warning(entry.get("start"))
        return {
            "instance": snap_data,
            "manifest": manifest,
            "devServerWarning": dev_server_warning,
            "builds": [_camelize_keys(row) for row in builds],
            "events": [_camelize_keys(row) for row in events],
            "resources": _camelize_keys(resources) if resources else None,
            # S3-01：版本留档面板（非容器实例为 None）
            "versions": versions_payload(ctx.workspace, ctx.config, ctx.registry, instance_id),
            # S3-04：最近操作抽屉（合并事件、构建与 lastOperation）
            "timeline": timeline_payload(ctx, instance_id, manifest, limit=20),
        }

    # ---- 日志（WBS-22.07）----
    @app.get(
        "/api/instances/{instance_id}/logs",
        dependencies=[api],
        tags=["instances"],
    )
    def get_logs(
        instance_id: str,
        category: str = Query("run", description="build/run/gateway/import/scan"),
        tail: int = Query(200, ge=1, le=5000),
    ) -> dict[str, Any]:
        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        from local_webpage_access.logs import list_logs, read_log

        text = read_log(ctx.workspace, instance_id, category, tail=tail)
        return {
            "instanceId": instance_id,
            "category": category,
            "available": [i.category for i in list_logs(ctx.workspace, instance_id)],
            "content": text or "",
        }

    # ---- 资源（WBS-22.06）----
    @app.get(
        "/api/instances/{instance_id}/resources",
        dependencies=[api],
        tags=["instances"],
    )
    def get_resources(instance_id: str) -> dict[str, Any]:
        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        info = instance_resources(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {"instanceId": instance_id, "resources": info.to_dict()}

    # ---- 操作（WBS-22.08）----
    def _docker_ops_blocked_reason(ctx: _Ctx, instance_id: str) -> str | None:
        """BUG-237：容器生命周期在 Docker 能力降级时服务端 fail-closed。

        返回阻断原因字符串；允许操作时返回 None。静态实例不受 Docker 权限影响。
        """
        row = ctx.registry.get_instance(instance_id) or {}
        runtime = str(row.get("runtime") or "")
        serving = str(row.get("serving_mode") or row.get("servingMode") or "")
        is_container = runtime in ("docker-compose", "container") or serving == "container"
        if not is_container:
            # 静态站点不受 Docker 权限影响
            return None
        # 评审-组4：原注释宣称"再看 registry runtime_access"，与实现不符。实测口径
        # （test_container_lifecycle_ignores_stale_instance_permission_when_live_ready）
        # 是**有意的**：陈旧 permission_denied 观测不阻断，以实时能力探测为准，
        # 避免历史观测把已修复的权限问题永久锁死容器操作。修正注释而非行为。
        try:
            from local_webpage_access.capability import collect_capability_report

            report = collect_capability_report(
                workspace_root=ctx.workspace.root,
                role="manager",
                config_profile=getattr(ctx.config, "profile", None),
            )
            caps = report.to_dict()["capabilities"]
            if caps.get("sessionRefreshRequired"):
                return "sessionRefreshRequired：请重新登录后执行 lwa setup --full --resume"
            for key, label in (
                ("managerDockerAccess", "manager"),
                ("dockerAccess", "docker"),
            ):
                if caps.get(key) == "permission_denied":
                    return f"{label} 无 Docker 权限（{key}=permission_denied）"
        except Exception:  # noqa: BLE001 — 探测失败时 fail-closed
            return "无法确认 Docker 能力，拒绝容器操作"
        return None

    def _require_local_directory_permission(request: Request, action: str) -> None:
        """远程选取/切换宿主机目录是独立的本地管理员权限。

        权限矩阵：
        - 本机回环管理员（有效管理 token）：可选取新目录、换源与刷新关联源；
        - 远程管理员（有效管理 token）：仅可刷新既有关联目录源（同目录/省略 sourceDir）；
        - Agent 通道（独立凭据）：仅本机 owner 且落在 allowedSourceRoots 的受控源。
        拒绝发生在任何目录扫描/打包之前。
        """
        if _is_localhost_client(request):
            return
        from local_webpage_access.redaction import redact_text

        log.warning(
            "audit source-dir denied action=%s reason=remote_host_directory_forbidden",
            action,
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": {
                    "code": "host_directory_forbidden",
                    "message": redact_text(
                        f"拒绝{action}：远程管理仅可刷新既有关联目录源，选取新目录或换源需在本机管理页操作"
                    ),
                }
            },
        )

    def _directory_source_plan(
        ctx: _Ctx, instance_id: str, raw_source_dir: Any
    ) -> tuple[bool, str | None, str | None]:
        """返回 ``(需换源, 规范化候选目录, 已关联目录)``，仅读 manifest 不扫描目录。"""
        from local_webpage_access.models import InstanceManifest

        path = ctx.workspace.app_manifest_path(instance_id)
        if not path.is_file():
            return False, None, None
        manifest = InstanceManifest.load(path)
        source_kind = getattr(manifest, "sourceKind", "zip")
        recorded = getattr(manifest, "sourceDirPath", None)
        recorded_resolved: str | None = None
        if recorded:
            try:
                recorded_resolved = str(Path(str(recorded)).resolve())
            except OSError:
                recorded_resolved = str(recorded)
        if raw_source_dir is None:
            return False, None, recorded_resolved
        raw_text = str(raw_source_dir).strip()
        if not raw_text:
            return False, None, recorded_resolved
        try:
            candidate = str(Path(raw_text).resolve())
        except OSError:
            candidate = raw_text
        if source_kind != "folder" or not recorded_resolved:
            return True, candidate, recorded_resolved
        return candidate != recorded_resolved, candidate, recorded_resolved

    def _update_docker_preflight(
        ctx: _Ctx, instance_id: str, *, restart: bool, action: str
    ) -> bool:
        """在更新写入源码前预判是否会触发容器 rebuild；必要时复用统一门禁。"""
        if not restart:
            return False
        from local_webpage_access.models import DesiredState, InstanceManifest, Runtime

        path = ctx.workspace.app_manifest_path(instance_id)
        is_container = False
        wants_running = False
        if path.is_file():
            manifest = InstanceManifest.load(path)
            is_container = manifest.runtime == Runtime.DOCKER_COMPOSE
            wants_running = manifest.desiredState == DesiredState.RUNNING
        else:
            row = ctx.registry.get_instance(instance_id) or {}
            runtime = str(row.get("runtime") or "")
            serving = str(row.get("serving_mode") or row.get("servingMode") or "")
            is_container = runtime in ("docker-compose", "container") or serving == "container"
            wants_running = str(row.get("desired_state") or "") == "running"
        if not (is_container and wants_running):
            return False
        blocked = _docker_ops_blocked_reason(ctx, instance_id)
        if blocked is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "capability_denied",
                        "message": f"拒绝 {action}：{blocked}",
                        "detail": {"stage": "preflight", "sourceUpdated": False},
                    }
                },
            )
        return True

    def _update_docker_recheck(
        ctx: _Ctx, instance_id: str, result: Any, *, action: str
    ) -> None:
        """源码已同步、执行 rebuild/restart 前复查统一 Docker 门禁。"""
        if not (getattr(result, "needs_rebuild", False) or getattr(result, "needs_restart", False)):
            return
        blocked = _docker_ops_blocked_reason(ctx, instance_id)
        if blocked is not None:
            log.warning(
                "audit update-runtime blocked action=%s instance=%s sourceUpdated=true",
                action,
                instance_id,
            )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "capability_denied",
                        "message": f"拒绝 {action} 的运行时操作：{blocked}",
                        "detail": {"stage": "pre_execute", "sourceUpdated": True},
                    }
                },
            )

    def _update_runtime_semantics(
        result: Any, *, restarted: bool, rebuilt_runtime: bool
    ) -> dict[str, Any]:
        if rebuilt_runtime:
            action = "rebuild"
        elif restarted:
            action = "restart"
        elif getattr(result, "skipped", False):
            action = "none"
        else:
            action = "source_only"
        return {
            "runtimeAction": action,
            "sourceOnly": action == "source_only",
            "runtimeUpdated": action in {"rebuild", "restart"},
        }

    def _lifecycle_op(
        instance_id: str,
        op: Callable[..., Any],
        *,
        label: str,
        expected_revision: int | None = None,
        op_accepts_revision: bool = True,
        **kwargs: Any,
    ) -> dict[str, Any]:
        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        # IMP-039：cancelling 期间禁止其它生命周期操作（取消本身走独立路由）
        row = ctx.registry.get_instance(instance_id)
        if row and str(row.get("status") or "") == Status.CANCELLING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancelling",
                        "message": f"实例正在取消构建，暂时不能 {label}",
                    }
                },
            )
        # S2-09 / BUG-751：乐观并发预检——锁外早败，给出友好 409；权威复核在
        # 各 op 持实例锁内完成（_ensure_revision_locked）。不传保持兼容。
        if expected_revision is not None:
            current = ctx.registry.get_revision(instance_id)
            if current is None or int(current) != int(expected_revision):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error": {
                            "code": "revision_conflict",
                            "message": (
                                f"实例已被其他操作更新（期望 revision="
                                f"{int(expected_revision)}，当前 {current}），请刷新后重试"
                            ),
                            "expected": int(expected_revision),
                            "actual": current,
                        }
                    },
                )
        blocked = _docker_ops_blocked_reason(ctx, instance_id)
        if blocked is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "capability_denied",
                        "message": f"拒绝 {label}：{blocked}",
                    }
                },
            )
        # 仅在调用方提供 expected_revision 时透传：底层 op 缺省 None 行为不变，
        # 也不破坏既有 monkeypatch 桩（未声明该关键字参数）
        if expected_revision is not None and op_accepts_revision:
            kwargs["expected_revision"] = expected_revision
        op(ctx.workspace, ctx.config, ctx.registry, instance_id, **kwargs)
        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {"instanceId": instance_id, "action": label, "instance": snap.to_dict()}

    @app.post("/api/instances/{instance_id}/start", dependencies=[api], tags=["instances"])
    def start_op(
        instance_id: str,
        fallback_policy: str = Query(
            "confirm",
            description="降级策略：confirm（默认）/ auto-equivalent / disabled",
        ),
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
    ) -> dict[str, Any]:
        """启动实例。

        C.R03：当 top-1 候选失败且存在等价 fallback 时：

        - ``fallback_policy=confirm``（默认）：返回 ``pendingConfirmation`` 响应，
          前端展示后用户选择降级则调用 ``/confirm-fallback`` 重试。
        - ``fallback_policy=auto-equivalent``：自动降级（需显式指定）。
        - ``fallback_policy=disabled``：不降级，直接返回失败。
        """
        from local_webpage_access.lifecycle import (
            FallbackConfirmationRequired,
            start_instance,
        )

        # 评审-组4：fallback_policy 是自由字符串，typo 会静默落入 auto-equivalent
        # 分支（自动降级）；非法值直接 400。
        if fallback_policy not in {"confirm", "auto-equivalent", "disabled"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": (
                            f"fallback_policy 仅支持 confirm / auto-equivalent / disabled，"
                            f"收到 {fallback_policy!r}"
                        ),
                    }
                },
            )

        try:
            return _lifecycle_op(
                instance_id,
                start_instance,
                label="start",
                fallback_policy=fallback_policy,
                expected_revision=expected_revision,
            )
        except FallbackConfirmationRequired as fcr:
            # C.R03：返回结构化待确认响应（非错误，而是需要用户决策）
            return {
                "instanceId": instance_id,
                "action": "start",
                "pendingConfirmation": True,
                "primaryFailure": fcr.primary_failure,
                "equivalentCandidates": fcr.equivalent_candidates,
                "hint": ("调用 /api/instances/{instance_id}/confirm-fallback 以确认降级到等价候选"),
            }

    @app.post(
        "/api/instances/{instance_id}/confirm-fallback",
        dependencies=[api],
        tags=["instances"],
    )
    def confirm_fallback_op(
        instance_id: str,
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
    ) -> dict[str, Any]:
        """C.R03：确认降级到等价 fallback 候选。

        用户在管理页确认后调用此端点，以 ``auto-equivalent`` 策略重试启动。
        幂等性：若实例已在 fallback 后运行，直接返回当前状态。
        """
        from local_webpage_access.lifecycle import start_instance

        return _lifecycle_op(
            instance_id,
            start_instance,
            label="start",
            fallback_policy="auto-equivalent",
            expected_revision=expected_revision,
        )

    @app.post("/api/instances/{instance_id}/stop", dependencies=[api], tags=["instances"])
    def stop_op(
        instance_id: str,
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
    ) -> dict[str, Any]:
        from local_webpage_access.lifecycle import stop_instance_op

        return _lifecycle_op(
            instance_id, stop_instance_op, label="stop", expected_revision=expected_revision
        )

    @app.post(
        "/api/instances/{instance_id}/restart",
        dependencies=[api],
        tags=["instances"],
    )
    def restart_op(
        instance_id: str,
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
    ) -> dict[str, Any]:
        from local_webpage_access.lifecycle import restart_instance

        return _lifecycle_op(
            instance_id, restart_instance, label="restart", expected_revision=expected_revision
        )

    @app.post(
        "/api/instances/{instance_id}/rebuild",
        dependencies=[api],
        tags=["instances"],
    )
    def rebuild_op(
        instance_id: str,
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
        expected_desired_state: str | None = Query(
            None,
            alias="expectedDesiredState",
            description="运行状态前置条件：取得实例锁后复核 manifest.desiredState，不符返回 409 state_conflict",
        ),
        force: bool = Query(
            False,
            description="issue #141：确认继续执行会删除前端产物目录的旧 buildHooks",
        ),
    ) -> dict[str, Any]:
        from local_webpage_access.lifecycle import rebuild_instance

        # issue #8：把 rebuild 前的源码陈旧警告透出到响应（不阻断重建）
        stale_warnings: list[str] = []
        extra: dict[str, Any] = {}
        if force:
            extra["force_hooks"] = True
        if expected_desired_state is not None:
            extra["expected_desired_state"] = expected_desired_state
        result = _lifecycle_op(
            instance_id,
            rebuild_instance,
            label="rebuild",
            out=stale_warnings,
            expected_revision=expected_revision,
            **extra,
        )
        if stale_warnings:
            result["sourceStaleWarnings"] = stale_warnings
        return result

    @app.post(
        "/api/instances/{instance_id}/cancel-build",
        dependencies=[api],
        tags=["instances"],
    )
    def cancel_build_op(instance_id: str) -> dict[str, Any]:
        """IMP-039：取消排队中或进行中的构建。

        返回结构化 ``outcome``（cancelled / cancel_failed / noop / already_done），
        不在仅收到请求时假报成功。
        """
        from local_webpage_access.lifecycle import cancel_build

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        result = cancel_build(ctx.workspace, ctx.config, ctx.registry, instance_id)
        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        outcome = getattr(result, "outcome", "unknown")
        payload = {
            "instanceId": instance_id,
            "action": "cancel-build",
            "outcome": outcome,
            "message": getattr(result, "message", "") or "",
            "previousStatus": getattr(result, "previous_status", None),
            "instance": snap.to_dict(),
        }
        if outcome == "cancel_failed":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancel_failed",
                        "message": payload["message"] or "构建取消失败",
                        "outcome": outcome,
                    }
                },
            )
        return payload

    @app.post(
        "/api/instances/{instance_id}/recover",
        dependencies=[api],
        tags=["instances"],
    )
    def recover_op(
        instance_id: str,
        expected_revision: int | None = Query(
            None,
            alias="expectedRevision",
            description="S2-09 乐观并发：列表快照里的 revision，不符返回 409 revision_conflict",
        ),
    ) -> dict[str, Any]:
        """DEV-043：恢复 gateway_down / config_invalid / 掉线实例（一键 recover）。

        静态实例先尝试拉起 Caddy master，再 restart 重新托管；容器实例等价 restart。
        """
        from local_webpage_access.lifecycle import recover_instance

        # BUG-837：recover_instance 已支持 expected_revision（锁内复验），
        # 与其他生命周期操作一致；锁外预检仅用于早败。
        return _lifecycle_op(
            instance_id,
            recover_instance,
            label="recover",
            expected_revision=expected_revision,
            op_accepts_revision=True,
        )

    # ---- S3-01 / S3-04：操作时间线、版本留档与有限回滚（S3-06 拆到子模块）----
    register_history_routes(
        app,
        api=api,
        docker_ops_blocked_reason=_docker_ops_blocked_reason,
    )

    @app.post(
        "/api/instances/{instance_id}/remove",
        dependencies=[api],
        tags=["instances"],
    )
    def remove_op(
        instance_id: str,
        purge: bool = Query(False, description="同时删除实例磁盘数据"),
        force: bool = Query(False, description="强制移除（跳过 data/ 非空检查）"),
        payload: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """IMP-019：移除单个实例（管理页行内删除 / 冗余清理）。

        默认仅停服 + 清 registry，保留 ``apps/<id>/``；``purge=true`` 额外删磁盘，
        data/ 非空时须同时 ``force=true``。
        """
        from local_webpage_access.lifecycle import remove_instance

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        row = ctx.registry.get_instance(instance_id) or {}
        if row.get("status") == Status.CANCELLING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancelling",
                        "message": "实例正在取消构建，暂时不能 remove",
                    }
                },
            )
        if (purge or force) and str(payload.get("confirmId") or "") != instance_id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "confirmation_required",
                        "message": "彻底删除必须提交与实例 ID 完全相同的 confirmId",
                    }
                },
            )
        try:
            remove_instance(
                ctx.workspace,
                ctx.config,
                ctx.registry,
                instance_id,
                purge=purge,
                force=force,
            )
        except LwaError as exc:
            code = _lwa_error_code(exc)
            http_status = _ERROR_STATUS.get(code, status.HTTP_500_INTERNAL_SERVER_ERROR)
            # IMP-041：破坏性 API 审计（无 token）
            log.info(
                "audit remove instance=%s purge=%s force=%s status=%s code=%s",
                instance_id,
                str(purge).lower(),
                str(force).lower(),
                http_status,
                code,
            )
            raise
        log.info(
            "audit remove instance=%s purge=%s force=%s status=200 code=ok",
            instance_id,
            str(purge).lower(),
            str(force).lower(),
        )
        return {
            "instanceId": instance_id,
            "action": "remove",
            "purge": purge,
            "force": force,
        }

    @app.post(
        "/api/instances/{instance_id}/update",
        dependencies=[api],
        tags=["instances"],
    )
    def update_op(instance_id: str, payload: dict[str, Any] = Body(default={})) -> dict[str, Any]:
        """IMP-009：用新 zip 原地更新实例（保留 id/hostPort/data/）。

        Body: ``{"zipPath": "inbox/foo.zip", "restart": true, "keepData": true,
        "forceKindChange": false}``。``zipPath`` 相对路径以 ``inbox/`` 为根。
        """
        from local_webpage_access.importer import Importer

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        row = ctx.registry.get_instance(instance_id) or {}
        if row.get("status") == Status.CANCELLING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancelling",
                        "message": "实例正在取消构建，暂时不能 update",
                    }
                },
            )

        raw_zip = str(payload.get("zipPath") or "").strip()
        if not raw_zip:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": "缺少 zipPath",
                    }
                },
            )
        zip_path = Path(raw_zip)
        if not zip_path.is_absolute():
            # 相对路径以 inbox/ 为根（管理页选择 inbox 内文件）
            zip_path = ctx.workspace.inbox / raw_zip
        zip_path = zip_path.resolve()
        inbox_root = ctx.workspace.inbox.resolve()
        try:
            zip_path.relative_to(inbox_root)
        except ValueError as exc:
            raise PathError(
                "zipPath 必须位于工作区 inbox/ 目录内",
                path=str(zip_path),
                inbox=str(inbox_root),
            ) from exc

        restart = _body_bool(payload, "restart", True)
        keep_data = _body_bool(payload, "keepData", True)
        force_kind_change = _body_bool(payload, "forceKindChange", False)
        # S2-09 / BUG-751：可选乐观并发 revision（zip 更新在 importer 锁内复核）
        expected_revision = _body_optional_int(payload, "expectedRevision")
        allow_source_change = _api_bool(
            payload, "allowSourceChange", "allow_source_change"
        )
        confirm_continue_public = _api_bool(
            payload, "confirmContinuePublic", "confirm_continue_public"
        )
        _update_docker_preflight(ctx, instance_id, restart=restart, action="update")

        importer = Importer(ctx.workspace, ctx.config, ctx.registry)
        result = importer.update_zip(
            zip_path,
            instance_id,
            restart=restart,
            keep_data=keep_data,
            yes=True,  # API 路径非交互
            dry_run=False,
            force_kind_change=force_kind_change,
            expected_revision=expected_revision,
            allow_source_change=allow_source_change,
            confirm_continue_public=confirm_continue_public,
        )
        _update_docker_recheck(ctx, instance_id, result, action="update")

        restarted = False
        rebuilt_runtime = False
        rev_kwargs = _post_update_revision_kwargs(ctx.registry, instance_id, expected_revision)
        if result.needs_rebuild:
            from local_webpage_access.lifecycle import rebuild_instance

            rebuild_instance(
                ctx.workspace,
                ctx.config,
                ctx.registry,
                instance_id,
                **rev_kwargs,
                # DEV-170：API 更新源码后与 import --update 同口径，先执行
                # 用户配置的宿主预构建，再构建镜像。
                host_build=True,
            )
            rebuilt_runtime = True
        elif result.needs_restart:
            from local_webpage_access.lifecycle import restart_instance

            restart_instance(ctx.workspace, ctx.config, ctx.registry, instance_id, **rev_kwargs)
            restarted = True

        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {
            "instanceId": instance_id,
            "action": "update",
            "skipped": result.skipped,
            "rebuilt": result.rebuilt,
            "restarted": restarted,
            "rebuiltRuntime": rebuilt_runtime,
            "needsRebuild": result.needs_rebuild,
            "prevHash": result.prev_hash,
            "zipHash": result.zip_hash,
            **_update_runtime_semantics(
                result, restarted=restarted, rebuilt_runtime=rebuilt_runtime
            ),
            "instance": snap.to_dict(),
        }

    @app.post(
        "/api/instances/{instance_id}/update-from-dir",
        dependencies=[api],
        tags=["instances"],
    )
    def update_from_dir_op(
        instance_id: str, request: Request, payload: dict[str, Any] = Body(default={})
    ) -> dict[str, Any]:
        """IMP-047：从关联文件夹源更新实例。

        Body: ``{"restart": true, "keepData": true, "forceKindChange": false}``。
        仅对 ``sourceKind=folder`` 的实例有效；源目录从 manifest 的
        ``sourceDirPath`` 读取。
        """
        from local_webpage_access.importer import Importer

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        row = ctx.registry.get_instance(instance_id) or {}
        if row.get("status") == Status.CANCELLING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancelling",
                        "message": "实例正在取消构建，暂时不能 update",
                    }
                },
            )

        restart = _body_bool(payload, "restart", True)
        keep_data = _body_bool(payload, "keepData", True)
        force_kind_change = _body_bool(payload, "forceKindChange", False)
        allow_source_change = _api_bool(
            payload, "allowSourceChange", "allow_source_change", "allowSourceDirChange"
        )
        confirm_continue_public = _api_bool(
            payload, "confirmContinuePublic", "confirm_continue_public"
        )
        # S2-09 / BUG-751：可选乐观并发 revision（importer 锁内复核）
        expected_revision = _body_optional_int(payload, "expectedRevision")
        source_dir = payload.get("sourceDir") or payload.get("source_dir") or None
        changing_source, _candidate, _recorded = _directory_source_plan(
            ctx, instance_id, source_dir
        )
        if changing_source:
            # 换源属于独立的主机目录权限，必须在 validate/pack 之前判定。
            _require_local_directory_permission(request, "目录源换源")
            if not allow_source_change:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "error": {
                            "code": "source_change_confirm",
                            "message": (
                                f"传入目录与实例 {instance_id} 已关联源目录不一致；"
                                "换源需显式允许（allowSourceChange=true）"
                            ),
                        }
                    },
                )

        _update_docker_preflight(ctx, instance_id, restart=restart, action="update-from-dir")

        importer = Importer(ctx.workspace, ctx.config, ctx.registry)
        result = importer.update_from_dir(
            instance_id,
            source_dir=source_dir,
            restart=restart,
            keep_data=keep_data,
            yes=True,
            dry_run=False,
            force_kind_change=force_kind_change,
            expected_revision=expected_revision,
            allow_source_dir_change=allow_source_change,
            confirm_continue_public=confirm_continue_public,
        )
        _update_docker_recheck(ctx, instance_id, result, action="update-from-dir")
        permission_kind = "local_loopback" if _is_localhost_client(request) else "remote_admin"
        if result.source_dir_changed or changing_source:
            ctx.registry.add_event(
                instance_id,
                "security",
                f"目录源换源已授权（权限={permission_kind}；"
                f"sourceDir={result.new_source_dir or _candidate or source_dir}）",
            )
        elif not result.skipped:
            ctx.registry.add_event(
                instance_id,
                "update",
                f"关联目录源刷新已授权（权限={permission_kind}）",
            )

        restarted = False
        rebuilt_runtime = False
        rev_kwargs = _post_update_revision_kwargs(ctx.registry, instance_id, expected_revision)
        if result.needs_rebuild:
            from local_webpage_access.lifecycle import rebuild_instance

            rebuild_instance(
                ctx.workspace,
                ctx.config,
                ctx.registry,
                instance_id,
                **rev_kwargs,
                # DEV-170：API 更新源码后与 import --update 同口径，先执行
                # 用户配置的宿主预构建，再构建镜像。
                host_build=True,
            )
            rebuilt_runtime = True
        elif result.needs_restart:
            from local_webpage_access.lifecycle import restart_instance

            restart_instance(ctx.workspace, ctx.config, ctx.registry, instance_id, **rev_kwargs)
            restarted = True

        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {
            "instanceId": instance_id,
            "action": "update-from-dir",
            "skipped": result.skipped,
            "rebuilt": result.rebuilt,
            "restarted": restarted,
            "rebuiltRuntime": rebuilt_runtime,
            "needsRebuild": result.needs_rebuild,
            "prevHash": result.prev_hash,
            "zipHash": result.zip_hash,
            **_update_runtime_semantics(
                result, restarted=restarted, rebuilt_runtime=rebuilt_runtime
            ),
            "instance": snap.to_dict(),
        }

    @app.post(
        "/api/import-from-dir",
        dependencies=[api],
        tags=["instances"],
    )
    def import_from_dir_op(
        request: Request,
        payload: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """IMP-047：从本机文件夹源导入新实例。

        Body: ``{"sourceDir": "/abs/path/to/src", "name": "可选名",
        "pathAlias": "可选别名"}``。
        """
        from local_webpage_access.importer import Importer

        ctx = _Ctx(app)
        # 远程选取新宿主机目录属于独立权限：必须在扫描/打包前终止。
        _require_local_directory_permission(request, "导入主机目录")

        source_dir = str(payload.get("sourceDir") or "").strip()
        if not source_dir:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": "缺少 sourceDir",
                    }
                },
            )

        name = payload.get("name") or None
        path_alias = payload.get("pathAlias") or None
        if path_alias is not None:
            path_alias = str(path_alias).strip() or None

        visibility = _api_import_visibility(payload.get("visibility"))
        importer = Importer(ctx.workspace, ctx.config, ctx.registry)
        try:
            result = importer.import_from_dir(
                source_dir,
                name=name,
                path_alias=path_alias,
                on_conflict="error",
                visibility=visibility,
            )
        except LwaError as exc:
            code = _lwa_error_code(exc)
            http_status = _ERROR_STATUS.get(code, status.HTTP_400_BAD_REQUEST)
            raise HTTPException(
                status_code=http_status,
                detail={"error": {"code": code, "message": exc.message or str(exc)}},
            ) from exc

        ctx.registry.add_event(
            result.instance_id,
            "security",
            f"主机目录导入已授权（权限=local_loopback；sourceDir={source_dir}）",
        )
        # 对齐 daemon process_zip：识别成功且档位轻量则自动部署
        from local_webpage_access.daemon import try_auto_start_after_import

        auto_start = try_auto_start_after_import(
            ctx.workspace,
            ctx.config,
            ctx.registry,
            result,
            log_prefix="import-from-dir",
        )

        sync_status(ctx.workspace, ctx.config, ctx.registry, result.instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, result.instance_id)
        return {
            "instanceId": result.instance_id,
            "action": "import-from-dir",
            "autoStart": auto_start,
            "visibility": result.visibility,
            "visibilityWarnings": list(result.visibility_warnings or []),
            "instance": snap.to_dict(),
        }

    @app.post(
        "/api/import-from-git",
        dependencies=[api],
        tags=["instances"],
    )
    def import_from_git_op(
        payload: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """IMP-065：从 GitHub 仓库一键导入新实例。

        Body: ``{"url": "https://github.com/<owner>/<repo>", "ref": "可选分支/标签",
        "subdir": "可选子目录", "name": "可选名", "pathAlias": "可选别名"}``。

        错误体 ``error.detail.kind`` 携带闭集 errorKind（``invalid_url`` /
        ``host_not_allowed`` / ``userinfo_forbidden`` / ``git_missing`` /
        ``remote_unreachable`` / ``ref_not_found`` / ``clone_timeout`` /
        ``size_exceeded``）；与 CLI 同契约。并发导入经 ``import_activity``
        闸门排队，每路独立 tempfile staging。**不限 loopback**（065.d）：
        URL 输入无宿主目录浏览攻击面，LAN 侧由 manager token 把关。
        """
        from local_webpage_access.importer import Importer

        ctx = _Ctx(app)

        url = str(payload.get("url") or "").strip()
        # 空 url 交给 parse_github_url → invalid_url；错误体走 LwaError 处理器
        # 的 error.detail.kind（禁止手工 HTTPException 把 kind 放错层）。

        ref = (str(payload.get("ref") or "").strip() or None) if payload.get("ref") else None
        subdir = (
            (str(payload.get("subdir") or "").strip() or None) if payload.get("subdir") else None
        )
        name = payload.get("name") or None
        path_alias = payload.get("pathAlias") or None
        if path_alias is not None:
            path_alias = str(path_alias).strip() or None

        visibility = _api_import_visibility(payload.get("visibility"))
        importer = Importer(ctx.workspace, ctx.config, ctx.registry)
        # GitSourceError / ZipImportError 等经全局 LwaError 处理器出统一错误体
        # （error.detail.kind 为闭集 errorKind，前端据此出人话提示）
        result = importer.import_from_git(
            url,
            ref=ref,
            subdir=subdir,
            name=name,
            path_alias=path_alias,
            on_conflict="error",
            visibility=visibility,
        )

        # 对齐 daemon / import-from-dir：识别成功且档位轻量则自动部署（065.13）
        from local_webpage_access.daemon import try_auto_start_after_import

        auto_start = try_auto_start_after_import(
            ctx.workspace,
            ctx.config,
            ctx.registry,
            result,
            log_prefix="import-from-git",
        )

        sync_status(ctx.workspace, ctx.config, ctx.registry, result.instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, result.instance_id)
        return {
            "instanceId": result.instance_id,
            "action": "import-from-git",
            "autoStart": auto_start,
            "visibility": result.visibility,
            "visibilityWarnings": list(result.visibility_warnings or []),
            "instance": snap.to_dict(),
        }

    @app.post(
        "/api/instances/{instance_id}/update-from-git",
        dependencies=[api],
        tags=["instances"],
    )
    def update_from_git_op(
        instance_id: str, payload: dict[str, Any] = Body(default={})
    ) -> dict[str, Any]:
        """IMP-065：从 GitHub 远端更新 git 源实例。

        Body: ``{"url": "可选（须与 manifest 一致）", "restart": true,
        "keepData": true, "forceKindChange": false}``。仅对 ``sourceKind=git``
        的实例有效；无 ``url`` 时用 manifest 存储的仓库地址。远端 OID 未变时
        返回 ``skipped=true``（无需更新，零重建）。
        """
        from local_webpage_access.importer import Importer

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        row = ctx.registry.get_instance(instance_id) or {}
        if row.get("status") == Status.CANCELLING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "cancelling",
                        "message": "实例正在取消构建，暂时不能 update",
                    }
                },
            )

        url = (str(payload.get("url") or "").strip() or None) if payload.get("url") else None
        restart = _body_bool(payload, "restart", True)
        keep_data = _body_bool(payload, "keepData", True)
        force_kind_change = _body_bool(payload, "forceKindChange", False)
        # S2-09 / BUG-751：可选乐观并发 revision（importer 锁内复核）
        expected_revision = _body_optional_int(payload, "expectedRevision")
        allow_source_change = _api_bool(
            payload, "allowSourceChange", "allow_source_change"
        )
        confirm_continue_public = _api_bool(
            payload, "confirmContinuePublic", "confirm_continue_public"
        )
        _update_docker_preflight(ctx, instance_id, restart=restart, action="update-from-git")

        importer = Importer(ctx.workspace, ctx.config, ctx.registry)
        ref = (str(payload.get("ref") or "").strip() or None) if payload.get("ref") else None
        subdir = (str(payload.get("subdir") or "").strip() or None) if payload.get("subdir") else None
        result = importer.update_from_git(
            instance_id,
            url=url,
            restart=restart,
            keep_data=keep_data,
            yes=True,
            dry_run=False,
            force_kind_change=force_kind_change,
            expected_revision=expected_revision,
            allow_source_change=allow_source_change,
            confirm_continue_public=confirm_continue_public,
            ref=ref,
            subdir=subdir,
        )
        _update_docker_recheck(ctx, instance_id, result, action="update-from-git")

        restarted = False
        rebuilt_runtime = False
        rev_kwargs = _post_update_revision_kwargs(ctx.registry, instance_id, expected_revision)
        if result.needs_rebuild:
            from local_webpage_access.lifecycle import rebuild_instance

            rebuild_instance(
                ctx.workspace,
                ctx.config,
                ctx.registry,
                instance_id,
                **rev_kwargs,
                # DEV-170：API 更新源码后与 import --update 同口径，先执行
                # 用户配置的宿主预构建，再构建镜像。
                host_build=True,
            )
            rebuilt_runtime = True
        elif result.needs_restart:
            from local_webpage_access.lifecycle import restart_instance

            restart_instance(ctx.workspace, ctx.config, ctx.registry, instance_id, **rev_kwargs)
            restarted = True

        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {
            "instanceId": instance_id,
            "action": "update-from-git",
            "skipped": result.skipped,
            "rebuilt": result.rebuilt,
            "restarted": restarted,
            "rebuiltRuntime": rebuilt_runtime,
            "needsRebuild": result.needs_rebuild,
            "prevHash": result.prev_hash,
            "zipHash": result.zip_hash,
            **_update_runtime_semantics(
                result, restarted=restarted, rebuilt_runtime=rebuilt_runtime
            ),
            "instance": snap.to_dict(),
        }

    @app.post(
        "/api/pick-directory",
        dependencies=[api],
        tags=["instances"],
    )
    def pick_directory_op(request: Request) -> dict[str, str]:
        """IMP-051：在 LWA 宿主机上打开原生目录选择器。

        仅允许 **loopback** 客户端调用（与管理页按钮门禁一致）。局域网/远程
        即使持有 token 也返回 403 ``loopback_required``，避免对话框在无人值守
        的服务器屏幕上弹出。

        成功：``{"path": "/abs/..."}``。取消/无 GUI/超时：400 + 对应 code。
        """
        if not _is_localhost_client(request):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail={
                    "error": {
                        "code": "loopback_required",
                        "message": (
                            "目录选择器仅在本机（127.0.0.1 / ::1）访问管理页时可用；"
                            "请粘贴 LWA 所在机器上的绝对路径，或改用本机地址打开管理页"
                        ),
                    }
                },
            )

        from local_webpage_access.directory_picker import pick_directory

        try:
            path = pick_directory()
        except DirectoryPickerError as exc:
            code = getattr(exc, "code", None) or "bad_request"
            if code not in {"cancelled", "unavailable", "timeout"}:
                code = "bad_request"
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": code,
                        "message": exc.message or str(exc),
                    }
                },
            ) from exc

        return {"path": path}

    @app.patch(
        "/api/instances/{instance_id}/path-alias",
        dependencies=[api],
        tags=["instances"],
    )
    def path_alias_op(
        instance_id: str,
        payload: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """IMP-006：设置或清除路径别名。

        Body: ``{"alias": "my-slug"}`` 或 ``{"alias": null}`` 清除。
        """
        from local_webpage_access.path_alias import set_instance_path_alias

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)

        if "alias" not in payload:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": "缺少 alias 字段",
                    }
                },
            )

        raw_alias = payload.get("alias")
        if raw_alias is not None and not isinstance(raw_alias, str):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={
                    "error": {
                        "code": "bad_request",
                        "message": "alias 必须为字符串或 null",
                    }
                },
            )

        alias = raw_alias.strip() if isinstance(raw_alias, str) else None
        if alias == "":
            alias = None

        skip_compat = _body_bool(payload, "skipCompatCheck", False)

        result = set_instance_path_alias(
            ctx.workspace,
            ctx.config,
            ctx.registry,
            instance_id,
            alias,
            skip_compat_check=skip_compat,
        )

        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        snap = instance_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        body = result.to_dict()
        body["action"] = "path-alias"
        body["instance"] = snap.to_dict()
        return body

    @app.get(
        "/api/instances/{instance_id}/verification",
        dependencies=[api],
        tags=["instances"],
    )
    def get_verification(instance_id: str) -> dict[str, Any]:
        """CHK-252：读取实例验证探针覆盖层与有效探针列表。"""
        from local_webpage_access.models import InstanceManifest
        from local_webpage_access.verification_config import overrides_to_dict

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        manifest = InstanceManifest.load(ctx.workspace.app_manifest_path(instance_id))
        return {"instanceId": instance_id, **overrides_to_dict(manifest)}

    @app.patch(
        "/api/instances/{instance_id}/verification",
        dependencies=[api],
        tags=["instances"],
    )
    def patch_verification(
        instance_id: str,
        payload: dict[str, Any] = Body(default={}),
    ) -> dict[str, Any]:
        """CHK-252：更新 verificationOverrides（重扫/rebuild 不得覆盖）。"""
        from local_webpage_access.lifecycle import instance_lock
        from local_webpage_access.models import InstanceManifest
        from local_webpage_access.verification_config import (
            get_verification_overrides,
            overrides_to_dict,
            set_verification_overrides,
        )

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        # 严格布尔校验必须发生在读改写盘之前；错误类型不得清空覆盖项或跳过检查。
        reset_overrides = _body_bool(payload, "reset", False)
        disable_auto_probes: bool | None = None
        if "disableAutoProbes" in payload:
            disable_auto_probes = _body_bool(payload, "disableAutoProbes", False)
        raw_probes = payload.get("probes")
        if "probes" in payload:
            if raw_probes is not None and not isinstance(raw_probes, list):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail={
                        "error": {
                            "code": "bad_request",
                            "message": "probes 必须为数组",
                        }
                    },
                )
        mpath = ctx.workspace.app_manifest_path(instance_id)
        # BUG-167 纪律：manifest 读-改-写持实例锁，防止与 CLI（import/
        # probe）及状态同步并发时互相覆盖写入。
        with instance_lock(ctx.workspace, instance_id):
            manifest = InstanceManifest.load(mpath)

            if reset_overrides:
                set_verification_overrides(manifest, None)
                ctx.registry.add_event(instance_id, "probe", "管理页清除 verificationOverrides")
            else:
                overrides = get_verification_overrides(manifest)
                if disable_auto_probes is not None:
                    overrides["disableAutoProbes"] = disable_auto_probes
                if "probes" in payload:
                    overrides["probes"] = raw_probes or []
                # BUG-588：写入前做完整结构校验，失败返回 400 且不写盘
                try:
                    set_verification_overrides(manifest, overrides or None)
                except LwaError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail={
                            "error": {
                                "code": "bad_request",
                                "message": str(exc),
                            }
                        },
                    ) from exc
                ctx.registry.add_event(instance_id, "probe", "管理页更新 verificationOverrides")

            manifest.save(mpath)
        sync_status(ctx.workspace, ctx.config, ctx.registry, instance_id)
        return {
            "instanceId": instance_id,
            "action": "verification",
            **overrides_to_dict(manifest),
        }

    # ---- pending 列表（WBS-22.09）----
    @app.get("/api/pending", dependencies=[api], tags=["instances"])
    def list_pending() -> dict[str, Any]:
        ctx = _Ctx(app)
        sync_status(ctx.workspace, ctx.config, ctx.registry)
        statuses = all_statuses(ctx.workspace, ctx.config, ctx.registry)
        pending = [s.to_dict() for s in statuses if s.status == Status.PENDING.value]
        failed = [s.to_dict() for s in statuses if s.status == Status.FAILED.value]
        return {"pending": pending, "failed": failed}

    # ---- 端口池（WBS-22.10 / P07.03 实际容量与冲突原因）----
    @app.get("/api/port-pool", dependencies=[api], tags=["port-pool"])
    def get_port_pool(probe: bool = Query(False, description="探测宿主机系统端口占用")) -> dict[str, Any]:
        ctx = _Ctx(app)
        return {"portPool": _port_pool_summary(ctx, probe_host=probe)}

    # ---- 浏览量统计（IMP-024 / DEV-061）----
    @app.get("/api/pageviews", dependencies=[api], tags=["pageviews"])
    def get_pageviews() -> dict[str, Any]:
        """IMP-024：所有实例浏览量汇总。惰性摄入最新日志后返回。"""
        from local_webpage_access.pageviews import ingest_all

        ctx = _Ctx(app)
        store = _pageview_store(app)
        try:
            ingest_all(ctx.workspace, ctx.config, ctx.registry, store)
        except Exception as exc:  # noqa: BLE001 — 摄入失败不阻断，返回已聚合数据
            log.debug("浏览量摄入失败：%s", exc)
        return {"instances": store.summary()}

    @app.get(
        "/api/instances/{instance_id}/pageviews",
        dependencies=[api],
        tags=["pageviews"],
    )
    def get_instance_pageviews(
        instance_id: str, limit: int = Query(50, ge=1, le=500)
    ) -> dict[str, Any]:
        """IMP-024：单实例浏览量详情（按天分布 + 最近命中明细）。"""
        from local_webpage_access.pageviews import ingest_all

        ctx = _Ctx(app)
        _require_instance(ctx, instance_id)
        store = _pageview_store(app)
        try:
            ingest_all(ctx.workspace, ctx.config, ctx.registry, store)
        except Exception as exc:  # noqa: BLE001
            log.debug("浏览量摄入失败（%s）：%s", instance_id, exc)
        return store.detail(instance_id, limit=limit)

    # ---- 冗余实例（IMP-019 / WBS-22.13）----
    @app.get("/api/redundant", dependencies=[api], tags=["instances"])
    def list_redundant() -> dict[str, Any]:
        """IMP-019：列出冗余实例（同 zip 指纹分组中非最早者）。

        返回 ``{"instances": [...], "count": N}``，每项含
        ``id`` / ``name`` / ``sourceZipHash`` / ``createdAt`` / ``configLossReasons``，
        按 createdAt 升序。``configLossReasons`` 非空表示删除该实例会丢失独立
        配置（路径别名 / buildEnv，issue #31），默认批量删除会跳过它。
        """
        from local_webpage_access.lifecycle import list_redundant_instances

        ctx = _Ctx(app)
        redundant = list_redundant_instances(ctx.workspace, ctx.registry)
        return {
            "instances": [_camelize_keys(r) for r in redundant],
            "count": len(redundant),
        }

    @app.post("/api/redundant/remove", dependencies=[api], tags=["instances"])
    def remove_redundant_op(
        purge: bool = Query(False, description="同时删除实例磁盘数据"),
        force: bool = Query(False, description="强制移除（跳过 data/ 非空检查）"),
        allow_config_loss: bool = Query(
            False,
            alias="allowConfigLoss",
            description="允许删除携带独立配置（路径别名 / buildEnv）的冗余实例（issue #31）",
        ),
        confirm: bool = Query(
            False, description="purge/force 时必须显式传 true（对齐单实例 confirmId 门禁）"
        ),
    ) -> dict[str, Any]:
        """IMP-019：批量移除冗余实例（保留每组最早者），返回被移除的 id 列表。

        评审-组4：``purge``/``force`` 涉及删盘，与单实例 remove 的 confirmId
        契约对齐——必须显式 ``confirm=true``，否则 409。
        issue #31 护栏：携带独立配置的冗余实例默认跳过，仅在显式
        ``allowConfigLoss=true`` 时删除；响应附 ``skipped`` 明细。
        """
        from local_webpage_access.lifecycle import remove_redundant

        ctx = _Ctx(app)
        if (purge or force) and not confirm:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "error": {
                        "code": "confirmation_required",
                        "message": "批量 purge/force 删除须显式传 confirm=true",
                    }
                },
            )
        try:
            outcome = remove_redundant(
                ctx.workspace,
                ctx.config,
                ctx.registry,
                purge=purge,
                force=force,
                allow_config_loss=allow_config_loss,
            )
        except LwaError as exc:
            code = _lwa_error_code(exc)
            http_status = _ERROR_STATUS.get(code, status.HTTP_500_INTERNAL_SERVER_ERROR)
            log.info(
                "audit remove-redundant purge=%s force=%s status=%s code=%s count=0",
                str(purge).lower(),
                str(force).lower(),
                http_status,
                code,
            )
            raise
        removed = outcome["removed"]
        skipped = outcome["skipped"]
        log.info(
            "audit remove-redundant purge=%s force=%s allowConfigLoss=%s status=200 code=ok"
            " removed=%s skipped=%s",
            str(purge).lower(),
            str(force).lower(),
            str(allow_config_loss).lower(),
            len(removed),
            len(skipped),
        )
        return {
            "action": "remove-redundant",
            "removed": removed,
            "count": len(removed),
            "skipped": skipped,
        }


# ---- 辅助 -------------------------------------------------------------------


def _pageview_store(app: FastAPI) -> Any:
    """IMP-024：懒加载并复用管理页进程内的 :class:`PageviewStore` 单例。"""
    store = app.state.pageview_store
    if store is None:
        from local_webpage_access.pageviews import PageviewStore

        ws: Workspace = app.state.workspace
        # BUG-363：与 clear_instance_pageviews 共用进程级单例，避免双连接锁冲突。
        store = PageviewStore.shared_for_workspace(ws)
        app.state.pageview_store = store
    return store


def _port_pool_summary(ctx: _Ctx, *, probe_host: bool = False) -> dict[str, Any]:
    """端口池占用与容量摘要（P02/P07：账面余量与可绑定数分开呈现）。"""
    from local_webpage_access.ports import inspect_port_pool_capacity

    pool = ctx.config.portPool
    allocated = ctx.registry.allocated_ports()
    owners = {port: ctx.registry.port_owner(port) for port in allocated}
    total_in_range = max(0, pool.end - pool.start + 1)
    try:
        capacity = inspect_port_pool_capacity(
            ctx.config,
            ctx.registry,
            probe_host=probe_host,
        )
        cap_dict = capacity.to_dict()
        ledger_error = capacity.reserved_ledger_error
    except Exception as exc:  # noqa: BLE001 — 容量读取失败不伪装为空闲
        from local_webpage_access.redaction import redact_text

        ledger_message = redact_text(str(exc), str(ctx.workspace.root)) or type(exc).__name__
        cap_dict = {
            "poolStart": pool.start,
            "poolEnd": pool.end,
            "total": total_in_range,
            "registryPorts": sorted(allocated),
            "reservedPorts": [],
            "occupiedPorts": sorted(allocated),
            "bookedFree": 0,
            "systemInUse": [],
            "systemUnknown": [],
            "bindable": 0,
            "probeEnabled": False,
            "reservedLedgerError": ledger_message,
        }
        ledger_error = cap_dict["reservedLedgerError"]
    system_in_use = set(cap_dict.get("systemInUse") or [])
    # 保留账本不可读时，全部未占用候选都会记为未知；原因已由 reservedLedgerError
    # 整体说明，不再逐号展开成上千条冲突（明细仍在 occupancy.systemUnknown）。
    system_unknown = set() if ledger_error else set(cap_dict.get("systemUnknown") or [])
    # 冲突只列需要处理的系统占用/未知项；正常登记与账本保留分开在 occupancy 展示。
    conflicts: list[dict[str, Any]] = []
    for port in sorted(system_in_use | system_unknown):
        reasons: list[str] = []
        if port in system_in_use:
            reasons.append("system_in_use")
        if port in system_unknown:
            reasons.append("system_unknown")
        conflicts.append(
            {
                "port": int(port),
                "reasons": reasons,
                "instanceId": owners.get(port),
            }
        )
    return {
        "start": pool.start,
        "end": pool.end,
        "total": total_in_range,
        "allocated": len(allocated),
        "free": max(0, total_in_range - len(allocated)),
        "bookedFree": cap_dict.get("bookedFree"),
        "bindable": cap_dict.get("bindable"),
        "probeEnabled": bool(cap_dict.get("probeEnabled")),
        "registryPorts": cap_dict.get("registryPorts", []),
        "reservedPorts": cap_dict.get("reservedPorts", []),
        "occupancy": {
            "registry": cap_dict.get("registryPorts", []),
            "reserved": cap_dict.get("reservedPorts", []),
            "systemInUse": cap_dict.get("systemInUse", []),
            "systemUnknown": cap_dict.get("systemUnknown", []),
        },
        "capacity": cap_dict,
        "conflicts": conflicts,
        "reservedLedgerError": ledger_error,
        "ports": [{"port": port, "instanceId": owners.get(port)} for port in allocated],
    }


def _require_instance(ctx: _Ctx, instance_id: str) -> None:
    """校验实例存在，否则抛 404。"""
    from local_webpage_access.paths import validate_instance_id

    validate_instance_id(instance_id)
    if ctx.registry.get_instance(instance_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"error": {"code": "not_found", "message": f"实例 {instance_id} 不存在"}},
        )


def _load_manifest_dict(workspace: Workspace, instance_id: str) -> dict[str, Any] | None:
    """读取实例 ``local-web.json`` 为字典；不存在返回 ``None``。"""
    path = workspace.app_manifest_path(instance_id)
    if not path.is_file():
        return None
    try:
        from local_webpage_access.models import InstanceManifest

        manifest = InstanceManifest.load(path)
        return manifest.to_dict()
    except Exception as exc:  # noqa: BLE001 — 详情不应因 manifest 损坏而 500
        from local_webpage_access.redaction import redact_text

        log.warning(
            "读取 manifest 失败（%s）：%s",
            instance_id,
            redact_text(str(exc), str(workspace.root)),
        )
        return {"_error": redact_text(str(exc), str(workspace.root))}


def _camelize_keys(row: dict[str, Any] | None) -> dict[str, Any]:
    """把 registry 的 snake_case 行转换为 API 的 camelCase 字段。"""
    if not row:
        return {}
    return {_snake_to_camel(str(k)): v for k, v in row.items()}


def _snake_to_camel(key: str) -> str:
    head, *tail = key.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in tail)


# LwaError 子类 → 错误码（进而由 _ERROR_STATUS 映射 HTTP 状态）。
# 此前 _lwa_error_code 用类名字符串匹配（"notfound"/"validation"/"conflict"），
# 但实际子类名（ConfigError/PortError/...）都不含这些子串，导致全部落到 "internal"
# → 500（BUG-033）。改为按异常类显式映射：客户端输入/配置错误 → 4xx，
# 服务端基础设施不可用 → 503，其余服务端处理失败 → 500。新增子类时不在此表
# 即默认 "internal"，不会再静默误判。
_LWA_ERROR_CODE_BY_CLASS: dict[type[LwaError], str] = {
    # 客户端输入 / 配置 / 数据问题 → 400
    ConfigError: "bad_request",
    SchemaError: "bad_request",
    PathError: "bad_request",
    ZipImportError: "bad_request",
    RecognitionError: "bad_request",
    FolderSourceError: "bad_request",
    GitSourceError: "bad_request",
    # 服务端依赖不可用（端口池耗尽 / Docker 不可用）→ 503
    PortError: "service_unavailable",
    DockerError: "service_unavailable",
    # 服务端处理失败 → 500
    RegistryError: "internal",
    GatewayError: "internal",
    BuildError: "internal",
    LifecycleError: "internal",
    HostingError: "internal",
}


def _lwa_error_code(exc: LwaError) -> str:
    """根据异常类推断错误码（BUG-033 / IMP-035）。

    用显式类映射取代类名字符串匹配；未知子类默认 ``internal``。
    ``DataNonemptyError`` / ``code=data_nonempty`` 优先于通用 LifecycleError→internal。
    """
    if isinstance(exc, DataNonemptyError) or getattr(exc, "code", None) == "data_nonempty":
        return "data_nonempty"
    if (
        isinstance(exc, DestructiveBuildHooksError)
        or getattr(exc, "code", None) == "destructive_build_hooks"
    ):
        return "destructive_build_hooks"
    # S2-09 / BUG-751：revision 乐观锁冲突——LifecycleError/ZipImportError 等携带
    # code="revision_conflict"（与 Agent 通道同契约），优先于按类映射（否则会被
    # LifecycleError→internal / ZipImportError→bad_request 吞掉）
    if getattr(exc, "code", None) == "revision_conflict":
        return "revision_conflict"
    if getattr(exc, "code", None) == "state_conflict":
        return "state_conflict"
    raw_code = getattr(exc, "code", None)
    if isinstance(raw_code, str) and raw_code:
        lowered = raw_code.lower()
        if lowered in {
            "visibility_confirmation_required",
            "source_change_confirm",
            "continue_public_confirm",
            "ref_change_requires_allow",
            "review_required",
            "public_binding_missing",
            "visibility_blocked",
            "visibility_conflict",
            "public_forbidden",
            "old_workspace",
            "missing_confirmation",
            "stale_preview",
            "confirmation_required",
            "operation_in_progress",
            "reservation_in_use",
            "port_conflict",
            "visibility_policy_error",
        }:
            return raw_code
    for cls, code in _LWA_ERROR_CODE_BY_CLASS.items():
        if isinstance(exc, cls):
            return code
    return "internal"


def _app_version() -> str:
    """遗留辅助：返回当前展示版本（新代码路径用 create_app 闭包固定值）。"""
    from local_webpage_access.version_info import display_version

    return display_version()


class _suppress_close:
    """suppress close errors during shutdown."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return True


def _mount_static(app: FastAPI) -> None:
    """挂载管理页静态资源（WBS-22.02）。

    静态目录位于包内 ``manager_static/``。若不存在则注册一个占位首页，
    指引用户调用 CLI（前端在 WBS-23 完善）。
    """
    static_dir = Path(__file__).parent / MANAGER_STATIC_DIR
    if static_dir.is_dir() and (static_dir / "index.html").is_file():
        app.mount("/", StaticFiles(directory=str(static_dir), html=True), name="static")
        return

    @app.get("/", include_in_schema=False)
    def index_placeholder() -> HTMLResponse:
        return HTMLResponse(_PLACEHOLDER_HTML)

    @app.get("/{full_path:path}", include_in_schema=False)
    def catch_all(full_path: str) -> HTMLResponse:
        # 前端为单页应用时由 / 处理；未部署前端时回退占位页
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404)
        return HTMLResponse(_PLACEHOLDER_HTML)


_PLACEHOLDER_HTML = (
    "<!doctype html><html lang='zh'><head><meta charset='utf-8'>"
    "<title>Local Webpage Access</title></head>"
    "<body style='font-family:system-ui;padding:2rem;line-height:1.6'>"
    "<h1>Local Webpage Access Manager</h1>"
    "<p>管理页前端尚未部署（WBS-23）。API 已就绪，可用 <code>lwa manager on</code> "
    "查看 token 并访问 <code>/api/stats</code>、<code>/api/instances</code> 等接口。</p>"
    "</body></html>"
)


# ---- 运行入口（WBS-22.13）---------------------------------------------------


def run_manager(
    workspace: Workspace,
    config: Config,
    *,
    host: str | None = None,
    port: int | None = None,
) -> None:
    """``lwa manager start``：打开 registry、确保 token、启动 uvicorn（阻塞）。

    返回前关闭 registry。Ctrl+C 由 uvicorn 处理后正常退出。

    HTTPS 首版交付（W05）：``gatewayTls=internal`` 时绑定强制回环——
    LAN 经 Caddy ``https://<ip>:<managerTlsPort>`` 反代访问，manager 明文
    面不再暴露 LAN（D5：明文只存在于回环）。显式 ``--host`` 覆盖以调试
    为目的放行：仅打 WARNING 提示且**不**收敛绑定（明文面将直接暴露，
    token 可被在径嗅探），生产不要使用。
    """
    import uvicorn

    from local_webpage_access.config import tls_enabled
    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        resolve_manager_bind,
        uses_visibility_model,
    )

    # W09-B16：启动守卫必须先于新旧模型判断执行，旧配置的 recovery_required
    # 工作区同样不得绕过。
    assert_workspace_startable(workspace, config)
    if uses_visibility_model(config):
        bind_host = resolve_manager_bind(config, host=host, explicit_host=host is not None)
    else:
        bind_host = host or config.managerHost
        if tls_enabled(config) and not _is_loopback_host(bind_host):
            forced = "127.0.0.1"
            if host is not None:
                log.warning(
                    "HTTPS 模式下 manager 显式绑定 %s（--host 调试用途）——"
                    "明文管理面将直接暴露，token 可被在径嗅探；生产请移除 --host",
                    bind_host,
                )
            else:
                log.info(
                    "gatewayTls=internal：manager 绑定收敛为回环 %s（LAN 经"
                    " https://<LAN-IP>:%d/ 反代访问）",
                    forced,
                    config.managerTlsPort,
                )
                bind_host = forced
    bind_port = port if port is not None else config.managerPort

    reg = Registry(workspace.db_path)
    reg.open()
    try:
        if uses_visibility_model(config):
            from local_webpage_access.visibility_service import verify_workspace_host
            from local_webpage_access.visibility_runtime import migration_start_allowed

            host_check = verify_workspace_host(
                reg,
                workspace=workspace,
                config=config,
                _migration_child_lock_bypass=migration_start_allowed(workspace),
            )
            if host_check.get("restored"):
                log.warning(
                    "工作区主机身份变化：管理页启动前已暂停公网入口 %d 个（路由撤回=%s）",
                    len(host_check.get("suspended") or []),
                    host_check.get("routesWithdrawn"),
                )
        token = ensure_token(workspace)
        from local_webpage_access.security import assert_no_critical, validate_manager_binding

        assert_no_critical(
            validate_manager_binding(bind_host, has_token=bool(token), port=bind_port)
        )
        # BUG-118：禁止把完整 token 写入可被他人读取的日志文件；CLI 仍会向终端打印。
        log.info("管理页已就绪（API token 仅通过 CLI 输出，不写入日志）")
        app = create_app(workspace, config, reg, token=token)
        config_obj = uvicorn.Config(
            app,
            host=bind_host,
            port=bind_port,
            log_level="info",
            access_log=False,
        )
        server = uvicorn.Server(config_obj)
        server.run()
    finally:
        reg.close()


__all__ = [
    "TOKEN_FILENAME",
    "TOKEN_ROTATE_HOURS_DEFAULT",
    "MANAGER_STATIC_DIR",
    "token_path",
    "ensure_token",
    "rotate_token",
    "read_token",
    "read_agent_token",
    "ensure_agent_token",
    "agent_token_path",
    "read_token_for_root",
    "read_token_metadata",
    "should_rotate_token",
    "maybe_rotate_token",
    "create_app",
    "run_manager",
    "require_token",
    "_is_localhost_client",
]
