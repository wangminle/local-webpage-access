"""Caddy 网关后台服务（IMP-010 / DEV-041）。

镜像 :mod:`manager_service` 的服务层模式，但 Caddy 通过原生
``caddy start --pidfile`` 自守护，故本模块不 spawn 子进程，而是委托
:class:`~local_webpage_access.static_gateway.StaticGateway` 的 ``caddy_start`` /
``caddy_stop`` 管理 master 生命周期，并用 ``run/gateway.json`` 记录服务态
（与 :mod:`manager_service` 的 ``manager.json`` 对称）。

* ``lwa gateway on``     —— 启动 Caddy master 并写服务态；
* ``lwa gateway off``    —— 停止 Caddy master；
* ``lwa gateway status`` —— 查询运行态。

仅在 ``staticGateway=caddy`` 且 Caddy 可用时有效；其他后端是空操作或报错。
:func:`maybe_start_gateway` 在 ``lwa init`` / ``lwa manager on`` 联动调用，
失败只记日志不阻断（可降级 builtin 静态服务）。

"运行中" 的判定以 Caddy admin API（``127.0.0.1:<admin-port>``，按工作区分配，
未分配回退 legacy :2019）是否在线为准——这是
master 真实存活的可信信号；``run/caddy.pid`` 仅作 pid 记录，可能因崩溃残留
（由 :meth:`StaticGateway._clear_stale_caddy_pid` 清理，BUG-070）。
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import socket
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Iterator

from local_webpage_access.config import Config
from local_webpage_access.errors import GatewayError, LifecycleError
from local_webpage_access.visibility_policy import VisibilityBlockedError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.paths import Workspace
from local_webpage_access.ports import lan_entry_port
from local_webpage_access.registry import Registry
from local_webpage_access.service_failures import (
    FAILURE_ROUTE_VERIFY,
    PERMANENT_RECOVERY_CATEGORIES,
    LastStartError,
    classify_start_failure,
    clear_start_failures,
    has_start_failures,
    parse_consecutive_failures,
    parse_last_start_error,
    record_start_failure,
    start_failure_guidance,
)
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.version_requirements import MIN_CADDY_VERSION

log = get_logger("gateway")

STATE_FILENAME = "gateway.json"
START_LOCK_FILENAME = "gateway-start.lock"
GATEWAY_START_LOCK_TIMEOUT = 5.0
# BUG-175：启动锁陈旧回收阈值——持锁进程被 SIGKILL 后锁文件残留，超过该秒数或
# holder pid 已死即回收，避免网关从此无法启动只能人工删文件（对齐 manager_start_lock）。
# 评审-组4：GATEWAY_START_LOCK_STALE_SECONDS 从未使用（flock 随进程死亡由内核释放），已删

# Caddy admin API legacy 端口（reload/stop 走 IPv4 loopback，BUG-068 显式 127.0.0.1）。
# BUG-783：各工作区 admin 端口按 admin_port.py 运行时分配（登记 run/admin-port），
# 本常量仅作未分配工作区的回退，与 LEGACY_ADMIN_PORT 同值。
ADMIN_PORT = 2019
ENTRY_PORT_DEFAULT = 8080

# P05.04：受监管 Caddy 的有界恢复参数（可由测试/调用方覆盖）。
GATEWAY_RECOVERY_MAX_ATTEMPTS = 5
GATEWAY_RECOVERY_BASE_DELAY_SECONDS = 1.0
GATEWAY_RECOVERY_MAX_DELAY_SECONDS = 60.0


def _admin_port(workspace: Workspace) -> int:
    """本工作区 Caddy admin 实际端口（未分配回退 legacy :2019）。"""
    from local_webpage_access.admin_port import read_admin_port

    return read_admin_port(workspace) or ADMIN_PORT


@dataclass
class GatewayState:
    """Caddy 网关后台服务态。

    IMP-064：``enabled`` 仅表用户意图；启动失败写 ``last_start_error`` /
    ``consecutive_start_failures`` 观测字段，不改 ``enabled``。
    """

    enabled: bool = False
    pid: int | None = None
    started_at: str | None = None
    # staticGatewayPort：别名统一入口端口；无别名时该端口不被占用，故可为 None。
    port: int | None = ENTRY_PORT_DEFAULT
    admin_port: int = ADMIN_PORT
    last_start_error: LastStartError | None = None
    consecutive_start_failures: int = 0
    bind_version: str | None = None
    bind_revision: str | None = None
    # P05.04：故障分类与受监管恢复观测（不改变用户 enabled 意图）。
    last_failure_category: str | None = None
    recovery_attempts: int = 0
    recovery_next_retry_at: str | None = None
    recovery_stopped_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def state_path(workspace: Workspace) -> Path:
    return workspace.run / STATE_FILENAME


def start_lock_path(workspace: Workspace) -> Path:
    return workspace.run / START_LOCK_FILENAME


def read_state(workspace: Workspace) -> GatewayState | None:
    path = state_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        port = data.get("port")
        return GatewayState(
            enabled=bool(data.get("enabled", False)),
            pid=int(data["pid"]) if data.get("pid") is not None else None,
            started_at=data.get("started_at"),
            port=int(port) if port is not None else None,
            admin_port=int(data.get("admin_port", ADMIN_PORT)),
            # IMP-064.01：旧文件缺字段读默认值，不做 schema 迁移
            last_start_error=parse_last_start_error(data),
            consecutive_start_failures=parse_consecutive_failures(data),
            bind_version=str(data["bind_version"]) if data.get("bind_version") else None,
            bind_revision=str(data["bind_revision"]) if data.get("bind_revision") else None,
            last_failure_category=(
                str(data["last_failure_category"])
                if isinstance(data.get("last_failure_category"), str)
                and data.get("last_failure_category")
                else None
            ),
            recovery_attempts=(
                int(data["recovery_attempts"])
                if isinstance(data.get("recovery_attempts"), int)
                and not isinstance(data.get("recovery_attempts"), bool)
                and data.get("recovery_attempts") > 0
                else 0
            ),
            recovery_next_retry_at=(
                str(data["recovery_next_retry_at"])
                if isinstance(data.get("recovery_next_retry_at"), str)
                and data.get("recovery_next_retry_at")
                else None
            ),
            recovery_stopped_reason=(
                str(data["recovery_stopped_reason"])
                if isinstance(data.get("recovery_stopped_reason"), str)
                and data.get("recovery_stopped_reason")
                else None
            ),
        )
    except (TypeError, ValueError):
        return None


def _gateway_bind_version() -> str:
    from local_webpage_access.version_info import bind_process_version

    return bind_process_version()


def _gateway_bind_revision() -> str | None:
    from local_webpage_access.version_info import bind_process_revision

    return bind_process_revision()


def write_state(workspace: Workspace, state: GatewayState) -> None:
    from local_webpage_access.version_info import fill_missing_bind_version

    path = state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    from local_webpage_access.atomic_io import atomic_write_text

    payload = fill_missing_bind_version(state, path)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _read_caddy_pid(gateway: StaticGateway) -> int | None:
    """读取 ``run/caddy.pid``（``caddy start --pidfile`` 写入）；缺失/非法返回 None。"""
    path = gateway.caddy_pid_path()
    if not path.is_file():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (ValueError, OSError):
        return None


def _require_caddy_backend(gateway: StaticGateway, config: Config) -> None:
    """``lwa gateway on`` 前置：backend 必须解析为 caddy，否则无意义。"""
    try:
        backend = gateway.detect_backend()
    except GatewayError as exc:
        # 缺 Caddy 等后端阻断须走启动失败契约；否则前台监管会因未捕获异常退出，
        # 被系统服务反复拉起，而不是按“依赖缺失”停止重试。
        raise LifecycleError(str(exc)) from exc
    if backend != "caddy":
        if config.staticGateway == "caddy":
            raise LifecycleError(
                f"未找到 caddy 可执行文件，网关服务无法启动；请安装 Caddy ≥ {MIN_CADDY_VERSION}"
            )
        raise LifecycleError(
            "staticGateway 非 caddy，网关服务不适用；"
            f"请在 local-web.yml 设置 staticGateway: caddy 并安装 Caddy ≥ {MIN_CADDY_VERSION}",
        )


def is_gateway_running(workspace: Workspace, config: Config) -> bool:
    """Caddy master 是否在线（本工作区 admin API 可达；BUG-783 按工作区分配端口）。

    以 admin 探测为准而非 pid 文件：master 崩溃后 pid 文件会残留并指向已死
    进程，单看 pid 会误判（BUG-070）。backend 非 caddy 时恒为 False。
    """
    gateway = StaticGateway(workspace, config)
    try:
        if gateway.detect_backend() != "caddy":
            return False
    except GatewayError:
        # 可执行文件缺失只说明无法再次启动；已在运行的 master 仍以 admin 与归属为准。
        pass
    if not gateway._admin_alive():
        return False
    owner = gateway.inspect_caddy_owner()
    return bool(owner.get("owner") == "lwa_service_user" and owner.get("workspace_match"))


# CHK-280 / BUG-615：启动锁可重入状态。RLock 必须跨整个
# yield 临界区持有：不同线程先在进程内排队，当前持有者才能进入
# finally 释放 flock；同线程重入（如 start_gateway 持锁时 reload 自愈链
# 内再调 ensure_caddy_running）由 RLock + 线程本地 depth 跳过二次 flock。
_gateway_start_thread_lock = threading.RLock()
_gateway_start_state = threading.local()


@contextlib.contextmanager
def gateway_start_lock(
    workspace: Workspace, *, timeout: float | None = None
) -> Iterator[None]:
    """串行化 ``lwa gateway on`` 与所有 ``caddy start`` 路径，避免并发双 master。

    CHK-280 根因修复：daemon 自愈的 :meth:`StaticGateway.ensure_caddy_running`
    此前不持本锁，update 重启窗口内与网关监督器的 ``caddy start`` 并发双跑，
    Caddy SO_REUSEPORT 双 master 共享 pidfile。现在 ensure / stop_internal /
    start_gateway 全部经本锁串行化。

    同线程可重入（flock 由最外层持有者统一获取/释放）；跨线程/跨进程靠 flock
    互斥，等待 ``timeout``（默认 :data:`GATEWAY_START_LOCK_TIMEOUT`，调用时
    读取以便测试注入）后抛 :class:`LifecycleError`。回收陈旧启动锁（BUG-175）。
    """
    if timeout is None:
        timeout = GATEWAY_START_LOCK_TIMEOUT
    path = start_lock_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd: int | None = None
    deadline = time.monotonic() + timeout
    remaining = max(0.0, deadline - time.monotonic())
    if not _gateway_start_thread_lock.acquire(timeout=remaining):
        raise LifecycleError("网关启动锁被占用，稍后重试")
    try:
        depth = int(getattr(_gateway_start_state, "depth", 0))
        if depth:
            _gateway_start_state.depth = depth + 1
        else:
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                ensure_lockable(fd)
                while True:
                    try:
                        try_acquire_exclusive(fd)
                        write_lock_payload(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode())
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise LifecycleError("网关启动锁被占用，稍后重试") from None
                        time.sleep(0.05)
            except BaseException:
                os.close(fd)
                fd = None
                raise
            _gateway_start_state.depth = 1
        try:
            yield
        finally:
            if depth:
                _gateway_start_state.depth = depth
            else:
                _gateway_start_state.depth = 0
                if fd is not None:
                    release_exclusive(fd)
                    with contextlib.suppress(OSError):
                        os.close(fd)
    finally:
        _gateway_start_thread_lock.release()


def _restore_stopped_builtin(
    workspace: Workspace,
    registry: Registry | None,
    gateway: StaticGateway,
    stopped_iids: list[str],
) -> None:
    """Caddy 启动失败时把 start 前停掉的 builtin 静态服务尽力拉回（BUG-517/523）。

    ``stop_all_builtin`` 返回的 iid 含两类：正常追踪实例与 pid-less 孤儿。孤儿
    （iid 形如 ``pid-<n>`` 或 manifest/registry 无记录）无法可靠恢复，跳过。
    必须调用 ``_start_builtin`` 而非 ``enable``：后者按 ``detect_backend()``
    分支，caddy 二进制仍在时只 reload、不会拉起 http.server（BUG-523）。
    best-effort：任何失败都不掩盖原始 caddy 启动异常。
    """
    for iid in stopped_iids:
        if iid.startswith("pid-"):
            continue
        try:
            from local_webpage_access.models import InstanceManifest

            host_port: int | None = None
            spa_fallback = False
            path = workspace.app_manifest_path(iid)
            if path.is_file():
                try:
                    m = InstanceManifest.load(path)
                    if m.static is not None and m.static.hostPort is not None:
                        host_port = int(m.static.hostPort)
                    spa_fallback = bool(m.entry.build)
                except Exception:  # noqa: BLE001
                    host_port = None
            if host_port is None and registry is not None:
                row = registry.get_static_site(iid)
                if row is not None and row.get("host_port") is not None:
                    host_port = int(row["host_port"])
            if host_port is None:
                log.warning("无法恢复 builtin 静态服务 %s：缺少 hostPort", iid)
                continue
            public = workspace.app_public(iid)
            if not public.is_dir():
                alt = workspace.app_current(iid) / "public"
                public = alt if alt.is_dir() else public
            # BUG-523：不可调 enable()。此时 config.staticGateway 仍是 caddy，
            # detect_backend() 只要 PATH 里有 caddy 就走 Caddy 分支（写站点片段
            # + reload_all → 再次 caddy start），不会拉起 http.server。对照
            # gateway_switch._rollback 的 builtin 恢复，直接启动内置进程。
            if spa_fallback:
                gateway._start_builtin(iid, host_port, public, spa_fallback=True)
            else:
                gateway._start_builtin(iid, host_port, public)
            log.info("已恢复 builtin 静态服务 %s（port=%d）", iid, host_port)
        except Exception as exc:  # noqa: BLE001
            log.warning("恢复 builtin 静态服务 %s 失败（忽略）：%s", iid, exc)


def _tls_probe_name_covered(host: str, names: tuple[str, ...] | list[str]) -> bool:
    raw_host = str(host or "").strip().strip("[]").lower()
    if not raw_host:
        return False
    candidates = [str(item).strip().strip("[]").lower() for item in (names or []) if str(item).strip()]
    if not candidates:
        return True
    try:
        import ipaddress

        host_ip = ipaddress.ip_address(raw_host.split("%", 1)[0])
        for name in candidates:
            with __import__("contextlib").suppress(ValueError):
                if ipaddress.ip_address(name.split("%", 1)[0]) == host_ip:
                    return True
        return False
    except ValueError:
        pass
    for name in candidates:
        if name == raw_host:
            return True
        if name.startswith("*.") and raw_host.count(".") >= name.count(".") and raw_host.endswith(name[1:]):
            return True
    return False


def _tls_url_host(host: str) -> str:
    value = str(host or "").strip().strip("[]")
    if value in ("", "0.0.0.0"):
        return "127.0.0.1"
    if value == "::":
        return "[::1]"
    return f"[{value}]" if ":" in value else value


def verify_tls_entries_report(
    workspace,
    config,
    *,
    attempts: int = 5,
    timeout: float = 5.0,
    retry_delay: float = 1.0,
    include_local_management: bool = True,
) -> dict:
    """W08-B06：按实际路由清单分别核实管理面/应用 HTTPS 入口。

    返回 ``{"enabled", "management": {...}, "application": {...}, "errors"}``：
    * internal TLS 先用路由清单推导真实协议/地址/端口与证书名称（tls_names）；
    * ``management.scope=local`` 不生成远程管理路由，因此不探测固定 9443，只检查
      本地管理后端（127.0.0.1:managerPort，HTTP）；
    * 未生成远程 HTTPS 管理入口或应用 HTTPS 入口时对应分组为 skipped；
    * 旧工作区（无 visibility 模型）保持原有 9443 + 别名探测语义不变。
    """
    from local_webpage_access.config import tls_enabled

    def _empty_report() -> dict:
        return {
            "enabled": False,
            "legacy": True,
            "management": {
                "status": "skipped",
                "detail": "",
                "targets": [],
                "errors": [],
            },
            "application": {
                "status": "skipped",
                "detail": "",
                "targets": [],
                "errors": [],
            },
            "localManagement": {
                "status": "skipped",
                "detail": "",
                "targets": [],
                "errors": [],
            },
            "errors": [],
            "warnings": [],
        }

    report = _empty_report()
    if not tls_enabled(config):
        report["management"]["detail"] = "gatewayTls=off"
        report["application"]["detail"] = "gatewayTls=off"
        return report
    import ssl
    import time as time_mod
    import urllib.error

    from local_webpage_access.probe import urlopen_direct
    from local_webpage_access.static_gateway import (
        caddy_root_cert_path,
        make_https_ssl_context,
    )
    from local_webpage_access.visibility_runtime import uses_visibility_model

    report["enabled"] = True
    new_model = uses_visibility_model(config)
    report["legacy"] = not new_model

    targets: list[dict] = []
    if not new_model:
        targets.append(
            {
                "category": "management",
                "label": f"管理面入口 https://127.0.0.1:{config.managerTlsPort}/",
                "url": f"https://127.0.0.1:{config.managerTlsPort}/api/health",
                "kind": "https",
                "host": "127.0.0.1",
            }
        )
        alias_confs = sorted(workspace.static_aliases.glob("*.conf"))
        if alias_confs:
            first_alias = alias_confs[0].stem
            targets.append(
                {
                    "category": "application",
                    "label": f"别名入口 https://127.0.0.1:{config.gatewayTlsPort}/{first_alias}/",
                    "url": f"https://127.0.0.1:{config.gatewayTlsPort}/{first_alias}/",
                    "kind": "https",
                    "host": "127.0.0.1",
                }
            )
    else:
        from local_webpage_access.visibility_routes import load_route_manifest

        plan = None
        try:
            plan = load_route_manifest(workspace)
        except Exception:  # noqa: BLE001
            plan = None
        routes = list(plan.routes) if plan is not None else []
        management_routes = [route for route in routes if route.scope == "management"]
        # 管理面：只检查实际生成的远程 HTTPS 管理路由。
        for route in management_routes:
            host = str(route.listen_host or "")
            label_base = f"管理面入口 ({route.access_mode}) {host}:{route.listen_port}"
            if str(route.protocol).lower() != "https":
                report["management"]["errors"].append(
                    f"{label_base} 协议不是 HTTPS（实际 {route.protocol}）"
                )
                continue
            if not host or int(route.listen_port) <= 0:
                report["management"]["errors"].append(f"{label_base} 缺少有效地址/端口")
                continue
            names = tuple(route.tls_names or route.hosts or (host,))
            if not _tls_probe_name_covered(host, names):
                report["management"]["errors"].append(
                    f"{label_base} 证书名称未覆盖入口地址（{', '.join(names)}）"
                )
                continue
            url_host = _tls_url_host(host)
            targets.append(
                {
                    "category": "management",
                    "label": f"{label_base} {route.protocol}://{url_host}:{route.listen_port}/",
                    "url": f"https://{url_host}:{route.listen_port}/api/health",
                    "kind": "https",
                    "host": host,
                    "tailscale_ipv6": bool(
                        route.scope == "management"
                        and route.access_mode == "tailscale"
                        and ":" in host
                    ),
                }
            )
        if not management_routes and report["management"]["errors"]:
            pass
        elif not management_routes:
            visibility = getattr(config, "visibility", None)
            mgmt = getattr(visibility, "management", None)
            scope = str(getattr(mgmt, "scope", "local") or "local")
            if scope == "local":
                # 本地管理：不探测远程 HTTPS 管理入口，只检查本地已存在的管理后端。
                backend_host = "127.0.0.1"
                backend_port = int(getattr(config, "managerPort", 17800))
                targets.append(
                    {
                        "category": "management",
                        "label": f"本地管理后端 http://{backend_host}:{backend_port}/",
                        "url": f"http://{backend_host}:{backend_port}/api/health",
                        "kind": "http",
                        "host": backend_host,
                        # W08-B06.1：本地管理后端由 manager on / doctor 负责，
                        # 不作为网关 TLS 启动门禁（避免应用 HTTPS 健康时误阻断启动）。
                        "local_management": True,
                    }
                )
                report["management"]["detail"] = (
                    f"管理范围为本地模式，不检查远程 HTTPS 管理入口；仅检查本地管理后端 {backend_host}:{backend_port}"
                )
                report["localManagement"]["detail"] = (
                    f"本地管理后端 {backend_host}:{backend_port}（独立于网关 TLS 启动门禁）"
                )
            else:
                report["management"]["detail"] = (
                    f"管理范围为 {scope}，当前路由清单未生成远程 HTTPS 管理路由，跳过管理入口检查"
                )
        # 应用 HTTPS 入口：从实际清单推导私有/公开/本地 HTTPS 路由。
        for route in sorted(
            (r for r in routes if r.scope != "management"),
            key=lambda r: (r.scope, r.listen_host, r.listen_port, r.entry_id),
        ):
            if str(route.protocol).lower() != "https":
                continue
            host = str(route.listen_host or "")
            if not host or int(route.listen_port) <= 0:
                report["application"]["errors"].append(
                    f"应用入口 {route.entry_id} 缺少有效地址/端口"
                )
                continue
            names = tuple(route.tls_names or route.hosts or (host,))
            if not _tls_probe_name_covered(host, names):
                report["application"]["errors"].append(
                    f"应用入口 {route.entry_id} ({host}:{route.listen_port}) "
                    f"证书名称未覆盖入口地址（{', '.join(names)}）"
                )
                continue
            url_host = _tls_url_host(host)
            aliases = tuple(route.aliases or ())
            if aliases:
                path = f"/{aliases[0]}/"
            elif route.path_prefix and str(route.path_prefix) != "/":
                path = str(route.path_prefix)
                if not path.startswith("/"):
                    path = "/" + path
                if not path.endswith("/"):
                    path += "/"
            else:
                path = "/"
            targets.append(
                {
                    "category": "application",
                    "label": f"应用 HTTPS 入口 {route.entry_id} https://{url_host}:{route.listen_port}{path}",
                    "url": f"https://{url_host}:{route.listen_port}{path}",
                    "kind": "https",
                    "host": host,
                    "scope": route.scope,
                    "instance_id": route.instance_id,
                    "tailscale_ipv6": bool(
                        route.scope in ("private", "management")
                        and route.access_mode == "tailscale"
                        and ":" in host
                    ),
                }
            )
        if not any(t.get("category") == "application" for t in targets) and not report["application"]["errors"]:
            report["application"]["detail"] = "当前路由清单未生成应用 HTTPS 入口，跳过应用入口检查"

    def _run_https(target: dict) -> tuple[str, str] | None:
        label = target["label"]
        url = target["url"]
        last_reason: object = None
        last_kind = "unreachable"
        for attempt in range(attempts):
            context = make_https_ssl_context(workspace)
            try:
                with urlopen_direct(url, timeout=timeout, ssl_context=context):
                    pass
                return None
            except urllib.error.HTTPError:
                return None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                reason = getattr(exc, "reason", exc)
                if isinstance(reason, (ssl.SSLCertVerificationError, ssl.CertificateError)):
                    if not caddy_root_cert_path(workspace).is_file():
                        last_reason = reason
                        last_kind = "certificate"
                        if attempt < attempts - 1:
                            time_mod.sleep(retry_delay)
                        continue
                    return (
                        f"{label} 证书验证失败（{reason}）——不降级明文，"
                        "请检查 run/caddy-data 证书状态后重试 `lwa gateway on`",
                        "certificate",
                    )
                if isinstance(reason, ssl.SSLError):
                    return f"{label} TLS 协议核验失败（{reason}）——不降级明文", "tls"
                if isinstance(reason, ConnectionRefusedError):
                    if last_kind != "certificate":
                        last_reason = reason
                        last_kind = "refused"
                    if attempt < attempts - 1:
                        time_mod.sleep(retry_delay)
                    continue
                is_timeout_or_net_unreach = isinstance(
                    reason, (TimeoutError, socket.timeout)
                ) or (
                    isinstance(reason, OSError)
                    and getattr(reason, "errno", None)
                    in {
                        errno.EHOSTUNREACH,
                        errno.ENETUNREACH,
                        errno.EADDRNOTAVAIL,
                        errno.ETIMEDOUT,
                    }
                )
                if not is_timeout_or_net_unreach:
                    import http.client

                    is_recoverable_conn = isinstance(
                        reason,
                        (
                            ConnectionResetError,
                            ConnectionAbortedError,
                            BrokenPipeError,
                            http.client.RemoteDisconnected,
                        ),
                    ) or (
                        isinstance(reason, OSError)
                        and getattr(reason, "errno", None)
                        in {
                            errno.ECONNRESET,
                            errno.ECONNABORTED,
                            errno.EPIPE,
                        }
                    )
                    if is_recoverable_conn:
                        # 瞬时连接重置/断开允许继续使用重试预算，但分类保持 "other"，
                        # 严禁降级为 Tailscale IPv6 超时告警。
                        if last_kind != "certificate":
                            last_reason = reason
                            last_kind = "other"
                        if attempt < attempts - 1:
                            time_mod.sleep(retry_delay)
                        continue
                    return f"{label} TLS 核验失败（{reason}）", "other"
                # 重试成功可解除启动期错误，但超时不能抹去已观测到的证书错误或拒绝。
                if last_kind == "unreachable":
                    last_reason = reason
                if attempt < attempts - 1:
                    time_mod.sleep(retry_delay)
        if last_kind == "certificate":
            return (
                f"{label} 证书验证失败（{last_reason}）——不降级明文，"
                "请检查 run/caddy-data 证书状态后重试 `lwa gateway on`",
                "certificate",
            )
        if last_kind == "other":
            return f"{label} TLS 核验失败（{last_reason}）", "other"
        return f"{label} 不可达（{last_reason}）", last_kind

    def _run_http_local(target: dict) -> str | None:
        label = target["label"]
        url = target["url"]
        last_reason: object = None
        for attempt in range(attempts):
            try:
                with urlopen_direct(url, timeout=timeout):
                    pass
                return None
            except urllib.error.HTTPError:
                return None
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_reason = getattr(exc, "reason", exc)
                if attempt < attempts - 1:
                    time_mod.sleep(retry_delay)
        return f"{label} 不可达（{last_reason}）"

    probed_entries: list[tuple[dict, dict, str | None, str]] = []
    for target in targets:
        if target.get("local_management") and not include_local_management:
            continue
        if target.get("kind") == "http":
            error = _run_http_local(target)
            error_kind = "unreachable" if error else ""
        else:
            https_result = _run_https(target)
            if https_result is None:
                error, error_kind = None, ""
            else:
                error, error_kind = https_result
        record = {
            "label": target["label"],
            "url": target["url"],
            "host": target.get("host"),
            "ok": not error,
        }
        probed_entries.append((target, record, error, error_kind))

    # 仅当同一 (category, instance_id) 组内至少存在一个健康 HTTPS 入口时，
    # 才允许将 Tailscale IPv6 自连超时/路由不可达降级为非阻断告警；
    # 唯一入口失败、连接拒绝、TLS 协议或证书错误必须保持阻断。
    healthy_https_groups = {
        (target["category"], target.get("instance_id"))
        for target, record, _error, _kind in probed_entries
        if target.get("kind") == "https" and record["ok"] is True
    }

    for target, record, error, error_kind in probed_entries:
        category = target["category"]
        if error:
            record["error"] = error
            group_key = (category, target.get("instance_id"))
            if (
                target.get("tailscale_ipv6")
                and error_kind == "unreachable"
                and group_key in healthy_https_groups
            ):
                record["advisory"] = "tailscale_ipv6_self_connect_unverified"
                report["warnings"].append(
                    f"{error}（Tailscale IPv6 本机自连不可核实，按非阻断告警处理）"
                )
                report[category].setdefault("advisories", []).append(error)
            else:
                report[category]["errors"].append(error)
                if target.get("local_management"):
                    report["localManagement"]["errors"].append(error)
        report[category]["targets"].append(record)
        if target.get("local_management"):
            report["localManagement"]["targets"].append(record)

    for category in ("management", "application"):
        section = report[category]
        if section["errors"]:
            section["status"] = "fail"
        elif section.get("advisories"):
            section["status"] = "warning"
        elif section["targets"]:
            section["status"] = "ok"
        else:
            section["status"] = "skipped"
    local_section = report["localManagement"]
    if local_section["errors"]:
        local_section["status"] = "fail"
    elif local_section["targets"]:
        local_section["status"] = "ok"
    else:
        local_section["status"] = "skipped"
    report["errors"] = list(report["management"]["errors"]) + list(
        report["application"]["errors"]
    )
    # 静态路由/证书模型错误仍属门禁；仅排除本地管理 HTTP 后端不可达。
    local_management_errors = {
        error
        for target in targets
        if target.get("local_management")
        for error in report[target["category"]]["errors"]
        if error.startswith(str(target.get("label") or ""))
    }
    report["gateErrors"] = [
        error for error in report["errors"] if error not in local_management_errors
    ]
    return report


def verify_tls_entries(
    workspace,
    config,
    *,
    attempts: int = 5,
    timeout: float = 5.0,
    retry_delay: float = 1.0,
) -> str | None:
    """W04b/W08-B06：TLS 入口证书验证（错误证书/不可达 → 错误消息；TLS 层健康返回 None）。

    ``attempts/timeout/retry_delay`` 可调：doctor 等交互场景传小值避免长阻塞
    （启动路径默认最坏 5 次 × 5s；doctor 用 2 × 2s）。

    仅 gatewayTls=internal 时执行，验证走完整证书链（internal CA 根证书 +
    系统 CA）——「能连上但证书错」立即失败，这是与静默回退的本质区别。

    BUG-711：启动顺序是 gateway → manager → daemon——本验证运行时 manager
    很可能尚未启动，Caddy 反代会回 502。**任何经完整 TLS 握手收到的 HTTP
    响应（含 502/503）都证明 TLS 终止层工作正常**，按成功处理；只有连接层
    失败（Caddy 未就绪，短暂重试）与证书校验失败（立即）才报错。
    manager 自身健康由 doctor / manager on 的 wait_for_health 负责。

    BUG-716/W08-B06：旧工作区保持管理面 9443 + 别名入口探测；新模型按实际
    路由清单中的管理面/应用 HTTPS 入口（协议/地址/端口/证书名称）分别核实。
    """
    report = verify_tls_entries_report(
        workspace,
        config,
        attempts=attempts,
        timeout=timeout,
        retry_delay=retry_delay,
        include_local_management=False,
    )
    if not report.get("enabled"):
        return None
    errors = report.get("gateErrors")
    if errors is None:
        errors = report.get("errors") or []
    if errors:
        return "; ".join(str(item) for item in errors)
    return None


def start_gateway(
    workspace: Workspace,
    config: Config,
    *,
    registry: Registry | None = None,
    source: str = "manual",
) -> int:
    """``lwa gateway on`` / ``lwa init`` 联动：启动 Caddy master 并写服务态。

    Caddy 由 ``caddy start --pidfile`` 自守护（:meth:`StaticGateway.caddy_start`
    已轮询 admin :2019 确认在线），成功后把 pid 写入 ``run/gateway.json``。
    已在运行则不重复启动。返回 master pid；admin 在线但读不到 pidfile 时返回 0。

    成功路径（含已在线）会写入 ``run/capability-gateway.json``，避免仅起 Caddy、
    无 gateway supervisor 时 Full Profile 因 ``gatewayAccess=unknown`` 假红。

    建议项 A/B/F（gateway-switch-access-review）：传入 ``registry`` 时额外执行切换
    事务收尾——停掉残留 builtin 静态进程、刷新各实例 LAN 访问地址、记录
    ``gateway_backend_switch`` 审计事件。``lwa init`` / ``maybe_start_gateway``
    不传 registry（失败不阻断），故不执行收尾。
    """
    gateway = StaticGateway(workspace, config)
    # W09-B16：启动守卫无条件且先于后端检查执行；旧配置 recovery_required
    # 也不得启动网关或生成路由。
    try:
        from local_webpage_access.visibility_runtime import assert_workspace_startable

        assert_workspace_startable(workspace, config)
    except VisibilityBlockedError as exc:
        raise LifecycleError(str(exc)) from exc
    except LifecycleError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise LifecycleError(f"工作区启动守卫检查失败：{exc}") from exc
    _require_caddy_backend(gateway, config)
    # W07-B07：手工 gateway on 与自动重载共用主机身份/迁移守卫，复制的工作区
    # 或迁移未完成时拒绝启动并生成旧公网路由。
    try:
        from local_webpage_access.registry import Registry as _GuardRegistry
        from local_webpage_access.visibility_runtime import uses_visibility_model
        from local_webpage_access.visibility_store import workspace_compile_guard

        if uses_visibility_model(config) and getattr(workspace, "db_path", None) is not None:
            db_path = workspace.db_path
            if db_path.is_file():
                own_guard_registry = registry is None
                guard_registry = registry
                if guard_registry is None:
                    guard_registry = _GuardRegistry(db_path)
                    guard_registry.open()
                try:
                    guard_reason = workspace_compile_guard(guard_registry, workspace)
                finally:
                    if own_guard_registry:
                        guard_registry.close()
                if guard_reason:
                    raise LifecycleError(guard_reason)
    except LifecycleError:
        raise
    except Exception:  # noqa: BLE001 — 守卫实现异常按 fail-closed 处理
        raise LifecycleError(
            "无法核实工作区主机身份/迁移状态，拒绝启动网关生成路由"
        ) from None

    with gateway_start_lock(workspace):
        if gateway._admin_alive() and not is_gateway_running(workspace, config):
            # issue #43（BUG-729）：pidfile 被 CHK-280 共享删除时，本工作区的
            # 健康 master 会被误判 system_caddy，off/on 双向卡死成熔断终局。
            # 先尝试「认领」——admin 在线 + pidfile 缺失/死 + holder 命令行含
            # 本工作区 Caddyfile/pidfile 路径 + 进程用户匹配，四重安全闸全过
            # 才重建 pidfile（adopt_orphan_master 内实现），随后走下方已在线
            # 恢复路径；认领失败才维持 fail-closed 拒绝。
            adopted_pid = gateway.adopt_orphan_master()
            if adopted_pid is None:
                owner = gateway.inspect_caddy_owner()
                # IMP-064.02：拒绝启动同样写失败观测（意图保持开），doctor 据此报
                # FAIL 并附原因，而不是「已按意图停用」。
                fail_state = read_state(workspace) or GatewayState(
                    enabled=True,
                    port=lan_entry_port(config),
                    admin_port=_admin_port(workspace),
                )
                fail_state.enabled = True
                record_start_failure(
                    fail_state,
                    f"Caddy admin :{_admin_port(workspace)} 被非本工作区进程占用，启动被拒绝",
                    source=source,
                )
                write_state(workspace, fail_state)
                raise LifecycleError(
                    f"Caddy admin :{_admin_port(workspace)} 已被非本工作区进程占用，拒绝停止 builtin "
                    f"或认领外部网关（owner={owner.get('owner')}, pid={owner.get('pid')}）；"
                    "注意 run/caddy.pid 缺失也会触发本判定（CHK-280：重复 master 退出时 "
                    "Caddy 会删除共享 pidfile）——若 master 实为本工作区所有，"
                    "`lwa gateway on` 现已支持自动认领（命令行含本工作区"
                    " Caddyfile 且进程用户匹配时重建 pidfile）",
                )
            else:
                log.info(
                    "检测到 pidfile 丢失的孤儿 master，已认领（pid=%s）并重建"
                    " pidfile，走已在线恢复路径",
                    adopted_pid,
                )
        if is_gateway_running(workspace, config):
            state = read_state(workspace)
            # pid 优先取 live master 的 caddy.pid，缺失时回退服务态记录的最后 pid
            pid = _read_caddy_pid(gateway) or (state.pid if state else None)
            # BUG-073 / IMP-064.02（规则 9）：仅「状态文件缺失」可补写恢复态
            # enabled=True；enabled=False 且 Caddy 在线视为残留进程（IMP-060
            # residual WARN 同向），不把用户意图翻回开。
            if state is None:
                write_state(
                    workspace,
                    GatewayState(
                        enabled=True,
                        pid=pid,
                        started_at=now_iso(),
                        port=lan_entry_port(config),
                        admin_port=_admin_port(workspace),
                    ),
                )
                log.info("网关在线但服务态缺失，补写恢复态（pid=%s）", pid if pid else "?")
            elif not state.enabled:
                log.warning(
                    "网关 master 在线但 enabled=false（残留进程，不翻意图）；"
                    "如需启用请 lwa gateway on",
                )
            elif pid is not None and pid != state.pid:
                # issue #4：监督器接管后 gateway.json 可能仍停在旧裸进程记录
                # （旧 pid），不刷新会让中断时长估算/2019 冲突检查按陈旧记录虚报。
                # 检测到 live pid 与记录不一致 -> 刷新为当前 master 的事实。
                previous_pid = state.pid
                state.pid = pid
                state.started_at = now_iso()
                state.port = config.staticGatewayPort
                write_state(workspace, state)
                log.info(
                    "网关服务态陈旧（json pid=%s，live pid=%s），已刷新",
                    previous_pid,
                    pid,
                )
            else:
                log.info("网关已在运行（pid=%s），不重复启动", pid if pid else "?")
                # IMP-064.06：已在运行早退清零连续失败计数。
                if state is not None and has_start_failures(state):
                    clear_start_failures(state)
                    write_state(workspace, state)
            # 即使网关已在线，也清理可能残留的 builtin 孤儿（含 pid-less 孤儿，
            # §2.7）+ 刷新地址（建议 A/B）。不重复 caddy start，但交接收尾必须执行。
            # BUG-420：已在线也不重启，但先落盘当前主配置再 reload，修复 mv 后陈旧路径。
            # I1：先停旧再 reload，避免 hostPort 仍被 Python 占用时站点半死。
            gateway.write_main_config()
            stopped_builtin = gateway.stop_all_builtin()
            if stopped_builtin:
                log.info("网关已在线：清理残留 builtin 静态服务 %s", ", ".join(stopped_builtin))
            try:
                gateway.reload_all()
            except Exception as exc:  # noqa: BLE001 — reload 失败不阻断已在线网关
                log.warning("已在线网关写盘后 reload 失败（不阻断）：%s", exc)
            # BUG-717：已在线路径同样执行 TLS 入口验证——「TLS 失败不得静默
            # 回退」的承诺不能只在冷启动分支生效；reload 后证书/入口异常
            # 必须显式报错（reload 失败本身可容忍，TLS 层失败不可）。
            # BUG-728：已在线分支用限流参数——maybe_start_gateway 联动
            # （lwa manager on / reconcile）高频走此路径，5×5s 全量重试会
            # 平添约 25s 阻塞；诊断精度交给 doctor 的 gateway_tls 检查。
            tls_error = verify_tls_entries(
                workspace, config, attempts=2, timeout=2.0, retry_delay=0.5
            )
            if tls_error is not None:
                # BUG-728：失败路径与冷启动分支对称——失败观测落盘（doctor
                # 可见）、能力缓存刷新（否则 Full Profile 假红）、地址刷新，
                # 全部完成后再抛错；绝不在收尾前 raise 丢下不一致状态。
                fail_state = read_state(workspace) or GatewayState(
                    enabled=True,
                    pid=pid,
                    started_at=now_iso(),
                    port=lan_entry_port(config),
                    admin_port=_admin_port(workspace),
                )
                record_start_failure(fail_state, tls_error, source=source)
                write_state(workspace, fail_state)
                _post_switch_finalize(
                    workspace,
                    config,
                    registry,
                    pid,
                    started=False,
                    stopped_builtin=stopped_builtin,
                )
                _refresh_gateway_capability(workspace, config)
                raise LifecycleError(
                    f"网关已在线但 HTTPS 入口验证失败：{tls_error}；"
                    "TLS 失败不降级明文——请检查 logs/caddy-runtime.log 与"
                    " run/caddy-data/ 证书状态后重试 `lwa gateway on`",
                )
            _post_switch_finalize(
                workspace,
                config,
                registry,
                pid,
                started=False,
                stopped_builtin=stopped_builtin,
            )
            # 已在线路径也要刷新能力缓存：仅补写 gateway.json 不够，
            # 否则 Full Profile 会因缺 capability-gateway.json 假红（截图根因）。
            _refresh_gateway_capability(workspace, config)
            return int(pid) if pid else 0

        # I1 / §4.1：先停残留 builtin（释放 hostPort），再拉 Caddy——避免双开竞态。
        stopped_builtin = gateway.stop_all_builtin()
        if stopped_builtin:
            log.info(
                "切换到 Caddy：启动前已停止残留 builtin 静态服务 %s",
                ", ".join(stopped_builtin),
            )

        # BUG-420：caddy_start 前无条件按当前 workspace 组装落盘主配置，
        # 避免信任磁盘上可能含迁移前旧绝对路径的非空 Caddyfile（亦覆盖 BUG-074
        # 无主配置 bootstrap：启动时直接加载真实主配置，无需启动后再 sync）。
        gateway.write_main_config()

        # IMP-064.02：on 入口先断言意图（enabled=True）再 caddy_start——与
        # manager/daemon 对齐；此前首次 write_state 发生在启动成功之后，
        # `lwa gateway on` 失败会留下 enabled=false，doctor 误报「已按意图停用」。
        state = read_state(workspace)
        intent_state = GatewayState(
            enabled=True,
            pid=state.pid if state else None,
            started_at=state.started_at if state else None,
            port=lan_entry_port(config),
            admin_port=_admin_port(workspace),
            last_start_error=state.last_start_error if state else None,
            consecutive_start_failures=(
                state.consecutive_start_failures if state else 0
            ),
        )
        write_state(workspace, intent_state)

        if not gateway.caddy_start():
            # BUG-517：Caddy 启动失败时把 start 前停掉的 builtin 拉回来，否则站点
            # 会持续下线且难自愈。best-effort，失败不掩盖原始 caddy 启动异常。
            _restore_stopped_builtin(workspace, registry, gateway, stopped_builtin)
            # IMP-064.02：失败只写失败观测 + 清 pid，绝不写 enabled=False。
            intent_state.pid = None
            # 按事实区分原因：监督器据此决定重试或停止。只有 admin 端口确实被他人
            # 应答才是归属冲突（永久停止）；无应答是进程退出，应走有界退避重试。
            if gateway._admin_alive() and not is_gateway_running(workspace, config):
                reason = f"admin :{_admin_port(workspace)} 被非本工作区进程占用"
            else:
                reason = f"进程已退出或未就绪，admin :{_admin_port(workspace)} 无响应"
            message = f"Caddy master 启动失败（{reason}）"
            record_start_failure(intent_state, message, source=source)
            write_state(workspace, intent_state)
            raise LifecycleError(
                f"{message}；Caddy 自身输出见 logs/caddy-runtime.log（CHK-280）",
            )
        if stopped_builtin:
            # 启动前清过占用 hostPort 的 builtin：再 reload 一次确保站点绑定生效。
            try:
                gateway.reload_all()
            except Exception as exc:  # noqa: BLE001
                log.warning("启动后 reload 失败（不阻断）：%s", exc)
        pid = _read_caddy_pid(gateway)
        state = GatewayState(
            enabled=True,
            pid=pid,
            started_at=now_iso(),
            port=lan_entry_port(config),
            admin_port=_admin_port(workspace),
            bind_version=_gateway_bind_version(),
            bind_revision=_gateway_bind_revision(),
        )
        # IMP-064.02/064.06：启动成功清零失败计数。
        write_state(workspace, state)
        # W04b（HTTPS 首版交付）：TLS 模式下验证 https 入口可用——证书链完整
        # 才算启动成功。**失败显式报错，绝不静默回退明文**（CHK-352 §3.2）。
        tls_error = verify_tls_entries(workspace, config)
        if tls_error is not None:
            record_start_failure(state, tls_error, source=source)
            write_state(workspace, state)
            raise LifecycleError(
                f"gatewayTls=internal 但 HTTPS 入口验证失败：{tls_error}；"
                "TLS 失败不降级明文——请检查 logs/caddy-runtime.log 与"
                " run/caddy-data/ 证书状态后重试 `lwa gateway on`",
            )
        log.info(
            "网关已启动（pid=%s，admin=127.0.0.1:%d，entry=%s）",
            pid if pid else "?",
            _admin_port(workspace),
            config.staticGatewayPort,
        )
        _post_switch_finalize(
            workspace, config, registry, pid, started=True, stopped_builtin=stopped_builtin
        )
        # lwa gateway on / maybe_start_gateway 只起 Caddy 时也必须写能力缓存，
        # 不能依赖 gateway_service 前台监管进程才存在（截图假红）。
        _refresh_gateway_capability(workspace, config)
        return int(pid) if pid else 0


def _post_switch_finalize(
    workspace: Workspace,
    config: Config,
    registry: Registry | None,
    pid: int | None,
    *,
    started: bool,
    stopped_builtin: list[str] | None = None,
) -> None:
    """切换事务收尾（建议 A/B/F）：停孤儿、刷新地址、记审计事件。

    无 registry 时（``lwa init`` / 自动启动）跳过——只保证 master 在线，不阻断。
    """
    if registry is None:
        return
    try:
        from local_webpage_access.access_workflow import run_access_pass

        pass_result = run_access_pass(workspace, config, registry, review=False, dry_run=False)
        report = pass_result.refresh
        if pass_result.refresh_error:
            log.warning("切换后刷新访问地址失败（不阻断）：%s", pass_result.refresh_error)
    except Exception as exc:  # noqa: BLE001 — 地址刷新失败不阻断网关启动
        log.warning("切换后刷新访问地址失败（不阻断）：%s", exc)
        report = None
    # F（建议 F）：审计事件——记录本次切换动作与收尾结果。
    try:
        parts = [
            f"backend=caddy pid={pid if pid else '?'}",
            f"started={'yes' if started else 'already-running'}",
        ]
        if stopped_builtin:
            parts.append(f"stopped_builtin={','.join(stopped_builtin)}")
        if report is not None:
            parts.append(f"lan_ip={report.lan_ip or 'none'}")
            parts.append(f"lan_drifted={report.drifted_count}")
        registry.add_event(None, "gateway_backend_switch", "；".join(parts))
    except Exception as exc:  # noqa: BLE001
        log.debug("记录 gateway_backend_switch 事件失败：%s", exc)


def stop_gateway(workspace: Workspace, config: Config) -> bool:
    """``lwa gateway off``：停止 Caddy master 并清服务态。

    backend 非 caddy 时（如已切 builtin）：清理可能残留的 stale 态文件。但若
    admin :2019 仍在线（旧 master 还在跑——典型场景：刚把 staticGateway 从 caddy
    切到 builtin 但未关 master），仍要 :meth:`caddy_stop` 关掉，兑现
    ``cli.gateway_off`` "切 builtin 后也能关 master" 的承诺（BUG-077）。

    返回是否成功停止（master 真正退出；无 master 在线时返回 True）。
    """
    gateway = StaticGateway(workspace, config)
    backend = gateway.detect_backend()
    if backend != "caddy":
        state = read_state(workspace)
        # BUG-077：backend 非 caddy 但 admin 仍在线 → 仍有残留 master，需关停
        if not gateway._admin_alive():
            if state is not None:
                state.enabled = False
                state.pid = None
                clear_start_failures(state)
                write_state(workspace, state)
            try:
                from local_webpage_access.capability import clear_capability_cache

                clear_capability_cache(workspace.root, "gateway")
            except Exception:  # noqa: BLE001
                pass
            log.info("staticGateway=%s 且无 Caddy master 在线，已清理服务态", backend)
            return True
        log.info(
            "staticGateway=%s 但检测到 Caddy master 仍在运行（admin :%s），尝试停止",
            backend,
            _admin_port(workspace),
        )
        stopped = gateway.caddy_stop()
        if state is not None:
            state.enabled = False
            if stopped:
                state.pid = None
            clear_start_failures(state)
            write_state(workspace, state)
        if stopped:
            try:
                from local_webpage_access.capability import clear_capability_cache

                clear_capability_cache(workspace.root, "gateway")
            except Exception:  # noqa: BLE001
                pass
        else:
            log.warning("Caddy master 停止失败（admin :%s 仍可能在线）", _admin_port(workspace))
        return stopped

    stopped = gateway.caddy_stop()
    state = read_state(workspace)
    if stopped:
        if state is not None:
            state.enabled = False
            state.pid = None
            # IMP-064.06：用户级 off 重置失败观测。
            clear_start_failures(state)
            write_state(workspace, state)
        try:
            from local_webpage_access.capability import clear_capability_cache

            clear_capability_cache(workspace.root, "gateway")
        except Exception:  # noqa: BLE001
            pass
        log.info("网关已停止")
    else:
        log.warning("网关停止失败，Caddy master 可能仍在运行（admin :%s）", _admin_port(workspace))
    return stopped


def stop_gateway_internal(workspace: Workspace, config: Config) -> bool:
    """IMP-064.03：内部停止原语——停 Caddy master 但**不改用户意图**。

    供 ``updater.restart_gateway`` 主序列与 ``run_gateway_foreground`` 退出
    使用（后者此前调用户级 :func:`stop_gateway`，监督器 SIGTERM / 关机后会把
    用户意图翻成关，属 CHK-232 遗漏 1）。写盘只清 ``pid``。

    CHK-280：停止全程持有 ``gateway_start_lock``，与 ``ensure_caddy_running`` /
    ``start_gateway`` 串行化——否则 update 的 stop→start 间隙内 daemon 自愈可
    在停止中途并发 ``caddy start``，新 master 让 ``caddy_stop`` 的退出等待误判
    「未在预期时间内退出」并留下双 master。
    """
    gateway = StaticGateway(workspace, config)
    with gateway_start_lock(workspace):
        stopped = gateway.caddy_stop()
    state = read_state(workspace)
    if stopped:
        if state is not None:
            # 只清运行观测：pid=None，enabled 保持原值（064.03 核心契约）
            state.pid = None
            write_state(workspace, state)
        try:
            from local_webpage_access.capability import clear_capability_cache

            clear_capability_cache(workspace.root, "gateway")
        except Exception:  # noqa: BLE001
            pass
        log.info("网关已内部停止（意图保持 enabled=%s）", state.enabled if state else "?")
    else:
        log.warning("网关内部停止失败，Caddy master 可能仍在运行（admin :%s）", _admin_port(workspace))
    return stopped


def gateway_status(workspace: Workspace, config: Config) -> dict[str, Any]:
    """``lwa gateway status``：返回状态摘要。

    BUG-108：``running`` 以 Caddy admin API 是否在线为准，**不**要求
    ``staticGateway=caddy``。配置已切 builtin 但旧 master 仍占 admin 端口时，
    必须报 ``running=True`` 并标 ``orphanMaster``，与 :func:`stop_gateway`
    （BUG-077）一致，避免 CLI 显示「未运行」掩盖端口占用。
    """
    gateway = StaticGateway(workspace, config)
    backend = gateway.detect_backend()
    state = read_state(workspace)
    admin_alive = gateway._admin_alive()
    running = admin_alive
    orphan_master = running and backend != "caddy"
    # 评审-组4：backend==caddy 但 :2019 是其它工作区/外部 master 时，此前也
    # 报 running 且无提示（掩盖端口被抢）；补 foreignMaster 标注。
    foreign_master = False
    if running and not orphan_master:
        with contextlib.suppress(Exception):
            owner = gateway.inspect_caddy_owner()
            foreign_master = not bool(owner.get("workspace_match"))
    pid = state.pid if state else None
    if running and pid is None:
        # 服务态缺失但 master 在线：补读 caddy.pid 便于展示。
        pid = _read_caddy_pid(gateway)
    from local_webpage_access.ports import lan_entry_port as _effective_entry

    # 实际别名入口端口（TLS 开启时为 gatewayTlsPort；旧状态文件记的 8080 仅兜底）
    configured_port = _effective_entry(config) or config.staticGatewayPort
    from local_webpage_access.service_failures import failure_note

    failure_category = None
    if state and state.last_start_error:
        failure_category = state.last_failure_category or classify_start_failure(
            state.last_start_error.message
        )
    return {
        "running": running,
        "enabled": bool(state and state.enabled),
        "backend": backend,
        "configured": config.staticGateway,
        "pid": pid,
        "startedAt": state.started_at if state else None,
        "port": (state.port if state and state.port is not None else configured_port),
        "adminPort": _admin_port(workspace),
        "orphanMaster": orphan_master,
        "foreignMaster": foreign_master,
        # IMP-064.05：透出失败观测
        "lastStartError": (
            state.last_start_error.to_dict() if state and state.last_start_error else None
        ),
        "consecutiveStartFailures": (
            state.consecutive_start_failures if state else 0
        ),
        "lastStartErrorNote": failure_note(state) if state else None,
        "lastFailureCategory": failure_category,
        "recoveryAttempts": state.recovery_attempts if state else 0,
        "recoveryNextRetryAt": state.recovery_next_retry_at if state else None,
        "recoveryStoppedReason": state.recovery_stopped_reason if state else None,
        "recoverySteps": start_failure_guidance(failure_category) if failure_category else [],
    }


def maybe_start_gateway(workspace: Workspace, config: Config) -> int | None:
    """``lwa manager on`` / reconcile 联动：caddy 后端且 gateway 意图为开时启动。

    IMP-064（规则 9 / CHK-232 遗漏 2）：联动前查 ``service_intent``——gateway
    为 disabled / n.a.（含状态文件缺失=未表达意图）则**跳过**，不调
    ``start_gateway``。否则 ``lwa manager on`` 会把用户主动 ``gateway off``
    的意图翻回开。首次启用请显式 ``lwa gateway on``（或安装 autostart，安装
    期会置意图为开）。

    启动失败不抛（业务可降级 builtin 静态服务继续工作），仅记 warning 供排障。
    返回 pid（0 也算成功），跳过/失败返回 ``None``。
    """
    gateway = StaticGateway(workspace, config)
    if gateway.detect_backend() != "caddy":
        log.info("staticGateway=%s，跳过网关自动启动", config.staticGateway)
        return None
    state = read_state(workspace)
    if state is None or not state.enabled:
        log.info(
            "gateway 意图为 disabled（run/gateway.json enabled=%s），联动启动跳过；"
            "如需启用请 lwa gateway on",
            bool(state and state.enabled),
        )
        return None
    try:
        return start_gateway(workspace, config)
    except LifecycleError as exc:
        log.warning("网关自动启动失败（已降级，不阻断）：%s", exc)
        return None


def _load_recovery_config(workspace: Workspace, fallback: Config) -> Config:
    """恢复重试前从磁盘重读最新配置；读取失败保留上一次已知配置。"""
    try:
        from local_webpage_access.config import load_config

        config_path = getattr(workspace, "config_path", None)
        if config_path is not None and Path(config_path).is_file():
            return load_config(workspace)
    except Exception as exc:  # noqa: BLE001 — 配置损坏时交给启动校验报告，不能凭空切后端
        log.warning("恢复前重读配置失败，使用上次配置并等待校验：%s", exc)
    return fallback


def _iso_after(seconds: float) -> str:
    from datetime import datetime, timedelta, timezone

    return (
        datetime.now(timezone.utc) + timedelta(seconds=max(0.0, float(seconds)))
    ).isoformat()


def _verify_recovered_routes(workspace: Workspace, config: Config) -> str | None:
    """恢复后按最新授权/路由重新核实并应用；禁止复活已撤销的 HTTP 分享。"""
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        return None
    try:
        from local_webpage_access.visibility_gateway_adapter import (
            StaticVisibilityGateway,
        )

        adapter = StaticVisibilityGateway(workspace, config)
        result = adapter.sync_workspace_routes()
    except Exception as exc:  # noqa: BLE001 — 核实失败返回明确原因供记录与重试
        return f"恢复后路由核实失败：{exc}"
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or result.get("status") != "verified"
    ):
        detail = result.get("error") if isinstance(result, dict) else type(result).__name__
        return f"恢复后路由核实失败：{detail or '未通过'} "
    if result.get("probesRun") and not result.get("targetsVerified"):
        unverified = result.get("unverifiedRoutes") or []
        return (
            "恢复后目标探测未全部核实："
            + (", ".join(str(item) for item in unverified[:5]) or "存在未覆盖入口")
        )
    return None


def _degraded_fingerprint(workspace: Workspace) -> tuple[Any, ...]:
    """降级监管期间用于判断“是否发生人工修复”的只读文件指纹。"""
    paths = [
        workspace.config_path,
        Path(workspace.root) / "static-gateway" / "visibility-routes.json",
        state_path(workspace),
    ]
    parts: list[Any] = []
    for path in paths:
        try:
            stat = Path(path).stat()
            parts.append((str(path), stat.st_mtime_ns, stat.st_size))
        except OSError:
            parts.append((str(path), None, None))
    return tuple(parts)


def run_gateway_foreground(
    workspace: Workspace,
    config: Config,
    *,
    poll_interval: float = 10.0,
    max_recovery_attempts: int = GATEWAY_RECOVERY_MAX_ATTEMPTS,
    recovery_backoff: float = GATEWAY_RECOVERY_BASE_DELAY_SECONDS,
    recovery_max_backoff: float = GATEWAY_RECOVERY_MAX_DELAY_SECONDS,
) -> int:
    """前台监管入口（IMP-030 + P05.04 有界恢复）。

    供 systemd/launchd 作为 ``Type=simple`` 的 ``ExecStart`` 监管。仅对
    ``enabled=true`` 且归属明确的 Caddy master 进行受控重启：失败分类、退避、
    重试上限；每次重试前重读用户意图与配置，中途主动停用立即终止重试；
    缺依赖/配置/归属冲突不循环重启，更不会回退或接管 builtin/外部进程。
    """
    import signal
    import threading

    if config.staticGateway != "caddy":
        log.error(
            "run_gateway_foreground 仅在 staticGateway=caddy 时有意义（当前 %s）",
            config.staticGateway,
        )
        return 2

    stop_event = threading.Event()

    def _on_signal(signum: int, _frame: Any) -> None:
        log.info("gateway 前台进程收到信号 %s，准备退出", signum)
        stop_event.set()

    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError):
            signal.signal(sig, _on_signal)

    workspace.ensure_workspace_dirs()
    initial_state = read_state(workspace)
    if initial_state is not None and not initial_state.enabled:
        log.info("gateway 意图为 disabled，前台监管不自动启动")
        return 0

    max_attempts = max(1, int(max_recovery_attempts))
    base_delay = max(0.0, float(recovery_backoff))
    cap_delay = max(base_delay, float(recovery_max_backoff))
    current_config = config

    def _wait_with_intent(seconds: float) -> str:
        deadline = time.monotonic() + max(0.0, float(seconds))
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return "timeout"
            chunk = min(remaining, max(0.01, float(poll_interval)))
            if stop_event.wait(timeout=chunk):
                return "stopped"
            state = read_state(workspace)
            if state is not None and not state.enabled:
                return "disabled"
            latest = _load_recovery_config(workspace, current_config)
            if latest.staticGateway != "caddy":
                return "backend_changed"

    started_once = False
    recovery_attempts = 0
    stop_requested = False
    polls_since_capability_refresh = 0
    capability_refresh_every_polls = max(1, int(300 / max(poll_interval, 0.1)))

    while not stop_event.is_set() and not stop_requested:
        state_before = read_state(workspace)
        if state_before is not None and not state_before.enabled:
            log.info("gateway 意图为 disabled，终止前台监管与恢复重试")
            return 0
        current_config = _load_recovery_config(workspace, current_config)
        if current_config.staticGateway != "caddy":
            log.info("staticGateway 已切换为非 caddy，终止 Caddy 监管（不启动 builtin）")
            return 0

        error_message: str | None = None
        failure_category: str | None = None
        try:
            start_gateway(workspace, current_config)
        except Exception as exc:  # noqa: BLE001
            # 路由编译冲突等非 LifecycleError 同样走分类与有界退避；异常逃逸会让
            # 监管进程崩溃，被系统服务无限拉起。
            error_message = str(exc) or type(exc).__name__
            failure_category = classify_start_failure(error_message)
            if not isinstance(exc, LifecycleError):
                log.warning("网关启动出现未归类异常", exc_info=True)
                fail_state = read_state(workspace) or GatewayState(
                    enabled=True,
                    port=lan_entry_port(current_config),
                    admin_port=_admin_port(workspace),
                )
                record_start_failure(fail_state, error_message, source="autostart")
                write_state(workspace, fail_state)
        else:
            # 启动成功瞬间若用户已停用（并发 off），不得让 master 继续运行。
            state_after = read_state(workspace)
            if state_after is not None and not state_after.enabled:
                with contextlib.suppress(Exception):  # noqa: BLE001
                    stop_gateway_internal(workspace, current_config)
                log.info("网关启动期间收到停用意图，已停止 master 并结束监管")
                return 0
            verify_error = _verify_recovered_routes(workspace, current_config)
            if verify_error:
                error_message = verify_error
                failure_category = FAILURE_ROUTE_VERIFY
                fail_state = read_state(workspace) or GatewayState(
                    enabled=True,
                    port=lan_entry_port(current_config),
                    admin_port=_admin_port(workspace),
                )
                record_start_failure(fail_state, verify_error, source="autostart")
                write_state(workspace, fail_state)

        if error_message is None:
            # ---- 正常监测阶段 ----
            if started_once or recovery_attempts or state_before is not None:
                ok_state = read_state(workspace)
                if ok_state is not None and (
                    ok_state.recovery_attempts
                    or ok_state.recovery_next_retry_at
                    or ok_state.recovery_stopped_reason
                ):
                    ok_state.recovery_attempts = 0
                    ok_state.recovery_next_retry_at = None
                    ok_state.recovery_stopped_reason = None
                    write_state(workspace, ok_state)
            started_once = True
            recovery_attempts = 0
            polls_since_capability_refresh = 0
            _refresh_gateway_capability(workspace, current_config)
            log.info(
                "gateway 前台监管就绪（admin=127.0.0.1:%d），每 %ss 探活一次",
                _admin_port(workspace),
                poll_interval,
            )
            while not stop_event.is_set():
                if stop_event.wait(timeout=poll_interval):
                    stop_requested = True
                    break
                monitor_state = read_state(workspace)
                if monitor_state is not None and not monitor_state.enabled:
                    log.info("网关意图已停用，前台监管退出（不重启）")
                    return 0
                current_config = _load_recovery_config(workspace, current_config)
                if current_config.staticGateway != "caddy":
                    log.info("staticGateway 已切换，前台监管退出（不启动 builtin）")
                    return 0
                if not is_gateway_running(workspace, current_config):
                    log.warning("Caddy master 掉线，进入受控恢复")
                    break
                polls_since_capability_refresh += 1
                if polls_since_capability_refresh >= capability_refresh_every_polls:
                    _refresh_gateway_capability(workspace, current_config)
                    polls_since_capability_refresh = 0
            if stop_requested:
                break
            continue

        # ---- 失败处理：分类 + 有界退避重试 ----
        recovery_attempts += 1
        fail_state = read_state(workspace) or GatewayState(
            enabled=True,
            port=lan_entry_port(current_config),
            admin_port=_admin_port(workspace),
        )
        if not fail_state.enabled:
            log.info("网关已停用，取消恢复重试")
            return 0
        fail_state.last_failure_category = failure_category
        fail_state.recovery_attempts = recovery_attempts
        permanent = failure_category in PERMANENT_RECOVERY_CATEGORIES
        steps = "；".join(start_failure_guidance(failure_category))
        if permanent or recovery_attempts >= max_attempts:
            fail_state.recovery_next_retry_at = None
            fail_state.recovery_stopped_reason = (
                f"{failure_category}: {error_message[:200]}"
            )
            write_state(workspace, fail_state)
            log.error(
                "网关恢复停止（%s，第 %d/%d 次）：%s；下一步：%s",
                failure_category,
                recovery_attempts,
                max_attempts,
                error_message,
                steps,
            )
            if not started_once:
                return 1
            # 已运行过的监管器保持存活等待人工修复/停用，避免 systemd 无限拉起循环。
            stop_degraded = False
            # P05.04 有界保证：降级等待期间不得周期性触发 sync/reload。仅在配置/路由清单/
            # 网关状态发生变化（人工修复），或网关进程由未运行转为运行（人工拉起）时
            # 才复核；复核自身写入的文件指纹被吸收，避免自触发循环。
            degraded_fp = _degraded_fingerprint(workspace)
            degraded_was_running = bool(is_gateway_running(workspace, current_config))
            while not stop_event.is_set():
                if stop_event.wait(timeout=poll_interval):
                    stop_requested = True
                    break
                degraded_state = read_state(workspace)
                if degraded_state is not None and not degraded_state.enabled:
                    log.info("网关已停用，结束降级监管")
                    return 0
                latest = _load_recovery_config(workspace, current_config)
                if latest.staticGateway != "caddy":
                    log.info("staticGateway 已切换，结束 Caddy 降级监管")
                    return 0
                running_now = bool(is_gateway_running(workspace, latest))
                fingerprint_now = _degraded_fingerprint(workspace)
                should_recheck = running_now and (
                    fingerprint_now != degraded_fp or not degraded_was_running
                )
                degraded_was_running = running_now
                if should_recheck:
                    verify_error = _verify_recovered_routes(workspace, latest)
                    if verify_error is None:
                        ok_state = read_state(workspace) or GatewayState(
                            enabled=True,
                            port=lan_entry_port(latest),
                            admin_port=_admin_port(workspace),
                        )
                        ok_state.recovery_attempts = 0
                        ok_state.recovery_next_retry_at = None
                        ok_state.recovery_stopped_reason = None
                        clear_start_failures(ok_state)
                        write_state(workspace, ok_state)
                        _refresh_gateway_capability(workspace, latest)
                        log.info("检测到人工恢复的网关并已通过路由核实，恢复监管")
                        current_config = latest
                        recovery_attempts = 0
                        stop_degraded = True
                        break
                    log.warning("检测到网关进程但恢复核实未通过：%s", verify_error)
                    degraded_fp = _degraded_fingerprint(workspace)
                elif fingerprint_now != degraded_fp:
                    degraded_fp = fingerprint_now
            if stop_requested:
                break
            if stop_degraded:
                continue
            continue

        delay = min(base_delay * (2 ** min(max(recovery_attempts - 1, 0), 8)), cap_delay)
        fail_state.recovery_next_retry_at = _iso_after(delay)
        fail_state.recovery_stopped_reason = None
        write_state(workspace, fail_state)
        log.warning(
            "网关恢复失败（%s，第 %d/%d 次），%.1fs 后重试：%s；下一步：%s",
            failure_category,
            recovery_attempts,
            max_attempts,
            delay,
            error_message,
            steps,
        )
        outcome = _wait_with_intent(delay)
        if outcome == "stopped":
            stop_requested = True
            break
        if outcome == "disabled":
            log.info("重试等待期间网关被主动停用，终止重试")
            return 0
        if outcome == "backend_changed":
            log.info("重试等待期间网关后端已切换，终止 Caddy 监管（不启动 builtin）")
            return 0
        latest_state = read_state(workspace)
        if latest_state is not None and not latest_state.enabled:
            log.info("重试前发现网关已停用，终止重试")
            return 0
        current_config = _load_recovery_config(workspace, current_config)

    log.info("gateway 前台进程退出，停止 master")
    # IMP-064.03b：前台监管退出（监督器 SIGTERM / 关机）改走内部停止——
    # 停 master、清 pid，但保留 enabled=True。此前调用户级 stop_gateway 会把
    # 用户意图翻成关，监督器拉回后意图/观测矛盾（CHK-232 遗漏 1）。
    with contextlib.suppress(Exception):  # noqa: BLE001
        stop_gateway_internal(workspace, current_config)
    return 0


def _refresh_gateway_capability(workspace: Workspace, config: Config) -> None:
    """Caddy 已在线后采集并写入 capability-gateway.json（BUG-270）。"""
    try:
        from local_webpage_access.capability import (
            collect_capability_report,
            log_capability_probe,
            write_capability_cache,
        )

        report = collect_capability_report(
            workspace_root=workspace.root,
            role="gateway",
            config_profile=getattr(config, "profile", None),
            # BUG-406：须合并 manager/daemon 存活缓存；False 会使 Full overall 因
            # peer Docker=unknown 永久假红（每 5 分钟刷新也只是重复假红）。
            include_backend_cached=True,
        )
        level = "WARNING" if report.gateway_access != "ready" else "INFO"
        log_capability_probe("gateway", report, level=level)
        write_capability_cache(workspace.root, "gateway", report)
    except Exception:  # noqa: BLE001
        log.exception("gateway 能力自检失败")


def run_service_main() -> int:
    """网关前台监管子进程入口（``python -m local_webpage_access.gateway_service``）。"""
    import argparse

    from local_webpage_access.config import load_config
    from local_webpage_access.logging import setup_logging

    parser = argparse.ArgumentParser(
        prog="lwa-gateway", description="lwa gateway foreground supervisor (IMP-030)"
    )
    parser.add_argument("--workspace", "-w", required=True, help="工作区根目录")
    parser.add_argument("--poll", type=float, default=10.0, help="admin 探活间隔（秒）")
    parser.add_argument("--log-level", default="INFO", help="日志级别")
    args = parser.parse_args()

    # IMP-036：服务直入口平台门禁（防止绕过 CLI）
    from local_webpage_access.platform_support import require_supported_platform

    require_supported_platform()

    workspace = Workspace(Path(args.workspace).resolve())
    if not workspace.config_path.is_file():
        setup_logging(level=args.log_level.upper(), log_dir=None)
        log.error("工作区未初始化：%s", workspace.root)
        return 2
    config = load_config(workspace)
    # W09-B16：前台监管入口先过启动守卫（不写工作区），避免恢复态工作区被监督器拉起。
    try:
        from local_webpage_access.visibility_runtime import assert_workspace_startable

        assert_workspace_startable(workspace, config)
    except Exception as exc:  # noqa: BLE001
        setup_logging(level=args.log_level.upper(), log_dir=None)
        log.error("工作区不可启动网关：%s", exc)
        return 1
    setup_logging(
        level=args.log_level.upper(),
        log_dir=workspace.logs,
        log_filename="gateway.log",
    )

    # BUG-270：能力探测移入 run_gateway_foreground（start_gateway 成功之后），
    # 此处不再提前 collect，避免缓存长期误报 admin_unavailable。
    return run_gateway_foreground(workspace, config, poll_interval=args.poll)


if __name__ == "__main__":
    raise SystemExit(run_service_main())


__all__ = [
    "GatewayState",
    "ADMIN_PORT",
    "is_gateway_running",
    "start_gateway",
    "stop_gateway",
    "stop_gateway_internal",
    "gateway_status",
    "maybe_start_gateway",
    "gateway_start_lock",
    "run_gateway_foreground",
    "run_service_main",
]
