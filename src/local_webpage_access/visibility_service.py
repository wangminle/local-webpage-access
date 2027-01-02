"""可见范围变更服务：预览、确认、应用、撤回与恢复（WBS W02）。

本模块把 W01 的纯策略/存储与网关副作用分开：

* 预览只读 registry 与配置，计算增删入口、影响对象、当前修订与确认摘要；
* 应用在锁外/短事务内复核预览摘要、实例身份、源身份、接入方式/协议/地址族/
  地址/端口/策略版本和当前修订，再调用网关适配器，成功核实后才提交策略修订；
* 网关调用前后不持有长 SQLite 写事务；锁顺序约定为
  主机保留账本锁 → 配置锁 → 网关变更锁 → 短 DB 事务（W02.06）；
* 撤回优先：旧公开端口/别名在切换或删除前写入保留记录，跨重启与实例删除保留。
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import json
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    PublicGrant,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityNotFoundError,
    VisibilityPolicyError,
    digest_payload,
    forbidden_port_reason,
    parse_instance_visibility,
    validate_listen_target,
    visibility_authorization_digest,
    visibility_authorization_snapshot,
)
from local_webpage_access.visibility_store import (
    ACTIVE_STATES,
    begin_private_retraction,
    begin_public_retraction,
    bind_workspace_host,
    create_operation,
    current_host_identity,
    ensure_instance_identity,
    get_instance_state,
    get_operation,
    get_workspace_host_identity,
    list_grants,
    mark_public_retracted,
    mark_workspace_model_ready,
    reserve_public_retraction,
    reserve_resource,
    reserved_ports,
    restore_private_grants,
    set_instance_policy,
    update_operation,
)

log = get_logger("visibility_service")

_UNCONFIRMED_BINDING = object()


class VisibilityServiceCode:
    STALE_PREVIEW = "stale_preview"
    MISSING_CONFIRMATION = "missing_confirmation"
    CONFIRMATION_REQUIRED = "confirmation_required"
    SOURCE_CHANGE_CONFIRM = "visibility_source_change_requires_confirm"
    CONTINUE_PUBLIC_CONFIRM = "visibility_continue_public_requires_confirm"
    REVIEW_REQUIRED = "review_required"


def _error(message: str, *, code: str) -> VisibilityBlockedError:
    exc = VisibilityBlockedError(message)
    exc.code = code  # type: ignore[attr-defined]
    return exc


# ---- workspace / host identity ----------------------------------------------



_operation_thread_locks: dict[str, threading.RLock] = {}
_operation_lock_guard = threading.Lock()
_operation_lock_local = threading.local()


def _workspace_from_context(gateway: Any = None, workspace: Any = None, registry: Any = None) -> Any:
    ws = workspace or getattr(gateway, "ws", None) or getattr(gateway, "workspace", None)
    if ws is not None:
        return ws
    if registry is not None:
        db_path = getattr(registry, "db_path", None)
        if db_path is not None:
            from local_webpage_access.paths import Workspace

            return Workspace(Path(db_path).parent.parent)
    return None


def _disk_visibility_authorization_snapshot(workspace: Any) -> Any:
    """读取磁盘配置的授权快照（文件不存在/不可读时返回确定性占位）。"""
    if workspace is None:
        return None
    cfg_path = getattr(workspace, "config_path", None)
    if cfg_path is None or not Path(cfg_path).is_file():
        return None
    try:
        from local_webpage_access.config_edit import load_visibility_config_snapshot

        disk_config, _raw_digest = load_visibility_config_snapshot(workspace)
        return visibility_authorization_snapshot(disk_config)
    except Exception as exc:  # noqa: BLE001 — 由调用方现有的配置加载路径决定错误口径
        return {"unreadable": True, "error": type(exc).__name__}


def operation_locked(fn: Any) -> Any:
    """可见范围写操作统一入口：按工作区串行化（经网关/配置锁之前获取）。"""

    sig = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            bound = sig.bind_partial(*args, **kwargs)
            values = bound.arguments
        except TypeError:
            values = kwargs
        ws = _workspace_from_context(
            gateway=values.get("gateway"),
            workspace=values.get("workspace"),
            registry=values.get("registry"),
        )
        if ws is None:
            return fn(*args, **kwargs)
        if values.get("_migration_child_lock_bypass"):
            # W09：迁移父进程已持有工作区操作锁并在等待子进程就绪；子进程
            # 启动期的 verify_workspace_host 若再次取同一 flock 会形成死锁。
            # 仅迁移受控窗口内、且调用方显式标注子进程启动路径时放行。
            try:
                from local_webpage_access.visibility_runtime import migration_start_allowed

                allowed = migration_start_allowed(ws)
            except Exception:  # noqa: BLE001
                allowed = False
            if allowed:
                return fn(*args, **kwargs)
        with visibility_operation_lock(ws):
            return fn(*args, **kwargs)

    return wrapper
_OPERATION_LOCK_TIMEOUT = 30.0


@contextlib.contextmanager
def visibility_operation_lock(
    workspace: Any, *, timeout: float = _OPERATION_LOCK_TIMEOUT
) -> Iterator[None]:
    """工作区级可见范围操作锁；约定位于网关变更锁之前、DB 事务之外。"""
    lock_path = Path(workspace.run) / "visibility-operation.lock"
    key = str(lock_path.resolve())
    active = getattr(_operation_lock_local, "active", None)
    if active is None:
        active = set()
        _operation_lock_local.active = active
    active_identities = getattr(_operation_lock_local, "active_identities", None)
    if active_identities is None:
        active_identities = set()
        _operation_lock_local.active_identities = active_identities
    if key in active:
        # 同线程嵌套（publish -> apply_policy_change、管理应用回滚等）直接进入，
        # 避免同一进程再次 flock 自己造成死锁。
        yield
        return
    with _operation_lock_guard:
        tlock = _operation_thread_locks.get(key)
        if tlock is None:
            tlock = threading.RLock()
            _operation_thread_locks[key] = tlock
    if not tlock.acquire(timeout=timeout):
        raise _error("等待可见范围操作锁超时", code="visibility_lock_busy")
    fd: int | None = None
    acquired = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os_open_lock(lock_path)
        stat = __import__("os").fstat(fd)
        identity = (stat.st_dev, stat.st_ino)
        if identity in active_identities:
            # 工作区改名后新旧路径指向同一锁文件；按 inode 识别同线程重入。
            yield
            return
        deadline = time.monotonic() + timeout
        while True:
            try:
                ensure_lockable(fd)
                try_acquire_exclusive(fd)
                write_lock_payload(fd, f"{__import__('os').getpid()}\n{time.time():.3f}\n".encode())
                acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise _error("等待可见范围操作锁超时", code="visibility_lock_busy")
                time.sleep(0.05)
        active.add(key)
        active_identities.add(identity)
        try:
            yield
        finally:
            active.discard(key)
            active_identities.discard(identity)
    finally:
        if acquired and fd is not None:
            release_exclusive(fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                __import__("os").close(fd)
        tlock.release()


def _withdraw_public_routes(
    registry: Any,
    *,
    workspace: Any = None,
    config: Any = None,
    gateway: Any = None,
) -> dict[str, Any]:
    """暂停公网后重新编译并下发路由，实际解除旧监听（不只是改数据库状态）。"""
    ws = _workspace_from_context(gateway=gateway, workspace=workspace, registry=registry)
    if ws is None:
        return {"withdrawn": False, "reason": "workspace_unavailable"}
    try:
        if config is None:
            from local_webpage_access.config import load_config
            from local_webpage_access.paths import Workspace

            config = load_config(ws if not isinstance(ws, Path) else Workspace(ws))
        from pathlib import Path as _Path
        from local_webpage_access.paths import Workspace

        ws_obj = ws if not isinstance(ws, _Path) else Workspace(ws)
        if getattr(config, "visibility", None) is None:
            return {"withdrawn": False, "reason": "legacy_workspace"}
        if gateway is None:
            from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

            gateway = StaticVisibilityGateway(ws_obj, config)
        from local_webpage_access.visibility_apply import read_apply_state, _write_state

        pending_state = read_apply_state(ws_obj) or {}
        if pending_state.get("stage") in {"withdraw_failed", "withdraw_retry"}:
            pending_state.update(
                {
                    "status": "retrying",
                    "stage": "withdraw_retry",
                    "block_reuse": False,
                    "updated_at": now_iso(),
                }
            )
            _write_state(ws_obj, pending_state)
        sync = getattr(gateway, "sync_workspace_routes", None)
        if callable(sync):
            result = sync()
            return {"withdrawn": True, "result": result}
        target = getattr(gateway, "static", gateway)
        if not hasattr(target, "ws"):
            return {"withdrawn": False, "reason": "gateway_not_supported"}
        from local_webpage_access.visibility_apply import apply_route_plan
        from local_webpage_access.visibility_routes import compile_workspace_routes_from_state

        plan = compile_workspace_routes_from_state(ws_obj, config, registry)
        result = apply_route_plan(target, plan)
        return {"withdrawn": True, "result": result}
    except Exception as exc:  # noqa: BLE001 — 保持已保存的暂停状态并报告撤回失败
        try:
            from local_webpage_access.visibility_apply import _write_state, read_apply_state

            state = read_apply_state(ws) or {}
            state.update(
                {
                    "status": "unknown",
                    "stage": "withdraw_failed",
                    "error": str(exc),
                    "block_reuse": True,
                    "updated_at": now_iso(),
                }
            )
            _write_state(ws, state)
        except Exception:  # noqa: BLE001
            log.exception("记录公网撤回失败状态时发生异常")
        return {"withdrawn": False, "error": str(exc)}


def _route_withdraw_pending(
    registry: Any, *, workspace: Any = None, gateway: Any = None
) -> bool:
    ws = _workspace_from_context(gateway=gateway, workspace=workspace, registry=registry)
    if ws is None:
        return False
    try:
        from local_webpage_access.visibility_apply import read_apply_state

        state = read_apply_state(ws) or {}
    except Exception:  # noqa: BLE001
        return True
    return state.get("stage") in {"withdraw_failed", "withdraw_retry"}


@operation_locked
def verify_workspace_host(
    registry: Any,
    *,
    host_identity: str | None = None,
    workspace: Any = None,
    config: Any = None,
    gateway: Any = None,
    withdraw_routes: bool | None = None,
    _migration_child_lock_bypass: bool = False,
) -> dict[str, Any]:
    """核对工作区所属主机；身份变化时暂停全部公网入口并实际撤下网关路由。"""
    stored = get_workspace_host_identity(registry)
    current = host_identity or current_host_identity()
    if stored is None:
        bind_workspace_host(registry, current)
        return {"bound": True, "restored": False, "suspended": []}
    if stored == current:
        route_result = None
        if _route_withdraw_pending(registry, workspace=workspace, gateway=gateway):
            route_result = _withdraw_public_routes(
                registry, workspace=workspace, config=config, gateway=gateway
            )
        return {
            "bound": True,
            "restored": False,
            "suspended": [],
            "routesWithdrawn": bool(route_result and route_result.get("withdrawn")),
            "routeWithdrawResult": route_result,
            "withdrawRetried": route_result is not None,
        }
    suspended: list[dict[str, Any]] = []
    rows = registry._fetchall(
        "SELECT instance_id FROM visibility_identities WHERE state = 'active' "
        "AND (public_mode IS NOT NULL OR instance_id IN ("
        "SELECT instance_id FROM visibility_grants WHERE scope = 'public' "
        "AND status IN ('pending','active','revoking')))"
    )
    for row in rows:
        suspended.append(
            suspend_public_for_review(
                registry,
                str(row["instance_id"]),
                reason="workspace_host_identity_changed",
            )
        )
    route_result: dict[str, Any] | None = None
    pending_withdrawal = _route_withdraw_pending(
        registry, workspace=workspace, gateway=gateway
    )
    should_withdraw = withdraw_routes if withdraw_routes is not None else bool(
        (suspended or pending_withdrawal) and (workspace is not None or gateway is not None)
    )
    if (suspended or pending_withdrawal) and should_withdraw:
        route_result = _withdraw_public_routes(
            registry, workspace=workspace, config=config, gateway=gateway
        )
    return {
        "bound": False,
        "restored": True,
        "suspended": suspended,
        "routesWithdrawn": bool(route_result and route_result.get("withdrawn")),
        "routeWithdrawResult": route_result,
        "withdrawRetried": pending_withdrawal,
    }


@operation_locked
def suspend_public_for_review(
    registry: Any,
    instance_id: str,
    *,
    reason: str,
    workspace: Any = None,
    config: Any = None,
    gateway: Any = None,
) -> dict[str, Any]:
    """暂停实例公网入口（撤销公开授权、保留旧端口、记录待复核操作）。"""
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return {"instance_id": instance_id, "suspended": False, "reason": "no_active_identity"}
    identity = state["identity"]
    public_grants = [
        g
        for g in list_grants(registry, instance_id=instance_id)
        if g["instance_identity"] == identity and g["scope"] == "public"
    ]
    op_id = f"review-{instance_id}-{identity[:8]}-{uuid.uuid4().hex[:6]}"
    reservations = []
    for grant in public_grants:
        port = grant.get("listen_port")
        if isinstance(port, int) and port > 0:
            reservations.append(
                reserve_resource(
                    registry,
                    port=port,
                    address_family=grant.get("address_family") or "ipv4",
                    listen_host=grant.get("listen_host") or "",
                    instance_id=instance_id,
                    instance_identity=identity,
                    purpose="public",
                    reason=f"{reason} ({op_id})",
                    workspace_id=state["workspace_id"],
                )
            )
    now = now_iso()
    with registry.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
            "WHERE instance_identity = ? AND scope = 'public' "
            "AND status IN ('pending','active','revoking')",
            (now, identity),
        )
        tx.execute(
            "UPDATE visibility_identities SET public_mode = NULL, policy_revision = policy_revision + 1, "
            "operation_stage = 'review_required', updated_at = ? WHERE instance_id = ?",
            (now, instance_id),
        )
    create_operation(
        registry,
        operation_id=op_id,
        kind="visibility.review",
        payload={
            "event": "suspend_public",
            "instance_id": instance_id,
            "instance_identity": identity,
            "reason": reason,
        },
        workspace_id=state["workspace_id"],
        instance_id=instance_id,
        instance_identity=identity,
        stage="awaiting_review",
        status="pending",
    )
    withdraw = None
    if public_grants and (workspace is not None or gateway is not None):
        withdraw = _withdraw_public_routes(
            registry, workspace=workspace, config=config, gateway=gateway
        )
    return {
        "instance_id": instance_id,
        "suspended": bool(public_grants),
        "operation_id": op_id,
        "reservations": reservations,
        "reason": reason,
        "routesWithdrawn": bool(withdraw and withdraw.get("withdrawn")),
        "routeWithdrawResult": withdraw,
    }


# ---- import initial visibility ----------------------------------------------


def resolve_initial_visibility(config: Any, *, explicit: Any = None) -> InstanceVisibilityPolicy:
    """导入/投递初始策略：仅显式私有选择或工作区私有默认；拒绝公网。"""
    from local_webpage_access.visibility_runtime import uses_visibility_model

    workspace_policy = getattr(config, "visibility", None)
    if explicit is not None:
        if workspace_policy is None or not uses_visibility_model(config):
            exc = VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型，拒绝 --visibility/显式可见范围导入；"
                "请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换后再导入"
            )
            exc.code = "old_workspace"  # type: ignore[attr-defined]
            raise exc
        policy = parse_instance_visibility(explicit)
        if policy.public is not None:
            raise VisibilityPolicyError(
                "导入时只接受私有可见范围或工作区默认；公网授权须导入后单独发布"
            )
        return policy
    if workspace_policy is not None and uses_visibility_model(config):
        return InstanceVisibilityPolicy(private=list(workspace_policy.applicationDefault.private))
    return InstanceVisibilityPolicy()


def _claim_paths(data: Any, prefix: str = "") -> list[str]:
    found: list[str] = []
    if not isinstance(data, dict):
        return found
    for key, value in data.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        lowered = str(key).lower()
        if lowered in {
            "visibility",
            "public",
            "publish",
            "publishmode",
            "visibilitymode",
            "visibilitypreset",
            "outlet",
        }:
            found.append(path)
        if lowered in {"lwa", "lwavisibility", "localweb"} and isinstance(value, dict):
            found.extend(_claim_paths(value, path))
        elif lowered == "lwa" and value is not None:
            found.append(path)
    return found


def detect_package_visibility_claims(root: Path) -> list[str]:
    """只读检查包内常见声明文件中的可见范围/发布声明，返回忽略提示。"""
    claims: list[str] = []
    candidates = (
        "local-web.json",
        "lwa.json",
        "lwa-visibility.json",
        "lwa.visibility.json",
        "package.json",
        "local-web.yml",
        "lwa.yml",
    )
    for name in candidates:
        path = root / name
        if not path.is_file():
            continue
        try:
            if path.stat().st_size > 256 * 1024:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if name.endswith((".yml", ".yaml")):
                import yaml

                data = yaml.safe_load(text)
            else:
                data = json.loads(text)
        except Exception:  # noqa: BLE001 — 包声明损坏只忽略，不影响导入
            continue
        for claim in _claim_paths(data):
            claims.append(f"忽略包内声明的可见范围（{name}: {claim}）")
    return claims


@operation_locked
def initialize_import_visibility(
    workspace: Any,
    config: Any,
    registry: Any,
    instance_id: str,
    *,
    explicit: Any = None,
    source_identity: str | None = None,
    package_root: Path | None = None,
) -> tuple[dict[str, Any] | None, list[str]]:
    """在实例首次启动前写入初始私有策略与来源身份；不追溯已有实例。"""
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if getattr(config, "visibility", None) is None or not uses_visibility_model(config):
        if explicit is not None:
            exc = VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型，拒绝显式可见范围导入；"
                "请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
            exc.code = "old_workspace"  # type: ignore[attr-defined]
            raise exc
        return None, []
    policy = resolve_initial_visibility(config, explicit=explicit)
    warnings: list[str] = []
    if package_root is not None:
        warnings.extend(detect_package_visibility_claims(package_root))
    host_check = verify_workspace_host(registry, workspace=workspace, config=config)
    if host_check.get("restored"):
        warnings.append("工作区主机身份与记录不一致：已暂停公网入口并要求复核")
    workspace_id = None
    if workspace is not None:
        try:
            workspace_id = registry.get_or_create_workspace_id()
        except Exception:  # noqa: BLE001
            workspace_id = None
    state = ensure_instance_identity(
        registry,
        instance_id,
        workspace_id=workspace_id,
        source_identity=source_identity,
        default_private=list(policy.private),
        private_source="import" if explicit is not None else "default",
    )
    mark_workspace_model_ready(registry)
    with contextlib.suppress(Exception):
        registry.add_event(
            instance_id,
            "visibility",
            f"初始私有可见范围：{policy.preset}（来源身份 {str(source_identity or '未知')[:12]}）",
        )
        for warning in warnings:
            registry.add_event(instance_id, "visibility", warning)
    return state, warnings


# ---- preview / apply --------------------------------------------------------


def _current_public_binding(
    registry: Any, instance_id: str, identity: str
) -> dict[str, Any] | None:
    grants = [
        g
        for g in list_grants(registry, instance_id=instance_id)
        if g["instance_identity"] == identity and g["scope"] == "public"
    ]
    if not grants:
        return None
    # active 优先；撤旧失败后仅剩 revoking 记录也必须可见，以便重试撤回/停用出口。
    grants.sort(key=lambda g: (0 if g.get("status") == "active" else 1, g.get("grant_id") or ""))
    grant = grants[0]
    if not grant.get("listen_host") or not grant.get("listen_port"):
        return None
    return {
        "mode": grant.get("public_mode"),
        "protocol": grant.get("protocol") or "http",
        "address_family": grant.get("address_family"),
        "listen_host": grant.get("listen_host"),
        "listen_port": int(grant["listen_port"]),
    }


def _public_grant_lifecycle(
    registry: Any, instance_id: str, identity: str
) -> list[dict[str, Any]]:
    """返回当前实例公网授权的生命周期快照，纳入确认摘要防止旧预览复活撤回中授权。"""
    grants = [
        g
        for g in list_grants(registry, instance_id=instance_id, include_revoked=False)
        if g.get("instance_identity") == identity and g.get("scope") == "public"
    ]
    grants.sort(key=lambda g: str(g.get("grant_id") or ""))
    return [
        {
            "status": g.get("status"),
            "mode": g.get("public_mode"),
            "protocol": g.get("protocol") or "http",
            "addressFamily": g.get("address_family"),
            "listenHost": g.get("listen_host"),
            "listenPort": g.get("listen_port"),
        }
        for g in grants
    ]


def _normalize_requested_binding(
    policy: InstanceVisibilityPolicy,
    public_binding: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, list[str]]:
    if policy.public is None:
        return None, []
    grant = policy.public
    raw = dict(public_binding or {})
    mode = raw.get("mode") or grant.mode
    if mode != grant.mode:
        return None, [f"监听绑定方式 {mode!r} 与策略声明 {grant.mode!r} 不一致"]
    protocol = raw.get("protocol", grant.protocol)
    if protocol != "http":
        return None, ["专用公网入口仅支持 http"]
    family = raw.get("address_family", raw.get("addressFamily", grant.addressFamily))
    host = raw.get("listen_host", raw.get("listenHost", grant.listenHost))
    port = raw.get("listen_port", raw.get("listenPort", grant.listenPort))
    if host is None or port is None:
        return None, ["公网授权缺少专用监听地址/端口（listenHost/listenPort）"]
    try:
        family, host, port = validate_listen_target(mode, str(host), port, family)
    except (TypeError, ValueError) as exc:
        return None, [str(exc)]
    return {
        "mode": mode,
        "protocol": "http",
        "address_family": family,
        "listen_host": host,
        "listen_port": int(port),
    }, []


def _same_binding(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None:
        return a is b
    return (
        a.get("mode") == b.get("mode")
        and a.get("protocol", "http") == b.get("protocol", "http")
        and a.get("address_family") == b.get("address_family")
        and a.get("listen_host") == b.get("listen_host")
        and int(a.get("listen_port", 0)) == int(b.get("listen_port", 0))
    )


def _gateway_port_conflict(
    gateway: Any, binding: dict[str, Any], *, instance_id: str
) -> str | None:
    if gateway is None:
        return None
    checker = getattr(gateway, "port_conflict", None)
    if not callable(checker):
        return None
    try:
        reason = checker(
            instance_id=instance_id,
            address_family=binding["address_family"],
            listen_host=binding["listen_host"],
            listen_port=binding["listen_port"],
        )
    except TypeError:
        reason = checker(binding)
    return str(reason) if reason else None


def _effective_admin_port(
    config: Any,
    gateway: Any = None,
    workspace: Any = None,
) -> int | None:
    """解析本工作区实际 Caddy admin 端口（run/admin-port），缺失回退 2019。"""
    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    candidates = [
        workspace,
        getattr(gateway, "ws", None),
        getattr(gateway, "workspace", None),
    ]
    for ws in candidates:
        if ws is None:
            continue
        try:
            port = read_admin_port(ws)
        except Exception:  # noqa: BLE001 — 读取失败不阻断，仍受默认端口保护
            port = None
        if isinstance(port, int) and not isinstance(port, bool):
            return port
    return LEGACY_ADMIN_PORT


def _merged_instance_ports(registry: Any, provided: Any = ()) -> set[int]:
    """合并调用方传入与 registry 登记的所有实例端口（防止公网入口撞后端端口）。"""
    import sqlite3

    ports: set[int] = set()
    for item in provided or ():
        try:
            value = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= value <= 65535:
            ports.add(value)
    queries = (
        "SELECT port AS p FROM ports",
        "SELECT host_port AS p FROM containers WHERE host_port IS NOT NULL",
        "SELECT host_port AS p FROM static_sites WHERE host_port IS NOT NULL",
    )
    for sql in queries:
        try:
            rows = registry._fetchall(sql)
        except (sqlite3.Error, AttributeError):
            continue
        for row in rows:
            try:
                value = int(row["p"])
            except (TypeError, ValueError, KeyError):
                continue
            if 1 <= value <= 65535:
                ports.add(value)
    return ports


def _instance_revision(registry: Any, instance_id: str) -> int | None:
    try:
        fn = getattr(registry, "get_revision", None)
        if callable(fn):
            value = fn(instance_id)
            if value is not None:
                return int(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        row = registry._fetchone(
            "SELECT revision FROM instances WHERE id = ?", (instance_id,)
        )
        if row is not None and row["revision"] is not None:
            return int(row["revision"])
    except Exception:  # noqa: BLE001
        pass
    return None


def _workspace_has_any_manifest(workspace: Any) -> bool:
    apps_dir = getattr(workspace, "apps", None)
    if apps_dir is None:
        return False
    try:
        return any(Path(apps_dir).glob("*/local-web.json"))
    except Exception:  # noqa: BLE001
        return False


def _target_precheck_applicable(gateway: Any, workspace: Any) -> bool:
    if gateway is not None and (
        getattr(gateway, "requires_caddy_binary", False)
        or getattr(gateway, "supports_visibility_gateway", False)
        or isinstance(gateway, type)
    ):
        return True
    return _workspace_has_any_manifest(workspace)


def _route_target_block_reason(
    registry: Any, gateway: Any, workspace: Any, instance_id: str
) -> str | None:
    if workspace is None or not hasattr(workspace, "app_manifest_path"):
        return None
    if not _target_precheck_applicable(gateway, workspace):
        return None
    from local_webpage_access.visibility_routes import instance_route_target_issue

    issue, _target = instance_route_target_issue(workspace, instance_id)
    return issue


def _is_real_visibility_gateway(gateway: Any) -> bool:
    return (
        gateway is not None
        and bool(getattr(gateway, "requires_caddy_binary", False))
        and getattr(gateway, "is_test_double", False) is not True
    )


def _private_scope_precheck_reasons(
    gateway: Any,
    config: Any | None,
    *,
    target_private: list[str],
    current_private: list[str],
    target_lan_networks: list[str],
    lan_networks_changed: bool,
    explicit_lan_networks: bool,
) -> list[str]:
    """真实网关路径的私网前置核查：在 preview 阶段给出明确阻断原因，
    避免等到 apply 阶段才以通用「网关应用后核实失败，已回退路由」报错。

    仅在新增私网范围或变更 LAN 网段时触发；绝不阻断公网撤回或缩减私网范围。
    """
    if not _is_real_visibility_gateway(gateway):
        return []
    reasons: list[str] = []
    check_lan = "lan" in target_private and (
        "lan" not in current_private or lan_networks_changed
    )
    check_tailscale = "tailscale" in target_private and "tailscale" not in current_private
    if not check_lan and not check_tailscale:
        return reasons

    from local_webpage_access import visibility_sources
    from local_webpage_access.visibility_routes import (
        RouteConflictError,
        _lan_route_addresses,
        _tailscale_route_state,
    )

    if check_lan:
        try:
            from local_webpage_access.lan_network import lan_candidates

            candidate_list = list(lan_candidates() or [])
        except Exception:  # noqa: BLE001
            candidate_list = []
        effective_networks = list(target_lan_networks)
        if not effective_networks:
            try:
                effective_networks = visibility_sources.trusted_lan_networks(candidate_list)
            except Exception:  # noqa: BLE001
                effective_networks = []
        if not effective_networks:
            reasons.append(
                "LAN 私有入口缺少可信本机接口证据：未配置有效 LAN 网段且未发现可用物理 LAN 网卡（保持本机回环）"
            )
        else:
            info = visibility_sources.source_interfaces_for_networks(
                effective_networks, candidate_list
            )
            if info.get("availability") == "partial":
                uncovered = info.get("uncoveredAuthorizedNetworks") or []
                reasons.append(
                    "LAN 私有入口仅部分授权网段取得本机接口证据，未覆盖网段："
                    f"{', '.join(uncovered)}；请补充对应本机接口/网段证据后重试"
                )
            elif not info["hasTrustedPath"]:
                trusted = info.get("trustedNetworks") or []
                if trusted:
                    reasons.append(
                        "LAN 私有入口缺少匹配的本机物理网卡：授权网段 "
                        f"{', '.join(effective_networks)} 与本机可信物理网卡网段 "
                        f"{', '.join(trusted)} 无重叠（跨子网访问需同时包含本机接口地址如 <本机IP>/32 或对应网段，以便确定绑定网卡）"
                    )
                else:
                    reasons.append(
                        "LAN 私有入口缺少可信本机接口证据：未发现可用物理 LAN 网卡（保持本机回环）"
                    )
            else:
                try:
                    addresses = _lan_route_addresses(
                        effective_networks,
                        candidate_list,
                        selected_address=(
                            str(getattr(config, "manualLanIp", "") or "")
                            if getattr(config, "lanIpStrategy", "auto") == "manual"
                            else None
                        ),
                    )
                    if not addresses:
                        reasons.append(
                            "LAN 私有入口缺少可信本机接口证据：无法为授权网段确定绑定地址（保持本机回环）"
                        )
                except RouteConflictError as exc:
                    reasons.append(str(exc))

    if check_tailscale:
        ok, addresses, tailscale_reason = _tailscale_route_state(None)
        if not ok or not addresses:
            reasons.append(
                f"Tailscale 私有入口路径未核实：{tailscale_reason or '无可用地址'}"
            )
    return reasons


def _force_update_operation(
    registry: Any,
    operation_id: str,
    *,
    stage: str,
    status: str,
    error: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
) -> bool:
    """尽力把操作日志落为终态；update_operation 注入失败时直接写 SQL 兜底。"""
    try:
        update_operation(
            registry,
            operation_id,
            stage=stage,
            status=status,
            error=error,
            result=result,
        )
        return True
    except Exception:  # noqa: BLE001
        pass
    try:
        now = now_iso()
        with registry.txn() as tx:
            cur = tx.execute(
                "UPDATE visibility_operations SET stage = ?, status = ?, error_json = ?, "
                "result_json = COALESCE(?, result_json), updated_at = ? WHERE operation_id = ?",
                (
                    stage,
                    status,
                    json.dumps(error, ensure_ascii=False, sort_keys=True) if error is not None else None,
                    json.dumps(result, ensure_ascii=False, sort_keys=True) if result is not None else None,
                    now,
                    operation_id,
                ),
            )
            return cur.rowcount > 0
    except Exception:  # noqa: BLE001
        return False


def _mark_apply_unknown(workspace: Any, detail: str) -> None:
    if workspace is None:
        return
    try:
        from local_webpage_access.visibility_apply import _write_state, read_apply_state

        state = read_apply_state(workspace) or {}
        state.update(
            {
                "status": "unknown",
                "stage": "persist_rollback_unknown",
                "error": detail,
                "block_reuse": True,
                "updated_at": now_iso(),
            }
        )
        _write_state(workspace, state)
    except Exception:  # noqa: BLE001
        log.exception("记录持久化失败后的未知状态异常")


def _validate_expected_revision(expected_revision: Any) -> int | None:
    if expected_revision is None:
        return None
    if isinstance(expected_revision, bool) or not isinstance(expected_revision, int):
        raise VisibilityPolicyError("expectedRevision 必须是整数")
    if expected_revision < 1:
        raise _error(
            "expectedRevision 必须大于等于 1",
            code=VisibilityServiceCode.STALE_PREVIEW,
        )
    return expected_revision


def _validate_alias_arg(alias: Any) -> str | None:
    if alias is None:
        return None
    if not isinstance(alias, str):
        raise VisibilityPolicyError("alias 必须是字符串")
    return alias


def _effective_http_share_port(config: Any) -> int | None:
    """解析后的 HTTP 分享入口端口（gatewayPlainPort 优先，其次 staticGatewayPort）。"""
    try:
        from local_webpage_access.config import http_share_port

        return http_share_port(config)
    except Exception:  # noqa: BLE001 — 非标准配置对象按未知处理，不影响摘要
        return None


def _instance_effective_route_mismatch(
    workspace: Any,
    instance_id: str,
    identity: str,
    current_public: dict[str, Any] | None,
    target_policy: InstanceVisibilityPolicy,
    *,
    config: Any = None,
    expected_private_routes: list[Any] | None = None,
    target_lan_networks: list[str] | None = None,
) -> tuple[bool, list[str]]:
    """检查已保存策略与路由清单/最近应用状态是否失配，失配时必须允许重新应用修复。"""
    if workspace is None:
        return False, []
    from local_webpage_access.visibility_apply import read_apply_state
    from local_webpage_access.visibility_routes import load_route_manifest

    try:
        manifest = load_route_manifest(workspace)
    except Exception:  # noqa: BLE001 — 读取失败按缺失处理并在有应用记录时视为失配
        manifest = None
    try:
        apply_state = read_apply_state(workspace)
    except Exception:  # noqa: BLE001
        apply_state = None
    if manifest is None and not apply_state:
        return False, []
    reasons: list[str] = []
    if isinstance(apply_state, dict):
        if apply_state.get("block_reuse"):
            reasons.append("最近应用处于 block_reuse 阻塞状态")
        status = str(apply_state.get("status") or "").strip()
        if status and status != "verified":
            reasons.append(f"最近应用状态为 {status}，未核实生效")
    if manifest is None:
        reasons.append("路由清单缺失，需重新应用核实")
        return True, reasons
    public_routes = [
        route
        for route in manifest.routes
        if route.scope == "public"
        and str(route.instance_id or "") == instance_id
        and (
            not identity
            or not route.instance_identity
            or str(route.instance_identity) == identity
        )
    ]
    if current_public is not None:
        mode = str(current_public.get("mode") or "")
        protocol = str(current_public.get("protocol") or "http")
        host = str(current_public.get("listen_host") or "")
        try:
            port = int(current_public.get("listen_port") or 0)
        except (TypeError, ValueError):
            port = 0
        family = str(current_public.get("address_family") or "")
        matched = [
            route
            for route in public_routes
            if route.access_mode == mode
            and route.protocol == protocol
            and (not host or route.listen_host == host)
            and (not port or int(route.listen_port) == port)
            and (not family or route.address_family == family)
        ]
        if len(matched) != 1:
            reasons.append("已保存公网授权与路由清单不一致（路由缺失或失配）")
    elif public_routes:
        reasons.append("路由清单仍残留未授权的公网路由")
    private_routes = [
        route
        for route in manifest.routes
        if route.scope == "private"
        and str(route.instance_id or "") == instance_id
        and (
            not identity
            or not route.instance_identity
            or str(route.instance_identity) == identity
        )
    ]
    if expected_private_routes is not None:
        def route_effective_key(route: Any) -> str:
            value = {
                "access_mode": str(getattr(route, "access_mode", "") or ""),
                "address_family": str(getattr(route, "address_family", "") or ""),
                "listen_host": str(getattr(route, "listen_host", "") or ""),
                "listen_port": int(getattr(route, "listen_port", 0) or 0),
                "protocol": str(getattr(route, "protocol", "") or ""),
                "aliases": sorted(str(x) for x in (getattr(route, "aliases", ()) or ())),
                "path_prefix": str(getattr(route, "path_prefix", "/") or "/"),
                "allowed_sources": sorted(
                    str(x) for x in (getattr(route, "allowed_sources", ()) or ())
                ),
                "upstream_host": str(getattr(route, "upstream_host", "") or ""),
                "upstream_port": getattr(route, "upstream_port", None),
                "serve": str(getattr(route, "serve", "") or ""),
                "root": getattr(route, "root", None),
            }
            return json.dumps(value, ensure_ascii=False, sort_keys=True)

        actual_keys = sorted(route_effective_key(route) for route in private_routes)
        expected_keys = sorted(route_effective_key(route) for route in expected_private_routes)
        if actual_keys != expected_keys:
            actual_sources = sorted(
                {
                    source
                    for route in private_routes
                    for source in (getattr(route, "allowed_sources", ()) or ())
                }
            )
            expected_sources = sorted(
                {
                    source
                    for route in expected_private_routes
                    for source in (getattr(route, "allowed_sources", ()) or ())
                }
            )
            if actual_sources != expected_sources:
                reasons.append(
                    "私网路由来源限制与当前授权不一致（实际："
                    + (", ".join(actual_sources) or "空")
                    + "；期望："
                    + (", ".join(expected_sources) or "空")
                    + "）"
                )
            reasons.append("私网路由的来源、地址、端口、别名、路径或上游与当前授权不一致")
        return bool(reasons), reasons
    target_private = list(target_policy.private)
    target_private_set = set(target_private)
    manifest_private_modes = {
        str(route.access_mode or "").strip()
        for route in private_routes
        if str(route.access_mode or "").strip() in {"lan", "tailscale"}
    }
    if target_private and not private_routes:
        reasons.append("私网授权缺少对应路由")
    elif target_private_set and manifest_private_modes:
        missing_modes = sorted(target_private_set - manifest_private_modes)
        extra_modes = sorted(manifest_private_modes - target_private_set)
        if missing_modes:
            reasons.append("私网授权缺少对应路由（" + ", ".join(missing_modes) + "）")
        if extra_modes:
            reasons.append("路由清单仍残留未授权私网路由（" + ", ".join(extra_modes) + "）")
    if not target_private and private_routes:
        reasons.append("路由清单仍残留私网路由")
    if "lan" in target_private_set and target_lan_networks is not None:
        from local_webpage_access.visibility_policy import normalize_lan_networks

        lan_routes = [
            route for route in private_routes if str(route.access_mode or "") == "lan"
        ]
        if lan_routes:
            expected_sources = normalize_lan_networks(list(target_lan_networks))
            for route in lan_routes:
                try:
                    actual_sources = normalize_lan_networks(
                        list(getattr(route, "allowed_sources", ()) or ())
                    )
                except (TypeError, ValueError):
                    actual_sources = sorted(
                        str(x) for x in (getattr(route, "allowed_sources", ()) or ())
                    )
                if actual_sources != expected_sources:
                    reasons.append(
                        "私网路由来源限制与当前授权不一致（实际："
                        + (", ".join(actual_sources) or "空")
                        + "；期望："
                        + (", ".join(expected_sources) or "空")
                        + "）"
                    )
                    break
    from local_webpage_access.config import tls_enabled

    if config is not None and tls_enabled(config):
        # 内部 HTTPS 下每个已授权私网范围都必须有 protocol=https 主入口；仅剩
        # HTTP 分享路由不代表主入口生效。
        manifest_https_modes = {
            str(route.access_mode or "")
            for route in private_routes
            if route.protocol == "https"
        }
        for scope in sorted(target_private_set & {"lan", "tailscale"}):
            if scope not in manifest_https_modes:
                reasons.append(f"私网 HTTPS 主入口路由缺失：{scope}")
        target_share = set(target_policy.httpShareScopes)
        manifest_http_modes = {
            str(route.access_mode or "")
            for route in private_routes
            if route.protocol == "http"
        }
        for scope in sorted(target_share):
            if scope not in manifest_http_modes:
                reasons.append(f"私网 HTTP 分享路由缺失：{scope}")
        for scope in sorted(manifest_http_modes - target_share):
            if scope in {"lan", "tailscale"}:
                reasons.append(f"路由清单仍残留未授权私网 HTTP 分享：{scope}")
    return bool(reasons), reasons


def _private_retraction_release_reasons(
    registry: Any,
    state: dict[str, Any],
    target_private: list[str],
    workspace: Any,
) -> list[str]:
    """B06：存在未核实的私网撤回/block_reuse 时禁止重新放行私网授权。"""
    target = {str(scope) for scope in target_private if str(scope) in {"lan", "tailscale"}}
    if not target:
        return []
    reasons: list[str] = []
    identity = str(state.get("identity") or "")
    revoking: set[str] = set()
    if identity and registry is not None:
        try:
            from local_webpage_access.visibility_store import list_grants

            for grant in list_grants(registry, instance_identity=identity):
                if (
                    str(grant.get("scope") or "") in {"lan", "tailscale"}
                    and str(grant.get("status") or "") == "revoking"
                ):
                    revoking.add(str(grant.get("scope")))
        except Exception:  # noqa: BLE001 — 读取失败按存在未核实撤回处理（fail-closed）
            revoking = set(target)
    if revoking & target:
        reasons.append(
            "私网授权存在尚未核实的撤回（revoking/retracting），"
            "禁止重新放行；请先完成核实/恢复流程"
        )
    if workspace is not None:
        try:
            from local_webpage_access.visibility_apply import read_apply_state_strict

            apply_state = read_apply_state_strict(workspace)
        except Exception as exc:  # noqa: BLE001 — 状态不可读时 fail-closed
            reasons.append(f"路由网关应用状态不可读，禁止重新放行私网授权：{exc}")
        else:
            if isinstance(apply_state, dict) and apply_state.get("block_reuse"):
                reasons.append(
                    "最近应用处于 block_reuse 阻塞状态，禁止重新放行私网授权；"
                    "请先完成受保护恢复"
                )
    return reasons


def preview_instance_policy(
    registry: Any,
    instance_id: str,
    requested: InstanceVisibilityPolicy | dict[str, Any] | str,
    *,
    config: Any = None,
    existing_instance_ports: Any = (),
    public_binding: dict[str, Any] | None = None,
    gateway: Any = None,
    alias: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """只读预览变更：返回增删入口、影响对象、当前修订与确认摘要。"""
    if not registry.instance_exists(instance_id):
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") not in ACTIVE_STATES:
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    expected_revision = _validate_expected_revision(expected_revision)
    alias = _validate_alias_arg(alias)
    if expected_revision is not None and int(state["policy_revision"]) != expected_revision:
        raise _error(
            f"策略修订冲突：期望 {expected_revision}，当前 {state['policy_revision']}",
            code=VisibilityServiceCode.STALE_PREVIEW,
        )
    policy = parse_instance_visibility(requested)
    identity = state["identity"]
    workspace = _workspace_from_context(gateway=gateway, registry=registry)
    from local_webpage_access.visibility_routes import (
        manifest_target_fingerprint,
        persisted_instance_alias,
    )

    persisted_alias = persisted_instance_alias(workspace, instance_id, registry)
    requested_alias = str(alias).strip() if isinstance(alias, str) and alias.strip() else None
    effective_alias = persisted_alias
    alias_block = None
    if requested_alias is not None and requested_alias != persisted_alias:
        alias_block = (
            f"别名 {requested_alias!r} 未持久化于实例配置"
            f"（持久别名：{persisted_alias!r}），请先持久设置别名"
        )
        effective_alias = requested_alias
    current_private = list(state.get("private_scope") or [])
    current_http_share = list(state.get("http_share_scopes") or [])
    http_share_corrupt = bool(state.get("http_share_scopes_corrupt"))
    target_http_share = list(policy.httpShareScopes)
    current_public = _current_public_binding(registry, instance_id, identity)
    public_lifecycle = _public_grant_lifecycle(registry, instance_id, identity)
    pending_public_retraction = any(
        item.get("status") == "revoking" for item in public_lifecycle
    )
    if state.get("public_mode") and current_public is None and policy.public is not None:
        # 旧记录缺少方式/绑定不得自动直开；但明确撤回/清空（public=None）必须允许，
        # 否则残留 public_mode 无法通过停用出口清理。
        blocked_note = "旧公开记录缺少接入方式或监听绑定，须先撤回/复核"
    else:
        blocked_note = None
    new_public, binding_errors = _normalize_requested_binding(policy, public_binding)
    blocked_reasons = list(binding_errors)
    if blocked_note:
        blocked_reasons.append(blocked_note)
    if alias_block:
        blocked_reasons.append(alias_block)
    # W09-C15：迁移/恢复写入的 review_required 必须有真实约束力——
    # 复核未完成前禁止任何公网发布，直到通过 complete_instance_review 明确复核。
    if (
        policy.public is not None
        and state.get("operation_stage") == "review_required"
    ):
        blocked_reasons.append(
            "review_required: 实例存在未完成复核标记，公网发布前需先执行 "
            f"`lwa access complete-review {instance_id} --reviewed-by <复核人>` 完成复核"
        )
    target_block = _route_target_block_reason(registry, gateway, workspace, instance_id)
    adds_private_scope = any(scope not in current_private for scope in policy.private)
    share_added_scopes = [scope for scope in target_http_share if scope not in current_http_share]
    share_removed_scopes = [scope for scope in current_http_share if scope not in target_http_share]
    share_changed = bool(share_added_scopes or share_removed_scopes)
    changes_public_binding = new_public is not None and not _same_binding(current_public, new_public)
    if target_block and (adds_private_scope or share_added_scopes or changes_public_binding):
        blocked_reasons.append(target_block)
    if share_added_scopes:
        from local_webpage_access.config import http_share_port, tls_enabled

        if config is None or not tls_enabled(config) or getattr(config, "staticGateway", None) != "caddy":
            blocked_reasons.append(
                "仅启用内部 HTTPS 的 Caddy 工作区可开启私网 HTTP 分享"
            )
        elif effective_alias and http_share_port(config) is None:
            blocked_reasons.append("未配置 HTTP 分享入口端口（staticGatewayPort/gatewayPlainPort）")
    try:
        from local_webpage_access.visibility_store import workspace_compile_guard

        guard_reason = workspace_compile_guard(registry, workspace)
    except Exception as exc:  # noqa: BLE001
        guard_reason = f"工作区安全守卫检查失败：{exc}"
    if guard_reason:
        blocked_reasons.append(guard_reason)

    target_private = list(policy.private)
    blocked_reasons.extend(
        _private_retraction_release_reasons(registry, state, target_private, workspace)
    )
    added: list[dict[str, Any]] = []
    removed: list[dict[str, Any]] = []
    for scope in target_private:
        if scope not in current_private:
            added.append({"kind": "private", "scope": scope})
    for scope in current_private:
        if scope not in target_private:
            removed.append({"kind": "private", "scope": scope})

    # LAN 网段覆盖：按与编译器一致的有效网段计算差异；收缩/替换旧网段必须重新确认。
    from local_webpage_access.visibility_policy import normalize_lan_networks
    from local_webpage_access.visibility_routes import (
        resolve_effective_default_lan_networks,
    )

    cfg_visibility = getattr(config, "visibility", None)
    if cfg_visibility is not None:
        default_lan_networks = resolve_effective_default_lan_networks(config)
    else:
        default_lan_networks = []
    current_lan_raw = state.get("lan_networks")
    current_lan_networks = normalize_lan_networks(
        list(current_lan_raw) if current_lan_raw is not None else default_lan_networks
    )
    if policy.lanNetworks is not None:
        target_lan_networks = normalize_lan_networks(list(policy.lanNetworks))
    elif current_lan_raw is not None:
        target_lan_networks = list(current_lan_networks)
    else:
        target_lan_networks = list(current_lan_networks)
    lan_added = [net for net in target_lan_networks if net not in current_lan_networks]
    lan_removed = [net for net in current_lan_networks if net not in target_lan_networks]
    for net in lan_added:
        added.append({"kind": "lan_network", "network": net, "scope": net})
    for net in lan_removed:
        removed.append({"kind": "lan_network", "network": net, "scope": net})

    expected_private_routes: list[Any] | None = None
    http_share_candidates: list[dict[str, Any]] = []
    if (
        workspace is not None
        and getattr(config, "visibility", None) is not None
        and (target_http_share or current_http_share or share_added_scopes)
    ):
        from local_webpage_access.visibility_routes import compile_workspace_routes_from_state

        expected_public = None
        if new_public is not None:
            expected_public = {
                "mode": new_public.get("mode"),
                "protocol": new_public.get("protocol") or "http",
                "addressFamily": new_public.get("address_family"),
                "listenHost": new_public.get("listen_host"),
                "listenPort": new_public.get("listen_port"),
            }
        try:
            compile_kwargs: dict[str, Any] = {
                "override_instance_id": instance_id,
                "override_private": target_private,
                "override_http_share": target_http_share,
                "override_public": expected_public,
                "override_route_version": int(state["route_version"]) + 1,
                "override_alias": effective_alias,
                "persist_private_ports": False,
            }
            # 与提交侧 visibility_gateway_adapter._build_plan 保持同口径：仅在策略
            # 显式给出 lanNetworks 时传 override_lan_networks；缺省时沿用持久化覆盖或
            # 工作区默认有效网段，避免把默认空列表当成显式覆盖导致预览/提交候选不一致。
            if policy.lanNetworks is not None:
                compile_kwargs["override_lan_networks"] = target_lan_networks
            expected_plan = compile_workspace_routes_from_state(
                workspace,
                config,
                registry,
                **compile_kwargs,
            )
            expected_private_routes = [
                route
                for route in expected_plan.routes
                if route.scope == "private"
                and str(route.instance_id or "") == instance_id
                and str(route.instance_identity or "") == identity
            ]
            for route in expected_private_routes:
                if route.protocol != "http":
                    continue
                http_share_candidates.append(
                    {
                        "scope": route.access_mode,
                        "protocol": route.protocol,
                        "address_family": route.address_family,
                        "listen_host": route.listen_host,
                        "listen_port": int(route.listen_port),
                        "aliases": list(route.aliases),
                        "path_prefix": route.path_prefix,
                        "allowed_sources": list(route.allowed_sources),
                        "upstream_host": route.upstream_host,
                        "upstream_port": route.upstream_port,
                        "serve": route.serve,
                        "root": route.root,
                    }
                )
        except Exception as exc:  # noqa: BLE001 — 无法生成准确目标时禁止凭旧摘要应用
            blocked_reasons.append(f"无法预生成目标路由与分享候选端口：{exc}")

    # HTTP 分享差异：移除列出旧入口，新增绑定本次编译得到的具体候选入口。
    existing_share_routes: list[Any] = []
    try:
        from local_webpage_access.visibility_routes import load_route_manifest

        manifest_for_diff = load_route_manifest(workspace)
        if manifest_for_diff is not None:
            existing_share_routes = [
                route
                for route in manifest_for_diff.routes
                if route.scope == "private"
                and route.protocol == "http"
                and str(route.instance_id or "") == instance_id
                and (
                    not identity
                    or not route.instance_identity
                    or str(route.instance_identity) == identity
                )
            ]
    except Exception:  # noqa: BLE001
        existing_share_routes = []
    for scope in share_removed_scopes:
        matched = [
            route for route in existing_share_routes if route.access_mode == scope
        ]
        if not matched:
            removed.append(
                {
                    "kind": "http_share",
                    "scope": scope,
                    "protocol": "http",
                    "action": "remove",
                }
            )
        for route in matched:
            removed.append(
                {
                    "kind": "http_share",
                    "scope": scope,
                    "protocol": "http",
                    "action": "remove",
                    "listen_host": route.listen_host,
                    "listen_port": int(route.listen_port),
                    "address_family": route.address_family,
                    "alias": route.aliases[0] if route.aliases else None,
                }
            )
    for scope in share_added_scopes:
        candidates = [
            dict(candidate)
            for candidate in http_share_candidates
            if candidate.get("scope") == scope
        ]
        added.append(
            {
                "kind": "http_share",
                "scope": scope,
                "protocol": "http",
                "action": "add",
                "alias": effective_alias,
                "port_source": "shared_alias" if effective_alias else "dedicated_pool",
                "routes": candidates,
            }
        )

    blocked_reasons.extend(
        _private_scope_precheck_reasons(
            gateway,
            config,
            target_private=target_private,
            current_private=current_private,
            target_lan_networks=target_lan_networks,
            lan_networks_changed=bool(lan_added),
            explicit_lan_networks=policy.lanNetworks is not None,
        )
    )

    public_changed = not _same_binding(current_public, new_public)
    if pending_public_retraction and new_public is not None:
        # 撤旧尚未核实关闭时，即使申请复用同一绑定也视作“先撤旧、再启用”，
        # 必须重新预览并显式确认，禁止沿用撤回前的旧摘要直接复活授权。
        public_changed = True
    if public_changed:
        if current_public is not None:
            removed.append({"kind": "public", **current_public})
        if new_public is not None:
            added.append({"kind": "public", **new_public})

    current_declared_mode = state.get("public_mode") or None
    target_declared_mode = new_public["mode"] if new_public is not None else None
    stale_identity_public_mode = current_declared_mode != target_declared_mode
    if new_public is not None and public_changed and not blocked_reasons:
        assert config is not None or config is None
        reason = forbidden_port_reason(
            new_public["listen_port"],
            config=config,
            purpose="public",
            admin_port=_effective_admin_port(
                config,
                gateway,
                _workspace_from_context(gateway=gateway, registry=registry),
            ),
            existing_instance_ports=_merged_instance_ports(registry, existing_instance_ports),
            reserved_ports=reserved_ports(registry),
        )
        if reason:
            blocked_reasons.append(reason)
        gw_reason = _gateway_port_conflict(gateway, new_public, instance_id=instance_id)
        if gw_reason:
            blocked_reasons.append(gw_reason)

    repair_actions = (
        ["私网 HTTP 分享记录损坏或越权，已忽略；需应用本次变更清理并重新核实"]
        if http_share_corrupt
        else []
    )
    requires_confirmation = (
        bool(removed)
        or share_changed
        or http_share_corrupt
        or any(item.get("kind") == "public" for item in added)
        or (pending_public_retraction and policy.public is not None)
    )
    content_revision = _instance_revision(registry, instance_id)
    manifest_target = manifest_target_fingerprint(workspace, instance_id)
    effective_mismatch, effective_mismatch_reasons = _instance_effective_route_mismatch(
        workspace,
        instance_id,
        identity,
        current_public,
        policy,
        config=config,
        expected_private_routes=expected_private_routes,
        target_lan_networks=target_lan_networks,
    )
    from local_webpage_access.config import tls_enabled

    if config is not None and tls_enabled(config):
        # 内部 HTTPS 下私网 HTTP 路由只能来自分享；授权里已没有、清单里仍在的
        # 即残留监听，应用时会移除，预览须如实列出并要求确认。
        handled = set(target_http_share) | set(share_removed_scopes)
        for route in existing_share_routes:
            if route.access_mode in handled:
                continue
            removed.append(
                {
                    "kind": "http_share",
                    "scope": route.access_mode,
                    "protocol": "http",
                    "action": "remove",
                    "residual": True,
                    "listen_host": route.listen_host,
                    "listen_port": int(route.listen_port),
                    "address_family": route.address_family,
                    "alias": route.aliases[0] if route.aliases else None,
                }
            )
            requires_confirmation = True
    if effective_mismatch:
        repair_actions.append(
            "实际路由与已保存授权不一致（" + "；".join(effective_mismatch_reasons)
            + "）；应用本次变更将按授权重新生成并核实"
        )
    _visibility_cfg = getattr(config, "visibility", None)
    route_config = {
        "gatewayTls": getattr(config, "gatewayTls", None),
        "staticGatewayPort": getattr(config, "staticGatewayPort", None),
        # 分享端口来源与后端变化必须使旧摘要失效（第四稿 4.2 / WBS P04.02）。
        "gatewayPlainPort": getattr(config, "gatewayPlainPort", None),
        "staticGateway": getattr(config, "staticGateway", None),
        "effectiveHttpSharePort": (
            _effective_http_share_port(config) if config is not None else None
        ),
        "managerPort": getattr(config, "managerPort", None),
        "gatewayTlsPort": getattr(config, "gatewayTlsPort", None),
        "managerTlsPort": getattr(config, "managerTlsPort", None),
        "lanIpStrategy": getattr(config, "lanIpStrategy", None),
        "manualLanIp": getattr(config, "manualLanIp", None),
        "lanNetworks": list(getattr(_visibility_cfg, "lanNetworks", None) or []),
        "outletEnabled": bool(
            getattr(getattr(_visibility_cfg, "outlet", None), "enabled", False)
        ),
        "existingInstancePorts": sorted(
            int(port)
            for port in (existing_instance_ports or ())
            if isinstance(port, int) and not isinstance(port, bool)
        ),
        "portPool": (
            [
                getattr(getattr(config, "portPool", None), "start", None),
                getattr(getattr(config, "portPool", None), "end", None),
            ]
            if getattr(config, "portPool", None) is not None
            else None
        ),
        # BUG-1693：管理范围/网段等授权配置变化必须使旧预览摘要失效。
        "authorizationConfig": visibility_authorization_snapshot(config),
        "workspaceDiskAuthorizationConfig": _disk_visibility_authorization_snapshot(
            _workspace_from_context(gateway=gateway, registry=registry)
        ),
    }
    summary_payload = {
        "instance_id": instance_id,
        "instance_identity": identity,
        "workspace_id": state.get("workspace_id"),
        "policy_revision": int(state["policy_revision"]),
        "route_version": int(state["route_version"]),
        "instance_revision": content_revision,
        "source_identity": state.get("source_identity"),
        "target_policy": policy.model_dump(mode="json"),
        "public_binding": new_public,
        "current_private": current_private,
        "current_http_share_scopes": current_http_share,
        "target_http_share_scopes": target_http_share,
        "http_share_candidates": http_share_candidates,
        "http_share_corrupt": http_share_corrupt,
        "current_lan_networks": current_lan_networks,
        "target_lan_networks": target_lan_networks,
        "current_public_binding": current_public,
        "public_grant_lifecycle": public_lifecycle,
        "pending_public_retraction": pending_public_retraction,
        "operation_stage": state.get("operation_stage"),
        "added": added,
        "removed": removed,
        "alias": effective_alias,
        "requested_alias": requested_alias,
        "manifest_target": manifest_target,
        "route_config": route_config,
    }
    digest = digest_payload(summary_payload)
    return {
        "instance_id": instance_id,
        "instance_identity": identity,
        "policy_version": policy.version,
        "policy_revision": int(state["policy_revision"]),
        "route_version": int(state["route_version"]),
        "source_identity": state.get("source_identity"),
        "instance_revision": content_revision,
        "alias": effective_alias,
        "manifest_target": manifest_target,
        "current_policy": {
            "version": policy.version,
            "private": current_private,
            "httpShareScopes": current_http_share,
            "public": ({"mode": current_public["mode"]} if current_public is not None else None),
        },
        "current_public_binding": current_public,
        "current_http_share_scopes": current_http_share,
        "target_http_share_scopes": target_http_share,
        "http_share_added": share_added_scopes,
        "http_share_removed": share_removed_scopes,
        "http_share_candidates": http_share_candidates,
        "current_lan_networks": current_lan_networks,
        "target_lan_networks": target_lan_networks,
        "target_policy": policy.model_dump(mode="json"),
        "public_binding": new_public,
        "added": added,
        "removed": removed,
        "changed": bool(
            added
            or removed
            or stale_identity_public_mode
            or effective_mismatch
            or http_share_corrupt
        ),
        "effectiveMismatch": effective_mismatch,
        "effectiveMismatchReasons": effective_mismatch_reasons,
        "repair_actions": repair_actions,
        "requires_confirmation": requires_confirmation,
        "blocked": bool(blocked_reasons),
        "blocked_reasons": blocked_reasons,
        "blockedReasons": blocked_reasons,
        "confirmation_digest": digest,
        "confirmationDigest": digest,
        "previewDigest": digest,
        "impact": {
            "instance_id": instance_id,
            "instance_identity": identity,
            "private_scopes": target_private,
            "http_share_scopes": target_http_share,
            "public": new_public,
        },
    }


def _rollback_verified(gateway: Any, plan: dict[str, Any]) -> bool:
    """仅当网关显式返回已核实的安全回滚结果时才允许释放新端口保留。"""
    rollback = getattr(gateway, "rollback_visibility", None)
    if not callable(rollback):
        return False
    try:
        result = rollback(plan)
    except Exception:  # noqa: BLE001 — 回滚失败/未知不得当作成功
        return False
    return result is True or (
        isinstance(result, dict)
        and result.get("verified") is True
        and result.get("ok", True) is True
        and result.get("rolledBack", True) is True
        and result.get("block_reuse", False) is False
        and result.get("status") != "unknown"
    )


def _release_failed_new_reservation(
    registry: Any,
    binding: dict[str, Any] | None,
    *,
    op_id: str,
    reason: str,
) -> None:
    """网关未成功且已回滚时，清理本次新写出的端口保留，避免永久锁死端口。"""
    if not binding:
        return
    from local_webpage_access.visibility_store import release_reservation

    with contextlib.suppress(Exception):
        release_reservation(
            registry,
            port=int(binding.get("listen_port") or 0),
            address_family=binding.get("address_family") or "ipv4",
            listen_host=binding.get("listen_host") or "",
            verified_clear=True,
            confirmed_by="visibility-service",
            release_reason=f"{op_id}: {reason}（已回滚，未生效）",
            release_evidence={
                "active_connections": 0,
                "backend_clear": True,
                "external_mapping": "confirmed_removed",
            },
        )


@operation_locked
def apply_policy_change(
    registry: Any,
    instance_id: str,
    requested: InstanceVisibilityPolicy | dict[str, Any] | str,
    *,
    gateway: Any,
    preview_digest: str | None = None,
    confirmation_digest: str | None = None,
    expected_revision: int | None = None,
    confirmed: bool = False,
    public_binding: dict[str, Any] | None = None,
    operation_id: str | None = None,
    config: Any = None,
    existing_instance_ports: Any = (),
    source_identity: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    """复核预览并应用策略变更；网关成功且核实后才提交新授权修订。"""
    digest_arg = preview_digest or confirmation_digest
    if not digest_arg:
        raise _error(
            "应用可见范围变更缺少预览确认摘要（请先预览并携带 confirmation_digest）",
            code=VisibilityServiceCode.MISSING_CONFIRMATION,
        )
    policy = parse_instance_visibility(requested)
    alias = _validate_alias_arg(alias)
    expected_revision = _validate_expected_revision(expected_revision)
    normalized_raw_binding = dict(public_binding or {})
    payload = {
        "instance_id": instance_id,
        "requested": policy.model_dump(mode="json"),
        "public_binding": normalized_raw_binding,
        "preview_digest": digest_arg,
        "expected_revision": expected_revision,
        "alias": alias,
    }
    request_hash = digest_payload(payload)
    op_id = operation_id or f"vis-{instance_id}-{uuid.uuid4().hex[:12]}"

    existing_op = get_operation(registry, op_id) if operation_id else None
    if existing_op is not None:
        if existing_op["request_hash"] != request_hash:
            raise VisibilityConflictError(f"操作 {op_id} 已存在但请求参数不同")
        if existing_op["status"] == "succeeded":
            result = dict(existing_op.get("result") or {})
            result["operation_id"] = op_id
            result["idempotent"] = True
            return result
        if existing_op["status"] in ("pending", "running"):
            raise _error(f"操作 {op_id} 正在进行中，不能并发重试", code="operation_in_progress")

    state = get_instance_state(registry, instance_id)
    if not state:
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
    if source_identity is not None and state.get("source_identity") != source_identity:
        raise VisibilityConflictError("实例来源身份已变化，旧预览/确认不能应用")

    # 写入前在锁内重读配置；配置文件损坏时阻断，不回退调用方旧内存快照。
    # 调用方显式传入 config 时以其为策略基线（管理 API 已在请求入口严格重读磁盘），
    # 此处仍解析磁盘配置用于发现损坏。
    fresh_config = config
    ws_obj = _workspace_from_context(gateway=gateway, registry=registry)
    cfg_path = getattr(ws_obj, "config_path", None) if ws_obj is not None else None
    expected_config_digest: str | None = None
    if cfg_path is not None and Path(cfg_path).is_file():
        from local_webpage_access.config_edit import load_visibility_config_snapshot

        disk_config, _raw_cfg_digest = load_visibility_config_snapshot(ws_obj)
        if config is not None:
            fresh_management = visibility_authorization_snapshot(config).get(
                "management"
            )
            disk_management = visibility_authorization_snapshot(disk_config).get(
                "management"
            )
            if (
                fresh_management is not None
                and disk_management is not None
                and fresh_management != disk_management
            ):
                # BUG-1693：保留针对管理范围的明确错误，便于 CLI 提示重新预览。
                raise _error(
                    "工作区管理可见范围配置已变更，请重新预览",
                    code=VisibilityServiceCode.STALE_PREVIEW,
                )
        # M11：发生任何授权配置漂移（网段/出口/TLS/端口等）时，锁内一律以
        # 磁盘完整快照重算摘要与计划，调用方旧内存快照不得沿用。旧确认摘要与
        # 当前完整摘要不一致时在下方直接拒绝，且尚未产生任何操作记录/写入。
        fresh_config = disk_config
        expected_config_digest = visibility_authorization_digest(disk_config)
    if expected_config_digest is None:
        expected_config_digest = visibility_authorization_digest(fresh_config)

    # W10.02 / BUG-1311：未通过摘要、修订与确认校验前不创建操作记录。
    fresh = preview_instance_policy(
        registry,
        instance_id,
        policy,
        config=fresh_config,
        existing_instance_ports=existing_instance_ports,
        public_binding=public_binding,
        gateway=gateway,
        alias=alias,
    )
    if fresh["confirmation_digest"] != digest_arg:
        raise _error(
            "预览已过期或确认摘要与当前实例/策略不一致，请重新预览",
            code=VisibilityServiceCode.STALE_PREVIEW,
        )
    if expected_revision is not None and int(fresh["policy_revision"]) != expected_revision:
        raise _error(
            f"策略修订冲突：期望 {expected_revision}，当前 {fresh['policy_revision']}",
            code=VisibilityServiceCode.STALE_PREVIEW,
        )
    if fresh["blocked"]:
        raise _error("变更被阻止：" + "；".join(fresh["blocked_reasons"]), code="blocked")
    if fresh["requires_confirmation"] and not confirmed:
        raise _error(
            "缩减可见范围、切换或新增公网入口需要显式确认",
            code=VisibilityServiceCode.CONFIRMATION_REQUIRED,
        )
    if fresh.get("changed") is False:
        noop_result = {
            "operation_id": op_id,
            "instance_id": instance_id,
            "instance_identity": state.get("identity"),
            "policy_revision": int(state["policy_revision"]),
            "route_version": int(state["route_version"]),
            "added": [],
            "removed": [],
            "public_binding": fresh["public_binding"],
            "private": list(fresh["target_policy"].get("private") or []),
            "http_share_scopes": list(
                fresh["target_policy"].get("httpShareScopes") or []
            ),
            "verified": False,
            "gateway": None,
            "idempotent": False,
            "changed": False,
            "note": "策略没有变化，未修改授权、未调用网关，也未重新核实网关生效状态",
        }
        if existing_op is None:
            create_operation(
                registry,
                operation_id=op_id,
                kind="visibility.set",
                payload=payload,
                request_hash=request_hash,
                instance_id=instance_id,
                instance_identity=state.get("identity"),
                expected_revision=expected_revision,
                stage="no_change",
                status="succeeded",
            )
            update_operation(
                registry,
                op_id,
                stage="no_change",
                status="succeeded",
                result=noop_result,
            )
        else:
            update_operation(
                registry,
                op_id,
                stage="no_change",
                status="succeeded",
                result=noop_result,
            )
        return noop_result

    if existing_op is None:
        create_operation(
            registry,
            operation_id=op_id,
            kind="visibility.set",
            payload=payload,
            request_hash=request_hash,
            instance_id=instance_id,
            instance_identity=state.get("identity"),
            expected_revision=expected_revision,
            stage="previewed",
            status="pending",
        )
    else:
        update_operation(registry, op_id, stage="previewed", status="pending")

    try:
        if gateway is None:
            raise VisibilityBlockedError("可见范围变更尚未接入路由网关")

        state = get_instance_state(registry, instance_id)
        assert state is not None
        preserve_review_required = state.get("operation_stage") == "review_required"
        identity = state["identity"]
        old_binding = fresh["current_public_binding"]
        new_binding = fresh["public_binding"]
        public_changed = not _same_binding(old_binding, new_binding)
        route_version = int(state["route_version"]) + 1
        plan = {
            "operation_id": op_id,
            "instance_id": instance_id,
            "instance_identity": identity,
            "workspace_id": state["workspace_id"],
            "policy_revision": int(state["policy_revision"]),
            "route_version": route_version,
            "target_policy": policy.model_dump(mode="json"),
            "target_binding": new_binding,
            "previous_binding": old_binding,
            "added": fresh["added"],
            "removed": fresh["removed"],
            "http_share_candidates": fresh["http_share_candidates"],
            "alias": fresh.get("alias"),
            "expected_config_digest": expected_config_digest,
        }
        resolved_alias = fresh.get("alias")
        workspace_ctx = _workspace_from_context(gateway=gateway, registry=registry)
        apply_fn = getattr(gateway, "apply_visibility", None)
        verify_fn = getattr(gateway, "verify_visibility", None)
        current_private_scopes = list(
            fresh.get("current_private")
            or (fresh.get("current_policy") or {}).get("private")
            or []
        )
        removed_private = [
            scope for scope in current_private_scopes if scope not in list(policy.private)
        ]
        previous_operation_stage = state.get("operation_stage") or "stable"

        def _verify_result(candidate: dict[str, Any], result: Any) -> bool:
            if not callable(verify_fn):
                return False
            try:
                verdict = verify_fn(candidate, result)
                if verdict is not True and not (
                    isinstance(verdict, dict)
                    and verdict.get("ok", verdict.get("verified")) is True
                    and verdict.get("verified", True) is True
                ):
                    return False
                old = candidate.get("previous_binding")
                listener_check = getattr(gateway, "verify_retracted_listener", None)
                if old and not candidate.get("target_binding") and callable(listener_check):
                    return listener_check(old) is True
                return True
            except Exception:  # noqa: BLE001 — 核实失败时不可提交授权或释放保留
                return False

        def _capture_rollback(reason: str) -> bool:
            rollback_ok = _rollback_verified(gateway, plan)
            if rollback_ok and removed_private:
                # M12：只有网关回滚已核实后才恢复旧私网授权；恢复失败按回滚
                # 未知处理，保留 revoking/retracting 供核对，禁止静默放行。
                try:
                    restore_private_grants(
                        registry,
                        instance_id,
                        removed_private,
                        operation_stage=previous_operation_stage,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("回滚后恢复私网授权失败，保留待核实状态")
                    rollback_ok = False
            if rollback_ok and public_changed and new_binding is not None:
                _release_failed_new_reservation(
                    registry, new_binding, op_id=op_id, reason=reason
                )
            return rollback_ok

        if not callable(apply_fn):
            update_operation(
                registry,
                op_id,
                stage="gateway_missing",
                status="failed",
                error={"code": "gateway_missing", "message": "网关缺少 apply_visibility 适配器"},
            )
            raise VisibilityBlockedError("网关缺少 apply_visibility 适配器")

        # ---- 撤旧优先：公网模式切换或纯撤回都先持久化保留并应用撤旧计划 ----
        # begin_public_retraction 仅标记 revoking 并保留旧 public_mode/binding：
        # 撤旧失败或监听未关闭时仍可被出口依赖查询与 revoke 重试发现；仅当撤旧
        # 核实关闭后才 mark_public_retracted 撤销授权并清空 public_mode。
        if public_changed and old_binding is not None:
            update_operation(registry, op_id, stage="revoking", status="running")
            reserve_public_retraction(
                registry,
                instance_id,
                mode=old_binding.get("mode"),
                address_family=old_binding.get("address_family") or "ipv4",
                listen_host=old_binding.get("listen_host") or "",
                listen_port=int(old_binding.get("listen_port") or 0),
                reason=f"public entry changed/retracted ({op_id})",
            )
            begin_public_retraction(registry, instance_id, operation_stage="retracting")
            retract_policy = InstanceVisibilityPolicy(
                private=list(state.get("private_scope") or []),
                httpShareScopes=list(state.get("http_share_scopes") or []),
                public=None,
            )
            retract_plan = {
                "operation_id": f"{op_id}:retract",
                "parent_operation_id": op_id,
                "phase": "retract",
                "instance_id": instance_id,
                "instance_identity": identity,
                "workspace_id": state["workspace_id"],
                "policy_revision": int(state["policy_revision"]),
                "route_version": route_version,
                "target_policy": retract_policy.model_dump(mode="json"),
                "target_binding": None,
                "previous_binding": old_binding,
                "added": [],
                "removed": [
                    {
                        "kind": "public",
                        "mode": old_binding.get("mode"),
                        "listen_host": old_binding.get("listen_host"),
                        "listen_port": old_binding.get("listen_port"),
                    }
                ],
                "alias": resolved_alias,
                "expected_config_digest": expected_config_digest,
            }
            try:
                retract_result = apply_fn(retract_plan)
            except Exception as exc:  # noqa: BLE001
                done = _rollback_verified(gateway, retract_plan)
                if not done:
                    _mark_apply_unknown(workspace_ctx, f"撤旧失败且回滚未知：{exc}")
                _force_update_operation(
                    registry,
                    op_id,
                    stage="retract_failed",
                    status="rolled_back" if done else "failed",
                    error={"code": "gateway_error", "message": f"撤旧失败：{exc}"},
                )
                raise VisibilityBlockedError(f"网关应用失败（撤旧）：{exc}") from exc
            # 撤旧阶段自身也必须核实（含适配器显式旧监听关闭核实）。核实失败
            # 绝不调用 rollback_visibility（其空操作短路会把失败误记为已回滚）；
            # DB 保持 revoking/public_mode 旧值，旧端口继续列入出口依赖待重试。
            retract_ok = _verify_result(retract_plan, retract_result)
            if not retract_ok:
                _force_update_operation(
                    registry,
                    op_id,
                    stage="retract_verify_failed",
                    status="failed",
                    error={
                        "code": "retract_verify_failed",
                        "message": "撤旧后旧公网入口未能核实关闭",
                    },
                )
                raise VisibilityBlockedError(
                    "撤旧后旧公网入口未能核实关闭，已停止启用新入口；"
                    "旧授权保持待撤回状态，可重试撤回或停用出口"
                )
            try:
                mark_public_retracted(registry, instance_id)
                update_operation(registry, op_id, stage="retracted", status="running")
            except Exception as exc:  # noqa: BLE001 — 撤旧已核实，但持久化失败不得留下 running
                _force_update_operation(
                    registry,
                    op_id,
                    stage="retract_persist_failed",
                    status="failed",
                    error={
                        "code": "persistence_error",
                        "message": f"撤旧后持久化失败：{exc}",
                        "possiblyPublic": False,
                    },
                )
                raise VisibilityBlockedError(f"撤旧后持久化失败：{exc}") from exc

        if (
            public_changed
            and old_binding is not None
            and new_binding is None
            and not removed_private
            and set(current_private_scopes) == set(policy.private)
            and list(policy.httpShareScopes)
            == list(fresh.get("current_http_share_scopes") or [])
            and policy.lanNetworks is None
        ):
            # 纯公网撤回已在 retract 阶段实际移除并核实旧监听；不得再次下发
            # 相同目标或制造一次无意义的二次发布/核实/回滚。
            new_state = set_instance_policy(
                registry,
                instance_id,
                policy,
                expected_revision=int(state["policy_revision"]),
                route_version=route_version,
                operation_stage=(
                    "review_required" if preserve_review_required else "verified"
                ),
                workspace=workspace_ctx,
            )
            add, removed = fresh["added"], fresh["removed"]
            result = {
                "operation_id": op_id,
                "instance_id": instance_id,
                "instance_identity": identity,
                "policy_revision": int(new_state["policy_revision"]),
                "route_version": int(new_state["route_version"]),
                "added": add,
                "removed": removed,
                "public_binding": None,
                "verified": True,
                "gateway": {"applied": True, "pureRetraction": True},
                "idempotent": False,
                "changed": True,
            }
            update_operation(
                registry,
                op_id,
                stage="verified",
                status="succeeded",
                result=result,
            )
            with contextlib.suppress(Exception):
                summary = _change_summary(removed, add)
                registry.add_event(instance_id, "visibility", f"可见范围已更新：{summary}")
            return result

        if public_changed and new_binding is not None:
            try:
                reserve_resource(
                    registry,
                    port=int(new_binding["listen_port"]),
                    address_family=new_binding["address_family"],
                    listen_host=new_binding["listen_host"],
                    instance_id=instance_id,
                    instance_identity=identity,
                    purpose="public",
                    reason=f"pending public grant ({op_id})",
                    workspace_id=state["workspace_id"],
                )
            except VisibilityConflictError:
                _force_update_operation(
                    registry,
                    op_id,
                    stage="reserved_conflict",
                    status="rejected",
                    error={"code": "port_conflict", "message": "专用端口仍被保留或占用"},
                )
                raise
            except Exception as exc:  # noqa: BLE001 — 保留写入失败也不得卡在 running
                _force_update_operation(
                    registry,
                    op_id,
                    stage="reserve_failed",
                    status="failed",
                    error={"code": "persistence_error", "message": f"端口保留写入失败：{exc}"},
                )
                raise VisibilityBlockedError(f"端口保留写入失败：{exc}") from exc
        try:
            update_operation(registry, op_id, stage="applying", status="running")
        except Exception as exc:  # noqa: BLE001
            if public_changed and new_binding is not None:
                _release_failed_new_reservation(
                    registry, new_binding, op_id=op_id, reason="apply state persist failed"
                )
            _force_update_operation(
                registry,
                op_id,
                stage="apply_persist_failed",
                status="failed",
                error={"code": "persistence_error", "message": f"操作状态写入失败：{exc}"},
            )
            raise VisibilityBlockedError(f"操作状态写入失败：{exc}") from exc

        # M12：仅在真正即将调用主网关应用前暂存私网撤回；此前任何能力检查、
        # 撤旧、端口预留或状态写入失败都不应把私网授权卡在 revoking。
        if removed_private:
            try:
                begin_private_retraction(
                    registry, instance_id, removed_private, operation_stage="retracting"
                )
            except Exception as exc:  # noqa: BLE001
                if public_changed and new_binding is not None:
                    _release_failed_new_reservation(
                        registry,
                        new_binding,
                        op_id=op_id,
                        reason="private retraction persist failed",
                    )
                _force_update_operation(
                    registry,
                    op_id,
                    stage="private_retract_persist_failed",
                    status="failed",
                    error={
                        "code": "persistence_error",
                        "message": f"私网撤回状态写入失败：{exc}",
                        "possiblyPublic": False,
                    },
                )
                raise VisibilityBlockedError(f"私网撤回状态写入失败：{exc}") from exc

        from local_webpage_access.visibility_routes import ShareCandidateChanged

        try:
            gateway_result = apply_fn(plan)
        except ShareCandidateChanged as exc:
            # 仅编译阶段抛出，未重载网关；撤销本次暂存并恢复原阶段。
            restore_failed = False
            if removed_private:
                try:
                    restore_private_grants(
                        registry,
                        instance_id,
                        removed_private,
                        operation_stage=previous_operation_stage,
                    )
                except Exception:  # noqa: BLE001
                    restore_failed = True
                    log.exception("分享候选变化后恢复私网授权失败")
            if restore_failed:
                _force_update_operation(
                    registry,
                    op_id,
                    stage="private_retract_restore_failed",
                    status="failed",
                    error={
                        "code": "persistence_error",
                        "message": "网关未应用，但恢复私网授权失败，保留撤回待核实状态",
                        "possiblyPublic": False,
                    },
                )
                raise VisibilityBlockedError(
                    "网关未应用，但恢复私网授权失败，保留撤回待核实状态"
                ) from exc
            _force_update_operation(
                registry,
                op_id,
                stage="stale_preview",
                status="rejected",
                error={"code": VisibilityServiceCode.STALE_PREVIEW, "message": str(exc)},
            )
            if public_changed and new_binding is not None:
                _release_failed_new_reservation(
                    registry, new_binding, op_id=op_id, reason="share candidate changed"
                )
            raise _error(str(exc), code=VisibilityServiceCode.STALE_PREVIEW) from exc
        except Exception as exc:  # noqa: BLE001 — 网关失败必须记录并保持安全状态
            rollback_ok = _capture_rollback("gateway apply failed")
            if not rollback_ok:
                _mark_apply_unknown(workspace_ctx, f"网关应用失败且回滚未知：{exc}")
            _force_update_operation(
                registry,
                op_id,
                stage="apply_failed",
                status="rolled_back" if rollback_ok else "failed",
                error={
                    "code": "gateway_error",
                    "message": str(exc),
                    "possiblyPublic": not rollback_ok,
                },
            )
            if rollback_ok:
                raise VisibilityBlockedError(f"网关应用失败：{exc}") from exc
            raise VisibilityBlockedError(
                f"网关应用失败且回滚结果未知（保留新端口占用待核对）：{exc}"
            ) from exc

        try:
            update_operation(registry, op_id, stage="verifying", status="running")
        except Exception as exc:  # noqa: BLE001 — 网关已生效但状态写入失败，必须补偿回滚
            rollback_ok = _capture_rollback("post-gateway persistence failed")
            if not rollback_ok:
                _mark_apply_unknown(workspace_ctx, f"网关已应用但持久化失败且回滚未知：{exc}")
            _force_update_operation(
                registry,
                op_id,
                stage="persist_failed",
                status="rolled_back" if rollback_ok else "failed",
                error={
                    "code": "persistence_error",
                    "message": f"网关应用后持久化失败：{exc}",
                    "possiblyPublic": not rollback_ok,
                },
            )
            if rollback_ok:
                raise VisibilityBlockedError(f"网关应用后持久化失败，已回退路由：{exc}") from exc
            raise VisibilityBlockedError(
                f"网关应用后持久化失败且回滚结果未知（可能仍公开）：{exc}"
            ) from exc
        if callable(verify_fn):
            verified = _verify_result(plan, gateway_result)
            if not verified:
                rollback_ok = _capture_rollback("gateway verify failed")
                if not rollback_ok:
                    _mark_apply_unknown(workspace_ctx, "网关应用后核实失败且回滚未知")
                _force_update_operation(
                    registry,
                    op_id,
                    stage="verify_failed",
                    status="rolled_back" if rollback_ok else "failed",
                    error={
                        "code": "verify_failed",
                        "message": "网关应用后核实失败",
                        "possiblyPublic": not rollback_ok,
                    },
                )
                if rollback_ok:
                    raise VisibilityBlockedError("网关应用后核实失败，已回退路由")
                raise VisibilityBlockedError("网关应用后核实失败且回滚结果未知，保留端口占用")
            verified = True
        else:
            rollback_ok = _capture_rollback("gateway verification unavailable")
            if not rollback_ok:
                _mark_apply_unknown(workspace_ctx, "网关缺少核实能力且回滚未知")
            _force_update_operation(
                registry,
                op_id,
                stage="verification_unavailable",
                status="rolled_back" if rollback_ok else "failed",
                error={
                    "code": "verification_unavailable",
                    "message": "网关缺少 verify_visibility 核实能力，未提交新授权",
                    "possiblyPublic": not rollback_ok,
                },
            )
            raise VisibilityBlockedError("网关缺少核实能力，已回退路由且未提交新授权")

        try:
            new_state = set_instance_policy(
                registry,
                instance_id,
                policy,
                expected_revision=int(state["policy_revision"]),
                public_binding=new_binding if policy.public is not None else None,
                route_version=route_version,
                operation_stage=(
                    "review_required"
                    if preserve_review_required
                    else ("verified" if verified else "applied_unverified")
                ),
                workspace=workspace_ctx,
            )
        except Exception as exc:  # noqa: BLE001 — 任何持久化失败都必须补偿回滚网关路由
            reason = "revision conflict" if isinstance(exc, VisibilityConflictError) else "persistence failure"
            rollback_ok = _capture_rollback(reason)
            if not rollback_ok:
                _mark_apply_unknown(workspace_ctx, f"授权持久化失败且回滚未知：{exc}")
            _force_update_operation(
                registry,
                op_id,
                stage="revision_conflict" if isinstance(exc, VisibilityConflictError) else "persist_failed",
                status="rolled_back" if rollback_ok else "failed",
                error={
                    "code": "revision_conflict" if isinstance(exc, VisibilityConflictError) else "persistence_error",
                    "message": str(exc),
                    "possiblyPublic": not rollback_ok,
                },
            )
            if isinstance(exc, VisibilityConflictError):
                raise
            if rollback_ok:
                raise VisibilityBlockedError(f"网关应用后授权持久化失败，已回退路由：{exc}") from exc
            raise VisibilityBlockedError(
                f"网关应用后授权持久化失败且回滚结果未知（可能仍公开）：{exc}"
            ) from exc

        add, removed = fresh["added"], fresh["removed"]
        result = {
            "operation_id": op_id,
            "instance_id": instance_id,
            "instance_identity": identity,
            "policy_revision": int(new_state["policy_revision"]),
            "route_version": int(new_state["route_version"]),
            "added": add,
            "removed": removed,
            "public_binding": new_binding,
            "http_share_scopes": list(policy.httpShareScopes),
            "verified": verified,
            "gateway": gateway_result if isinstance(gateway_result, dict) else None,
            "idempotent": False,
            "changed": True,
        }
        try:
            update_operation(
                registry,
                op_id,
                stage="verified" if verified else "applied_unverified",
                status="succeeded",
                result=result,
            )
        except Exception as exc:  # noqa: BLE001 — 授权与网关已核实，但操作日志写入失败
            forced = _force_update_operation(
                registry,
                op_id,
                stage="verified" if verified else "applied_unverified",
                status="succeeded",
                result=result,
                error=None,
            )
            if not forced:
                # 无法记录终态：视图必须显式提示存在未完成操作/可能公开，避免假成功。
                _mark_apply_unknown(workspace_ctx, f"操作日志持久化失败：{exc}")
                raise VisibilityBlockedError(
                    f"授权与网关已生效，但操作日志持久化失败（可能仍公开）：{exc}"
                ) from exc
        if public_changed and new_binding is not None:
            with contextlib.suppress(Exception):
                reserve_resource(
                    registry,
                    port=int(new_binding["listen_port"]),
                    address_family=new_binding["address_family"],
                    listen_host=new_binding["listen_host"],
                    instance_id=instance_id,
                    instance_identity=identity,
                    purpose="public",
                    reason=f"active public grant ({op_id})",
                    workspace_id=state["workspace_id"],
                )
        with contextlib.suppress(Exception):
            summary = _change_summary(removed, add)
            registry.add_event(instance_id, "visibility", f"可见范围已更新：{summary}")
        return result
    except VisibilityPolicyError as exc:
        op = get_operation(registry, op_id)
        if op is not None and op["status"] in ("pending", "running"):
            code = getattr(exc, "code", None) or "rejected"
            _force_update_operation(
                registry,
                op_id,
                stage="rejected" if code != "gateway_error" else "apply_failed",
                status="rejected"
                if isinstance(exc, (VisibilityConflictError, VisibilityBlockedError))
                else "failed",
                error={"code": code, "message": str(exc)},
            )
        raise
    except Exception as exc:  # noqa: BLE001 — 任何未预期异常不得留下 running/verifying 操作
        try:
            op = get_operation(registry, op_id)
        except Exception:  # noqa: BLE001
            op = None
        if op is not None and op["status"] in ("pending", "running"):
            _force_update_operation(
                registry,
                op_id,
                stage="internal_error",
                status="failed",
                error={"code": "internal_error", "message": str(exc)},
            )
        raise


def _change_summary(removed: list[dict[str, Any]], added: list[dict[str, Any]]) -> str:
    def _fmt(items: list[dict[str, Any]], prefix: str) -> list[str]:
        out = []
        for item in items:
            if item.get("kind") == "private":
                out.append(f"{prefix}私网 {item['scope']}")
            elif item.get("kind") == "lan_network":
                out.append(f"{prefix}LAN 网段 {item.get('network') or item.get('scope')}")
            elif item.get("kind") == "http_share":
                out.append(f"{prefix}HTTP 分享 {item.get('scope')}")
            else:
                out.append(
                    f"{prefix}公网 {item.get('mode')}@{item.get('listen_host')}:{item.get('listen_port')}"
                )
        return out

    parts = _fmt(removed, "-") + _fmt(added, "+")
    return "、".join(parts) if parts else "无变化"


def revoke_public_visibility(
    registry: Any,
    instance_id: str,
    *,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    confirmed: bool = False,
    expected_revision: int | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """撤回实例公网授权（保留私网集合），返回应用结果。"""
    state = get_instance_state(registry, instance_id)
    if not state:
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
    # M11：包装器预览与提交必须使用同一份锁内/磁盘最新授权快照，避免调用方
    # 传入的旧缓存导致预览与 apply 锁内复核各自读到不同配置。
    workspace = _workspace_from_context(gateway=gateway, registry=registry)
    cfg = config
    if workspace is not None and getattr(workspace, "config_path", None) is not None:
        cfg_path = Path(workspace.config_path)
        if cfg_path.is_file():
            from local_webpage_access.config_edit import load_visibility_config_snapshot

            cfg, _raw_digest = load_visibility_config_snapshot(workspace)
    target = InstanceVisibilityPolicy(
        private=list(state.get("private_scope") or []),
        httpShareScopes=list(state.get("http_share_scopes") or []),
        public=None,
    )
    preview = preview_instance_policy(
        registry,
        instance_id,
        target,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        gateway=gateway,
    )
    return apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview["confirmation_digest"],
        expected_revision=expected_revision,
        confirmed=confirmed,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        operation_id=operation_id,
    )


def publish_public_visibility(
    registry: Any,
    instance_id: str,
    *,
    mode: str,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    private: list[str] | None = None,
    lan_networks: list[str] | None = None,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    confirmed: bool = False,
    expected_revision: int | None = None,
    operation_id: str | None = None,
    preview_digest: str | None = None,
) -> dict[str, Any]:
    """为实例增加/切换公网授权（显式 direct/loopback + 监听元组 + 两步预览确认）。"""
    workspace = _workspace_from_context(gateway=gateway, registry=registry)
    cfg = config
    if workspace is not None and getattr(workspace, "config_path", None) is not None:
        from local_webpage_access.config_edit import load_visibility_config_snapshot

        cfg, _raw_digest = load_visibility_config_snapshot(workspace)
    from local_webpage_access.visibility_publish import (
        outlet_capability,
        preflight_public_checks,
    )

    capability = outlet_capability(cfg, gateway=gateway)
    if not capability["ready"]:
        raise VisibilityBlockedError(
            "当前网关不具备公网出口能力：" + "；".join(capability["reasons"])
        )
    if workspace is not None and hasattr(workspace, "app_manifest_path"):
        failing = [
            item
            for item in preflight_public_checks(workspace, instance_id, protocol="http", mode=mode)
            if item.get("status") == "fail"
        ]
        if failing:
            raise VisibilityBlockedError(
                "公开前检查未通过，拒绝发布："
                + "；".join(f"{item.get('name')}: {item.get('message')}" for item in failing)
            )
    visibility = getattr(cfg, "visibility", None)
    if visibility is None or not bool(getattr(getattr(visibility, "outlet", None), "enabled", False)):
        raise VisibilityBlockedError("工作区公网出口未激活，拒绝公开实例")
    if not preview_digest:
        raise _error(
            "公开申请缺少预览确认摘要，请先预览并携带 confirmation_digest",
            code=VisibilityServiceCode.MISSING_CONFIRMATION,
        )
    state = get_instance_state(registry, instance_id)
    if not state:
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    target = InstanceVisibilityPolicy(
        private=target_private,
        httpShareScopes=[
            scope
            for scope in ("lan", "tailscale")
            if scope in list(state.get("http_share_scopes") or [])
            and scope in target_private
        ],
        public=PublicGrant(mode=mode, protocol="http"),
        **({"lanNetworks": list(lan_networks)} if lan_networks is not None else {}),
    )
    binding = {
        "address_family": address_family,
        "listen_host": listen_host,
        "listen_port": listen_port,
    }
    preview = preview_instance_policy(
        registry,
        instance_id,
        target,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        public_binding=binding,
        gateway=gateway,
    )
    if preview["confirmation_digest"] != preview_digest:
        raise _error(
            "预览已过期或确认摘要与当前实例/策略不一致，请重新预览",
            code=VisibilityServiceCode.STALE_PREVIEW,
        )
    return apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview_digest,
        expected_revision=expected_revision,
        confirmed=confirmed,
        public_binding=binding,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        operation_id=operation_id,
    )


# ---- update / source-change guards (W02.03) ---------------------------------


def precheck_update_visibility(
    registry: Any,
    instance_id: str,
    new_source_identity: str | None,
    *,
    source_change_confirmed: bool = False,
    continue_public_confirmed: bool = False,
    workspace: Any = None,
    config: Any = None,
    gateway: Any = None,
) -> dict[str, Any]:
    """原地更新/换源前检查：公开实例换源须分别确认换源与继续公开。"""
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return {"public": False, "source_changed": False, "binding": None}
    stored_source = state.get("source_identity")
    # 来源身份缺失/变化都视为来源变化：首次确认前不得视为“安全继承”。
    source_changed = bool(
        new_source_identity is not None
        and (stored_source is None or new_source_identity != stored_source)
    )
    if state.get("public_mode") is None:
        return {"public": False, "source_changed": source_changed, "binding": None}
    if not stored_source:
        # 缺少来源身份的公开实例 fail-closed：先暂停公网并登记复核，拒绝直接更新。
        suspend_public_for_review(
            registry,
            instance_id,
            reason="source_identity_missing",
            workspace=workspace,
            config=config,
            gateway=gateway,
        )
        raise _error(
            "公开实例缺少来源身份，已暂停公网入口并要求复核",
            code=VisibilityServiceCode.REVIEW_REQUIRED,
        )
    if not new_source_identity:
        raise _error(
            "公开实例更新缺少可核实的来源身份，拒绝视为同源更新",
            code=VisibilityServiceCode.SOURCE_CHANGE_CONFIRM,
        )
    binding = _current_public_binding(registry, instance_id, state["identity"])
    if binding is None:
        raise _error(
            "实例处于公开状态但缺少有效授权绑定，须先撤回/复核再更新",
            code="public_binding_missing",
        )
    if source_changed:
        if not source_change_confirmed:
            raise _error(
                "公开实例换源需要显式确认来源变更（allow-source-change）",
                code=VisibilityServiceCode.SOURCE_CHANGE_CONFIRM,
            )
        if not continue_public_confirmed:
            raise _error(
                "公开实例换源后继续公开需要单独确认（confirm_continue_public）",
                code=VisibilityServiceCode.CONTINUE_PUBLIC_CONFIRM,
            )
    else:
        with contextlib.suppress(Exception):
            registry.add_event(
                instance_id,
                "visibility",
                "实例处于公开状态：本次更新仅替换内容，不改变公开授权与端口绑定，待核对生效路由",
            )
    return {"public": True, "source_changed": source_changed, "binding": binding}


def complete_instance_review(
    registry: Any,
    instance_id: str,
    *,
    reviewed_by: str,
    note: str = "",
    source_identity: str | None = None,
) -> dict[str, Any]:
    """W09-C15：完成实例复核，清除 review_required 标记并收口待复核操作。

    复核人必填并写入操作审计；若同时提供可核实的来源身份，则补写 source_identity。
    完成后该实例才允许重新发起公网发布预览/应用。
    """
    reviewer = str(reviewed_by or "").strip()
    if not reviewer:
        raise VisibilityPolicyError("完成复核必须提供复核人（reviewed_by）")
    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") not in ACTIVE_STATES:
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    if source_identity is not None and state.get("source_identity") not in (
        None,
        source_identity,
    ):
        raise VisibilityConflictError("实例来源身份与记录不一致，拒绝覆盖")
    was_review_required = state.get("operation_stage") == "review_required"
    now = now_iso()
    with registry.txn() as tx:
        if source_identity is not None:
            tx.execute(
                "UPDATE visibility_identities SET source_identity = ?, updated_at = ? "
                "WHERE instance_id = ?",
                (source_identity, now, instance_id),
            )
        tx.execute(
            "UPDATE visibility_identities SET operation_stage = 'stable', updated_at = ? "
            "WHERE instance_id = ?",
            (now, instance_id),
        )
    from local_webpage_access.visibility_store import list_operations

    operations = list_operations(registry, instance_id=instance_id, limit=200)
    pending_reviews = [
        op
        for op in operations
        if op.get("kind") == "visibility.review"
        and op.get("status") in ("pending", "running")
    ]
    closed_ops: list[str] = []
    result_payload = {
        "event": "manual_review_completed",
        "reviewed_by": reviewer,
        "note": str(note or ""),
        "reviewed_at": now,
    }
    for op in pending_reviews:
        update_operation(
            registry,
            str(op["operation_id"]),
            stage="reviewed",
            status="succeeded",
            result=result_payload,
        )
        closed_ops.append(str(op["operation_id"]))
    if not closed_ops:
        op_id = f"review-complete-{instance_id}-{uuid.uuid4().hex[:8]}"
        create_operation(
            registry,
            operation_id=op_id,
            kind="visibility.review",
            payload={
                "event": "manual_review_completed",
                "instance_id": instance_id,
                "instance_identity": state["identity"],
                **result_payload,
            },
            workspace_id=state.get("workspace_id"),
            instance_id=instance_id,
            instance_identity=state["identity"],
            stage="reviewed",
            status="succeeded",
        )
        closed_ops.append(op_id)
    return {
        "instance_id": instance_id,
        "review_required": False,
        "was_review_required": was_review_required,
        "operation_stage": "stable",
        "reviewed_by": reviewer,
        "note": str(note or ""),
        "reviewed_at": now,
        "operation_ids": closed_ops,
    }


def record_update_source_identity(
    registry: Any, instance_id: str, source_identity: str | None
) -> None:
    if not source_identity:
        return
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return
    if state.get("source_identity") == source_identity:
        return
    with registry.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET source_identity = ?, updated_at = ? "
            "WHERE instance_id = ? AND identity = ?",
            (source_identity, now_iso(), instance_id, state["identity"]),
        )


# ---- restore / clone / rollback (W02.05) ------------------------------------


def create_restored_authorization_context(
    registry: Any,
    instance_id: str,
    *,
    source_identity: str | None = None,
    snapshot: dict[str, Any] | None = None,
    default_private: list[str] | None = None,
    workspace_id: str | None = None,
    host_identity: str | None = None,
    stored_host_identity: str | None = None,
    source_instance_id: str | None = None,
) -> dict[str, Any]:
    """克隆/重导/跨机/备份恢复：生成新身份与新授权上下文，绝不复活旧公开授权。"""
    snapshot = snapshot or {}
    snapshot_public = bool(
        snapshot.get("public")
        or snapshot.get("public_mode")
        or snapshot.get("public_grants")
        or snapshot.get("publicGrant")
    )
    host_mismatch = bool(
        host_identity is not None
        and stored_host_identity is not None
        and host_identity != stored_host_identity
    ) or (host_identity is not None and stored_host_identity is None)
    workspace_id = workspace_id or registry.get_or_create_workspace_id()
    state = ensure_instance_identity(
        registry,
        instance_id,
        workspace_id=workspace_id,
        source_identity=source_identity,
        default_private=list(default_private or []),
        force_new=True,
        private_source="restored",
    )
    review_required = snapshot_public or host_mismatch
    op_id: str | None = None
    if review_required:
        op_id = f"restore-review-{instance_id}-{state['identity'][:8]}-{uuid.uuid4().hex[:6]}"
        create_operation(
            registry,
            operation_id=op_id,
            kind="visibility.review",
            payload={
                "event": "restore",
                "instance_id": instance_id,
                "instance_identity": state["identity"],
                "source_instance_id": source_instance_id,
                "snapshot_public_discarded": snapshot_public,
                "host_mismatch": host_mismatch,
            },
            workspace_id=workspace_id,
            instance_id=instance_id,
            instance_identity=state["identity"],
            stage="awaiting_review",
            status="pending",
        )
        with registry.txn() as tx:
            tx.execute(
                "UPDATE visibility_identities SET operation_stage = 'review_required', updated_at = ? "
                "WHERE instance_id = ?",
                (now_iso(), instance_id),
            )
            state = get_instance_state(registry, instance_id) or state
    return {
        "state": state,
        "instance_identity": state["identity"],
        "ignored_public": snapshot_public,
        "host_mismatch": host_mismatch,
        "review_required": review_required,
        "operation_id": op_id,
    }


# ---- async callback / lock helpers (W02.06) ---------------------------------


def complete_visibility_callback(
    registry: Any,
    operation_id: str,
    *,
    expected_revision: int,
    expected_route_version: int,
    verified: bool = True,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """异步回调：按操作 ID、实例身份、版本和在途状态条件收口。

    - 已完成/已拒绝等终态操作的重复回调只读返回原结果，不修改任何记录；
    - 实例删除重建（身份变化）、版本变化、乱序回调拒绝覆盖，且条件更新不能
      改动新实例记录。
    """
    from local_webpage_access.visibility_store import complete_operation_callback

    op, conflict = complete_operation_callback(
        registry,
        operation_id,
        expected_revision=expected_revision,
        expected_route_version=expected_route_version,
        verified=verified,
        result=result,
        error=error,
    )
    if conflict is not None:
        raise VisibilityConflictError(conflict)
    return op


def os_open_lock(lock_path: Path) -> int:
    import os

    return os.open(str(lock_path), os.O_CREAT | os.O_RDWR)


__all__ = [
    "VisibilityServiceCode",
    "apply_policy_change",
    "complete_visibility_callback",
    "create_restored_authorization_context",
    "detect_package_visibility_claims",
    "initialize_import_visibility",
    "operation_locked",
    "precheck_update_visibility",
    "preview_instance_policy",
    "publish_public_visibility",
    "complete_instance_review",
    "record_update_source_identity",
    "resolve_initial_visibility",
    "revoke_public_visibility",
    "suspend_public_for_review",
    "verify_workspace_host",
    "visibility_operation_lock",
]
