"""W08：可见范围只读状态快照与按需诊断。

只对照配置、registry 授权、路由清单/应用状态以及可选的运行配置/监听核实结果，
不修改授权、不触发重载、不探测上层代理，也不把本机 200 推断为公网可达。

W08 复核修复：
* 状态严格区分授权、清单、运行配置、实际监听；缺少核验证据保持未知，绝不伪报生效；
* 公网残留以授权、运行配置、监听、历史路由/保留记录与未完成操作为证据，只有核实
  清理完成才报告 possiblyPublic=false；
* 一次查询共享运行配置/监听核验结果，单个实例故障不扩散到其他健康实例；
* CLI、管理 API/页面、Agent、doctor 共用同一套核验服务；
* 最近操作记录从真实操作日志读取，失败时明确标记不可用；
* 推荐访问地址只来自当前授权路由，回环后端不再生成不可达的 LAN 直连地址。
"""

from __future__ import annotations

import contextlib
import re
import socket
from typing import Any, Callable

from local_webpage_access.config import load_config, tls_enabled
from local_webpage_access.visibility_apply import (
    _runtime_listener_present,
    read_apply_state,
    runtime_config_diagnostics,
)
from local_webpage_access.visibility_manager import (
    ca_trust_guide,
    management_tls_requirements,
)
from local_webpage_access.visibility_publish import outlet_status
from local_webpage_access.visibility_routes import (
    RouteEntry,
    RoutePlan,
    load_route_manifest,
)
from local_webpage_access.visibility_runtime import (
    gateway_runtime_status,
    uses_visibility_model,
    verified_builtin_preview_running,
)
from local_webpage_access.visibility_store import (
    active_reservations,
    get_instance_state,
    list_grants,
    list_operations,
    list_unfinished_operations,
)

STATUS_LABELS = {
    "effective": "已生效",
    "saved_not_effective": "已保存但未生效",
    "unknown": "状态未知",
    "retracted_pending": "撤回未完成",
    "retracted_reserved": "已撤回，待释放保留",
    "not_published": "未公开/仅本机或私网",
    "retracted": "已撤回",
    "residual_public": "残留公开入口",
    "retract_failed": "撤回失败",
    "gateway_not_running": "网关未运行",
}

_PRIVATE_SCOPE_SOURCE_LABELS = {
    "default": "应用默认值",
    "import": "导入参数",
    "manual": "手动配置",
    "restored": "恢复/克隆",
    "migration": "迁移沿用",
    "unknown": "未知来源（旧记录）",
}

def migration_journal_diagnostics(workspace: Any) -> dict[str, Any] | None:
    """W09-C13：只读诊断可见范围迁移日志（restored / 中断恢复态）。

    供 status/list/access show/doctor/capabilities 共用，避免整套恢复后
    工作区对“已回滚、旧服务未启动、快照已消费”完全无提示，或中断态缺少
    可执行的下一步命令。
    """
    if workspace is None:
        return None
    try:
        from local_webpage_access.visibility_migration import read_journal_detailed
        from local_webpage_access.visibility_store import MIGRATION_UNRESOLVED_STATES
    except Exception:  # noqa: BLE001
        return None
    journal, error = read_journal_detailed(workspace)
    if error:
        return {
            "status": "corrupt",
            "snapshotConsumed": False,
            "unresolved": True,
            "restored": False,
            "message": f"可见范围迁移日志损坏：{error}",
            "hint": "检查 run/visibility-migration-journal.json，必要时从快照整套恢复或人工核对",
            "nextCommands": [
                "lwa workspace visibility-migrate-preview --json",
                "lwa workspace visibility-migrate-restore --confirm-old-ports-reopen",
            ],
        }
    if not isinstance(journal, dict):
        return None
    status = str(journal.get("status") or "unknown")
    consumed = bool(journal.get("snapshotConsumed"))
    unresolved = status in MIGRATION_UNRESOLVED_STATES or status == "autostart_pending"
    restored = status == "restored"
    if not (unresolved or restored):
        return None
    if restored:
        message = (
            "可见范围迁移已整套回滚（restored）：旧服务未自动启动，迁移快照已消费，"
            "不能对同一快照重复恢复；请确认旧部署无新版混跑后手动启动旧服务并核对端口"
        )
        hint = "确认旧部署后启动旧版本（如 lwa start / lwa manager on / lwa gateway on）并核对端口"
        if journal.get("abortedBeforeSnapshot"):
            message = "迁移在创建快照前取消，旧配置和数据库保持原状，请核对旧服务运行状态"
            hint = "核对旧部署和端口后再决定是否重新迁移"
        ports = journal.get("reopenedPorts")
        if isinstance(ports, list) and ports:
            message = "恢复结束时仍发现端口监听：" + ", ".join(map(str, ports))
            hint = "先检查监听进程和自启状态，避免重复启动服务"
        if journal.get("restoreCleanupWarnings"):
            message += "。清理未完成，请检查迁移日志"
        next_commands = ["lwa status", "lwa access show"]
    else:
        message = f"可见范围迁移/恢复未完成（journal status={status}），工作区处于恢复阻断态"
        if status == "autostart_pending":
            message = "新版服务已核验，自启安装尚未确认完成，请核对后续跑迁移"
        hint = (
            "先运行 `lwa workspace visibility-migrate-preview --json` 取得确认摘要，"
            "再执行 `lwa workspace visibility-migrate-apply --preview-digest <摘要> "
            "--backup-confirmed --confirm-recovery --confirm-external-dependencies` 重入，"
            "或执行 `lwa workspace visibility-migrate-restore --confirm-old-ports-reopen` 整套恢复"
        )
        next_commands = [
            "lwa workspace visibility-migrate-preview --json",
            "lwa workspace visibility-migrate-apply --preview-digest <摘要> --backup-confirmed --confirm-recovery",
            "lwa workspace visibility-migrate-restore --confirm-old-ports-reopen",
        ]
    return {
        "status": status,
        "snapshotConsumed": consumed,
        "unresolved": unresolved,
        "restored": restored,
        "message": message,
        "hint": hint,
        "nextCommands": next_commands,
    }


_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}|"
    r"(basic\s+)[A-Za-z0-9+/=]{8,}|"
    r"(x-lwa-token\s*[:=]\s*)[^\s&,;\"']+|"
    r"(authorization\s*[=:]\s*)(?:(?:bearer|basic|token)\s+)?[^\s&,;\"']+|"
    r"((?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|secret|passphrase|password|passwd|pwd|api[_-]?key|apikey|access[_-]?key|private[_-]?key|signing[_-]?key|key|credential|cookie|signature|sig)\s*[=:]\s*)[^\s&,;\"']+"
)
_URL_RE = re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+")
_URL_USERINFO_RE = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s:@\"'<>]+):([^/\s@\"'<>]+)@")
_PEM_BLOCK_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_POSIX_ABS_PATH_RE = re.compile(
    r"(?<![\w:])/(?:Users|home|private|tmp|var|etc|opt|root|srv|mnt|media|Volumes|data|workspace|workspaces)"
    r"(?:/[^\s\"'<>|?#&,;]+)+"
)
_WINDOWS_ABS_PATH_RE = re.compile(
    r"(?i)(?<![\w])(?:[a-z]:[\\/]|\\\\)[^\s\"'<>|?#&,;]+"
)


# ---- address / listener helpers ---------------------------------------------


def _normalize_host(host: str) -> str:
    raw = str(host or "").strip().strip("[]").lower()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        import ipaddress

        return str(ipaddress.ip_address(raw))
    except ValueError:
        return raw


def _endpoint_text(host: str, port: Any) -> str:
    h = _normalize_host(host)
    try:
        p = int(port)
    except (TypeError, ValueError):
        p = 0
    if ":" in h:
        return f"[{h}]:{p}"
    return f"{h}:{p}"


def _parse_endpoint_token(token: Any) -> tuple[str, int] | None:
    text = str(token or "").strip()
    if not text:
        return None
    if "://" in text:
        text = text.split("://", 1)[1]
    elif text.startswith(("tcp/", "tcp4/", "tcp6/")):
        text = text.split("/", 1)[1]
    text = text.split("/", 1)[0].strip()
    if not text:
        return None
    host = ""
    port_text = ""
    if text.startswith("["):
        end = text.find("]")
        if end < 0:
            return None
        host = text[1:end]
        rest = text[end + 1 :]
        if not rest.startswith(":"):
            return None
        port_text = rest[1:]
    else:
        if ":" not in text:
            return None
        host, port_text = text.rsplit(":", 1)
    try:
        port = int(port_text)
    except ValueError:
        return None
    if not host or not (1 <= port <= 65535):
        return None
    return _normalize_host(host), port


def _route_endpoint(route: RouteEntry) -> str:
    return _endpoint_text(route.listen_host, route.listen_port)


def _route_dict(route: RouteEntry) -> dict[str, Any]:
    return {
        "entryId": route.entry_id,
        "scope": route.scope,
        "accessMode": route.access_mode,
        "addressFamily": route.address_family,
        "listenHost": route.listen_host,
        "listenPort": route.listen_port,
        "protocol": route.protocol,
        "tls": route.tls,
        "pathPrefix": route.path_prefix,
        "allowedSources": list(route.allowed_sources),
        "upstreamPort": route.upstream_port,
        "aliases": list(route.aliases),
        "policyRevision": route.policy_revision,
        "routeVersion": route.route_version,
    }


def _route_matches_grant(route: RouteEntry, grant: dict[str, Any], identity: str) -> bool:
    if route.instance_identity != identity:
        return False
    if route.scope != "public" or grant.get("scope") != "public":
        return False
    return (
        route.access_mode == grant.get("public_mode")
        and route.listen_host == (grant.get("listen_host") or "")
        and int(route.listen_port or 0) == int(grant.get("listen_port") or 0)
        and route.protocol == (grant.get("protocol") or "http")
    )


def _redact_text(value: Any, workspace_root: str | None = None) -> Any:
    from local_webpage_access.redaction import redact_text

    return redact_text(value, workspace_root)


_SENSITIVE_PAYLOAD_KEYS = (
    "token",
    "secret",
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "credential",
    "authorization",
    "cookie",
    "apikey",
    "accesskey",
    "privatekey",
    "sessionid",
    "signingkey",
    "signature",
    "key",
)


def _sensitive_key(key: Any) -> bool:
    raw = str(key or "").lower()
    compact = "".join(ch for ch in raw if ch.isalnum())
    return any(word in raw or word in compact for word in _SENSITIVE_PAYLOAD_KEYS)


def _redact_payload(value: Any, workspace_root: str | None = None) -> Any:
    """递归脱敏快照输出：隐去令牌/密钥字段与工作区绝对路径（W08）。"""
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if _sensitive_key(key):
                cleaned[key] = "[redacted]"
            else:
                cleaned[key] = _redact_payload(item, workspace_root)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_redact_payload(item, workspace_root) for item in value]
    if isinstance(value, str):
        return _redact_text(value, workspace_root)
    return value


def _redact_operation(op: dict[str, Any], workspace_root: str | None = None) -> dict[str, Any]:
    error = op.get("error")
    if isinstance(error, dict):
        error = {
            key: _redact_text(value, workspace_root) for key, value in error.items()
        }
    elif error is not None:
        error = _redact_text(error, workspace_root)
    return {
        "operationId": op.get("operation_id"),
        "instanceId": op.get("instance_id"),
        "kind": op.get("kind"),
        "status": op.get("status"),
        "stage": op.get("stage"),
        "error": error,
        "updatedAt": op.get("updated_at"),
        "createdAt": op.get("created_at"),
    }


# ---- probe factory (shared by CLI / manager / Agent / doctor) ---------------


def _manifest_host_ports(workspace: Any, registry: Any) -> dict[str, int]:
    if workspace is None or registry is None:
        return {}
    from local_webpage_access.models import InstanceManifest

    ports: dict[str, int] = {}
    try:
        rows = registry.list_instances()
    except Exception:  # noqa: BLE001
        return ports
    for row in rows:
        iid = str(row.get("id") or "")
        if not iid:
            continue
        try:
            path = workspace.app_manifest_path(iid)
        except Exception:  # noqa: BLE001
            continue
        if not path.is_file():
            continue
        try:
            manifest = InstanceManifest.load(path)
        except Exception:  # noqa: BLE001
            continue
        port = None
        if manifest.network is not None:
            port = manifest.network.hostPort
        if port is None and manifest.static is not None:
            port = manifest.static.hostPort
        if port is None and manifest.container is not None:
            port = manifest.container.hostPort
        if port is not None:
            ports[iid] = int(port)
    return ports


def _detect_gateway_state(
    workspace: Any, config: Any
) -> tuple[bool | None, Callable[[], Any] | None]:
    """返回 (网关是否运行, 运行配置读取器)；无 admin 端口登记时保持未知。"""
    if workspace is None or config is None or not uses_visibility_model(config):
        return None, None
    try:
        from local_webpage_access.admin_port import read_admin_port

        if read_admin_port(workspace) is None:
            return None, None
    except Exception:  # noqa: BLE001
        return None, None
    try:
        from local_webpage_access.static_gateway import StaticGateway

        gateway = StaticGateway(workspace, config)
        if gateway.detect_backend() != "caddy":
            return False, None
        if not gateway._admin_alive():
            return False, None
        from local_webpage_access.visibility_apply import _load_runtime_config

        return True, lambda: _load_runtime_config(gateway)
    except Exception:  # noqa: BLE001
        return None, None


def _socket_probe_host(host: str) -> str:
    """连接通配监听地址时使用本机对应回环地址，避免 Windows WinError 10049。"""
    value = str(host or "").strip().strip("[]")
    if value == "0.0.0.0":
        return "127.0.0.1"
    if value == "::":
        return "::1"
    return value


def _make_socket_listener_checker(
    timeout: float = 0.4, *, workspace_root: str | None = None
) -> Callable[[RoutePlan], dict[str, Any]]:
    def check(plan: RoutePlan) -> dict[str, Any]:
        missing: list[str] = []
        unknown: list[str] = []
        results: dict[str, str] = {}
        seen: set[tuple[str, int]] = set()
        for route in plan.routes:
            host = str(route.listen_host).strip("[]")
            port = int(route.listen_port)
            key = (_normalize_host(host), port)
            if key in seen:
                continue
            seen.add(key)
            label = _endpoint_text(host, port)
            try:
                with socket.create_connection((_socket_probe_host(host), port), timeout=timeout):
                    pass
            except ConnectionRefusedError:
                # 只有明确拒绝连接才能作为端口关闭的证据。
                missing.append(label)
                results[label] = "missing"
                continue
            except (TimeoutError, socket.timeout):
                # 超时/不可达无法证明端口关闭，保留未知（W08-B02.1）。
                unknown.append(label)
                results[label] = "unknown"
                continue
            except OSError as exc:
                import errno as _errno

                if exc.errno == _errno.ECONNREFUSED:
                    missing.append(label)
                    results[label] = "missing"
                else:
                    unknown.append(label)
                    results[label] = "unknown"
                continue
            owned: bool | None = None
            try:
                from local_webpage_access.visibility_apply import gateway_listener_owned

                if workspace_root:
                    owned = gateway_listener_owned(
                        host, port, workspace_root=workspace_root
                    )
                else:
                    owned = gateway_listener_owned(host, port)
            except Exception:  # noqa: BLE001
                owned = None
            if owned is False:
                # 端口被非 LWA Caddy 进程占用：当前授权路由不能视为已核实监听，
                # 但残留公开入口判定会将已有监听视为仍开放（fail-closed）。
                results[label] = "foreign"
            elif owned is None:
                # 无 lsof/无权限无法确认监听归属时不得直接放行（fail-closed）。
                unknown.append(label)
                results[label] = "unknown"
            else:
                results[label] = "ok"
        status = "missing" if missing else ("unknown" if unknown else "ok")
        return {
            "status": status,
            "missing": missing,
            "unknown": unknown,
            "results": results,
        }

    return check


def _make_host_port_checker(timeout: float = 0.3) -> Callable[[str, int], bool | None]:
    def check(instance_id: str, port: int) -> bool | None:
        del instance_id
        try:
            with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
                return True
        except ConnectionRefusedError:
            return False
        except OSError:
            return None

    return check


def _normalize_check_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        status = str(result.get("status") or "unknown").strip().lower()
        mapping = {
            "ok": "ok",
            "pass": "ok",
            "healthy": "ok",
            "warn": "warn",
            "warning": "warn",
            "fail": "fail",
            "failed": "fail",
            "error": "fail",
            "unknown": "unknown",
            "not_applicable": "not_applicable",
            "skip": "not_applicable",
            "skipped": "not_applicable",
        }
        return {
            "status": mapping.get(status, "unknown"),
            "detail": str(result.get("detail") or result.get("message") or ""),
            "issues": list(result.get("issues") or []),
        }
    if result is True:
        return {"status": "ok", "detail": "已核实", "issues": []}
    if result is False:
        return {"status": "fail", "detail": "核实未通过", "issues": []}
    if result is None:
        return {"status": "unknown", "detail": "未取得核验结果", "issues": []}
    if isinstance(result, (list, tuple, set)):
        items = [str(item) for item in result]
        return {
            "status": "fail" if items else "ok",
            "detail": "; ".join(items) if items else "已核实",
            "issues": items,
        }
    text = str(result)
    lowered = text.lower()
    if any(token in lowered for token in ("unavailable", "不可用", "跳过", "无法", "unknown", "未安装")):
        return {"status": "unknown", "detail": text, "issues": []}
    if lowered in ("ok", "true", "passed", "ready"):
        return {"status": "ok", "detail": text, "issues": []}
    if lowered in ("fail", "false", "failed", "error"):
        return {"status": "fail", "detail": text, "issues": []}
    return {"status": "unknown", "detail": text, "issues": []}


def _is_loopback_bind(host: str) -> bool:
    value = str(host or "").strip().strip("[]").lower()
    if value in ("", "localhost"):
        return True
    value = value.split("%", 1)[0]
    try:
        import ipaddress

        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _classify_legacy_port_mapping(text: str) -> tuple[str, str | None]:
    """解析旧版 Docker ``Ports`` 字符串中的单条映射。

    返回 ``(kind, host)``：``declaration`` 仅容器内部端口声明（无宿主机映射）、
    ``loopback`` 仅绑定回环、``non-loopback`` 绑定全网卡/外部地址、``invalid``
    信息不完整或无法解析（必须保持未知）。
    """
    token = str(text or "").strip()
    if not token:
        return "blank", None
    if "->" not in token:
        # 例如 ``80/tcp`` 是镜像声明/暴露端口，不代表已映射到宿主机。
        if re.fullmatch(r"\d+(?:-\d+)?/(?:tcp|udp|sctp)", token, re.IGNORECASE):
            return "declaration", None
        return "invalid", None
    host_port, container_part = token.split("->", 1)
    container_part = container_part.strip()
    if not container_part:
        return "invalid", None
    host_port = host_port.strip()
    if host_port.startswith("["):
        end = host_port.find("]")
        if end <= 0 or end + 1 >= len(host_port) or host_port[end + 1] != ":":
            return "invalid", None
        host = host_port[1:end]
        port_text = host_port[end + 2 :]
    else:
        if ":" not in host_port:
            return "invalid", None
        host, port_text = host_port.rsplit(":", 1)
    host = host.strip().strip("[]")
    if not port_text.isdigit() or int(port_text) <= 0:
        return "invalid", None
    if not host:
        return "invalid", None
    if host == "*":
        return "non-loopback", host
    import ipaddress

    raw_host = host.split("%", 1)[0]
    if raw_host.lower() == "localhost":
        return "loopback", host
    try:
        addr = ipaddress.ip_address(raw_host)
    except ValueError:
        return "invalid", None
    if addr.is_loopback:
        return "loopback", host
    return "non-loopback", host


def _collect_legacy_port_mappings(
    iid: str,
    tokens: list[Any],
    issues: list[str],
    unknowns: list[str],
) -> None:
    for token in tokens:
        for mapping in str(token).split(","):
            text = mapping.strip()
            if not text:
                continue
            kind, _host = _classify_legacy_port_mapping(text)
            if kind in ("blank", "declaration", "loopback"):
                continue
            if kind == "non-loopback":
                issue = f"{iid}: 容器端口映射 {text} 绑定非回环地址"
                if issue not in issues:
                    issues.append(issue)
            else:
                unknown = f"{iid}: 容器端口映射缺少绑定地址证据 {text}"
                if unknown not in unknowns:
                    unknowns.append(unknown)


def _make_docker_visibility_checker(
    workspace: Any, config: Any, registry: Any
) -> Callable[[], dict[str, Any]]:
    def check() -> dict[str, Any]:
        if workspace is None or registry is None or not uses_visibility_model(config):
            return {"status": "not_applicable", "detail": "旧模型不检查容器端口映射", "issues": []}
        from local_webpage_access.models import InstanceManifest

        container_ids: list[str] = []
        try:
            rows = registry.list_instances()
        except Exception as exc:  # noqa: BLE001
            return {"status": "unknown", "detail": f"无法读取实例列表：{exc}", "issues": []}
        for row in rows:
            iid = str(row.get("id") or "")
            if not iid:
                continue
            try:
                path = workspace.app_manifest_path(iid)
                if not path.is_file():
                    continue
                manifest = InstanceManifest.load(path)
            except Exception:  # noqa: BLE001
                continue
            if manifest.container is not None:
                container_ids.append(iid)
        if not container_ids:
            return {"status": "ok", "detail": "无容器实例，无需检查 Docker 端口映射", "issues": []}
        try:
            from local_webpage_access.docker_runtime import DockerError, DockerRuntime

            if not DockerRuntime.is_available():
                return {
                    "status": "unknown",
                    "detail": "Docker 不可用，无法核实容器端口映射",
                    "issues": [],
                }
            runtime = DockerRuntime(workspace, registry)
            issues: list[str] = []
            unknowns: list[str] = []
            inspected = 0
            for iid in container_ids:
                try:
                    status = runtime.status(iid)
                except DockerError as exc:
                    return {
                        "status": "unknown",
                        "detail": f"{iid} 容器状态查询失败：{exc}",
                        "issues": [],
                    }
                if status is None:
                    continue
                inspected += 1
                raw = getattr(status, "raw", None) or {}
                publishers = raw.get("Publishers") if isinstance(raw, dict) else None
                usable_publishers = 0
                if isinstance(publishers, list) and publishers:
                    for pub in publishers:
                        if not isinstance(pub, dict):
                            unknowns.append(f"{iid}: 容器端口发布记录格式无法解析")
                            continue
                        published_port = pub.get("PublishedPort")
                        target_port = pub.get("TargetPort")
                        if isinstance(published_port, int) and published_port <= 0:
                            continue
                        url = str(pub.get("URL") or "").strip()
                        if published_port in (None, "") and not url:
                            # 仅声明容器内部端口，没有宿主机发布映射。
                            continue
                        if published_port in (None, "") and not target_port:
                            continue
                        usable_publishers += 1
                        port_value = published_port or target_port
                        if not url:
                            # W08-B03.2：发布条目缺少绑定地址证据时不能默认视为回环。
                            unknowns.append(
                                f"{iid}: 容器端口发布缺少绑定地址证据（端口 {port_value}）"
                            )
                        elif not _is_loopback_bind(url):
                            issues.append(
                                f"{iid}: 容器端口发布到非回环地址 {url}:{port_value}"
                            )
                if usable_publishers == 0:
                    tokens = list(getattr(status, "ports", None) or [])
                    if (
                        not tokens
                        and isinstance(raw, dict)
                        and isinstance(raw.get("Ports"), str)
                        and raw.get("Ports")
                    ):
                        # W08-B03.2：Publishers 为空时继续解析原始 Ports 字符串。
                        tokens = [raw["Ports"]]
                    _collect_legacy_port_mappings(iid, tokens, issues, unknowns)
            if issues:
                return {
                    "status": "fail",
                    "detail": "发现非回环容器端口映射：" + "; ".join(issues[:5]),
                    "issues": issues,
                }
            if unknowns:
                return {
                    "status": "unknown",
                    "detail": "容器端口映射缺少地址证据，无法核实："
                    + "; ".join(unknowns[:5]),
                    "issues": [],
                }
            if inspected == 0:
                return {
                    "status": "unknown",
                    "detail": "未发现运行中的容器，无法核实端口映射",
                    "issues": [],
                }
            return {
                "status": "ok",
                "detail": f"已核实 {inspected} 个容器实例端口映射均仅绑定回环",
                "issues": [],
            }
        except Exception as exc:  # noqa: BLE001
            return {"status": "unknown", "detail": f"Docker 检查不可用：{exc}", "issues": []}

    return check


def _make_wsl_visibility_checker(
    workspace: Any, config: Any, registry: Any
) -> Callable[[], dict[str, Any]]:
    def check() -> dict[str, Any]:
        if not uses_visibility_model(config):
            return {"status": "not_applicable", "detail": "旧模型不检查 WSL 转发", "issues": []}
        try:
            from local_webpage_access.wsl_network import (
                _matching_forward,
                collect_wsl_network_snapshot,
            )

            snapshot = collect_wsl_network_snapshot()
        except Exception as exc:  # noqa: BLE001
            return {"status": "unknown", "detail": f"WSL 检查不可用：{exc}", "issues": []}
        if snapshot is None:
            return {"status": "not_applicable", "detail": "非 WSL，跳过实际转发检查", "issues": []}
        capabilities = getattr(snapshot, "capabilities", None) or {}
        portproxy_cap = (
            capabilities.get("portproxy") if hasattr(capabilities, "get") else None
        )
        portproxy_status = (
            portproxy_cap.get("status")
            if isinstance(portproxy_cap, dict)
            else getattr(portproxy_cap, "status", None)
        )
        if str(portproxy_status or "").strip().lower() == "unknown":
            # W08-B03.3：规则不可读时即使规则列表为空也不能判为 ok。
            return {
                "status": "unknown",
                "detail": "无法读取 Windows portproxy 转发规则（能力状态 unknown），不能确认无残留转发",
                "issues": [],
                "warnings": [],
            }
        try:
            plan = load_route_manifest(workspace) if workspace is not None else None
        except Exception:  # noqa: BLE001
            plan = None
        if plan is None:
            return {"status": "unknown", "detail": "尚无路由清单，无法核实 WSL 转发", "issues": []}
        expected_ports = sorted(
            {
                int(route.listen_port)
                for route in plan.routes
                if route.scope in ("private", "management", "public")
            }
        )
        # 收集回环后端端口与历史公网保留端口；WSL 转发不得再把这些入口映射到宿主 LAN。
        backend_ports: set[int] = set()
        if registry is not None:
            backend_ports = {int(p) for p in _manifest_host_ports(workspace, registry).values()}
            try:
                from local_webpage_access.visibility_store import active_reservations

                for row in active_reservations(registry):
                    if str(row.get("purpose") or "") == "public":
                        with contextlib.suppress(TypeError, ValueError):
                            reserved_port = int(row.get("port") or 0)
                            # W08 P1：当前有效公网路由端口由 expected_ports 覆盖，
                            # 不得视为残留直连后端转发。
                            if reserved_port and reserved_port not in expected_ports:
                                backend_ports.add(reserved_port)
            except Exception:  # noqa: BLE001
                pass
        issues: list[str] = []
        warnings: list[str] = []
        rules = list(getattr(snapshot, "portproxy_rules", None) or [])
        for rule in rules:
            listen_port = int(getattr(rule, "listen_port", 0) or 0)
            connect_port = int(getattr(rule, "connect_port", 0) or 0)
            if listen_port in backend_ports or connect_port in backend_ports:
                issues.append(
                    f"发现残留直连转发 {getattr(rule, 'listen_address', '')}:{listen_port}"
                    f" -> {getattr(rule, 'connect_address', '')}:{connect_port}"
                )
            elif listen_port not in expected_ports and connect_port not in expected_ports:
                warnings.append(
                    f"发现未对应当前授权路由的转发 {listen_port}->{connect_port}"
                )
        if issues:
            return {
                "status": "fail",
                "detail": "发现残留/非授权 WSL 转发：" + "; ".join(issues[:5]),
                "issues": issues,
                "warnings": warnings,
            }
        missing = [
            port
            for port in expected_ports
            if ("lan" in str(getattr(snapshot, "networking_mode", ""))) is False
            and _matching_forward(snapshot, port) is None
        ]
        if getattr(snapshot, "networking_mode", "") == "mirrored":
            missing = []
        if missing and expected_ports:
            return {
                "status": "warn",
                "detail": "部分 LAN 入口缺少实际 WSL 转发：" + ", ".join(map(str, missing[:8])),
                "issues": [],
                "warnings": warnings,
            }
        return {
            "status": "ok",
            "detail": f"WSL 网络模式 {getattr(snapshot, 'networking_mode', 'unknown')}，实际转发已核实",
            "issues": [],
            "warnings": warnings,
        }

    return check


def build_visibility_probes(
    workspace: Any,
    config: Any,
    registry: Any = None,
    *,
    include_platform: bool = True,
) -> dict[str, Any]:
    """构造与产品入口无关的统一核验探针集合。"""
    gw_running, runtime_loader = _detect_gateway_state(workspace, config)
    host_ports = _manifest_host_ports(workspace, registry)
    probes: dict[str, Any] = {
        "runtime_loader": runtime_loader,
        "listener_checker": None,
        "host_ports": host_ports,
        "host_port_checker": None,
        "gateway_running": gw_running,
        "docker_checker": None,
        "wsl_checker": None,
    }
    new_model = uses_visibility_model(config)
    if gw_running is not None or new_model:
        workspace_root = str(getattr(workspace, "root", workspace) or "") or None
        probes["listener_checker"] = _make_socket_listener_checker(
            workspace_root=workspace_root
        )
        probes["host_port_checker"] = _make_host_port_checker()
    if include_platform and new_model:
        probes["docker_checker"] = _make_docker_visibility_checker(workspace, config, registry)
        probes["wsl_checker"] = _make_wsl_visibility_checker(workspace, config, registry)
    return probes


# ---- verification evidence ---------------------------------------------------


def _listener_result_endpoint(raw_key: Any, endpoints: list[str]) -> str:
    parsed = _parse_endpoint_token(raw_key)
    if parsed is not None:
        return _endpoint_text(*parsed)
    text = str(raw_key or "").strip()
    if text.isdigit():
        matches = [ep for ep in endpoints if ep.rsplit(":", 1)[-1] == text]
        if len(matches) == 1:
            return matches[0]
    return text


def _normalize_endpoint_value(value: Any) -> str:
    if value is True:
        return "ok"
    if value is False:
        return "missing"
    if value is None:
        return "unknown"
    lowered = str(value).strip().lower()
    if lowered in ("ok", "listening", "open", "true", "healthy", "pass"):
        return "ok"
    if lowered in ("missing", "failed", "fail", "closed", "false", "not_listening"):
        return "missing"
    if lowered in ("foreign", "not_caddy"):
        return "foreign"
    return "unknown"


def _listener_evidence_status(
    endpoint_status: dict[str, str],
    *,
    raw_status: str = "",
    missing_tokens: list[str] | None = None,
) -> str:
    values = set(endpoint_status.values())
    if "missing" in values:
        return "missing"
    if "foreign" in values:
        return "foreign"
    if "unknown" in values:
        return "unknown"
    if endpoint_status:
        return "ok" if values == {"ok"} else "unknown"
    if raw_status in ("missing", "failed", "mismatch") or missing_tokens:
        return "missing"
    if raw_status in ("ok", "matched", "listening"):
        return "ok"
    return "unknown"


def _normalize_listener_result(
    result: Any, verification_plan: RoutePlan
) -> dict[str, Any]:
    endpoints = sorted({_route_endpoint(route) for route in verification_plan.routes})
    if result is None:
        return {
            "available": False,
            "status": "unknown",
            "missing": [],
            "error": "未提供监听核实器",
            "endpoints": {},
        }
    if result is True:
        return {
            "available": True,
            "status": "ok",
            "missing": [],
            "error": "",
            "endpoints": {key: "ok" for key in endpoints},
        }
    if result is False:
        return {
            "available": True,
            "status": "missing",
            "missing": list(endpoints),
            "error": "监听核实明确失败",
            "endpoints": {key: "missing" for key in endpoints},
        }
    if isinstance(result, (list, tuple, set)):
        tokens = [str(item) for item in result]
        missing_endpoints = set()
        missing_tokens: list[str] = []
        invalid_tokens: list[str] = []
        for token in tokens:
            parsed = _parse_endpoint_token(token)
            if parsed is not None:
                key = _endpoint_text(*parsed)
                missing_endpoints.add(key)
                missing_tokens.append(key)
            else:
                missing_tokens.append(token)
                invalid_tokens.append(token)
        if invalid_tokens:
            # 非标准/不可解析列表项不能证明未列出的端点健康（W08 P0）。
            endpoint_status = {
                key: ("missing" if key in missing_endpoints else "unknown")
                for key in endpoints
            }
            status = "missing" if missing_endpoints else "unknown"
            return {
                "available": True,
                "status": status,
                "missing": missing_tokens,
                "error": (
                    "监听核验返回无法识别的结果："
                    + ", ".join(invalid_tokens[:3])
                ),
                "endpoints": endpoint_status,
            }
        endpoint_status = {
            key: ("missing" if key in missing_endpoints else "ok") for key in endpoints
        }
        status = "missing" if tokens else "ok"
        return {
            "available": True,
            "status": status,
            "missing": missing_tokens,
            "error": "",
            "endpoints": endpoint_status,
        }
    if isinstance(result, dict):
        # 结构化结果：端点初始为未知，只有明确成功/缺失/第三方占用证据才改变。
        has_structured = any(
            key in result for key in ("missing", "results", "endpoints")
        )
        if has_structured:
            endpoint_status: dict[str, str] = {key: "unknown" for key in endpoints}
            missing_tokens: list[str] = []
            raw_missing = result.get("missing")
            if isinstance(raw_missing, (list, tuple, set)):
                for raw_token in raw_missing:
                    token = str(raw_token)
                    parsed = _parse_endpoint_token(token)
                    if parsed is not None:
                        key = _endpoint_text(*parsed)
                        missing_tokens.append(key)
                        if key in endpoint_status:
                            endpoint_status[key] = "missing"
                    elif token in endpoint_status:
                        missing_tokens.append(token)
                        endpoint_status[token] = "missing"
                    else:
                        missing_tokens.append(token)
            explicit_results: dict[str, Any] = {}
            for result_key in ("results", "endpoints"):
                if isinstance(result.get(result_key), dict):
                    explicit_results.update(result[result_key])
            for raw_key, value in explicit_results.items():
                key = _listener_result_endpoint(raw_key, endpoints)
                status_value = _normalize_endpoint_value(value)
                # 保留核验器额外返回的明确端点结果，供同端点 host_port 复用。
                endpoint_status[key] = status_value
                if status_value == "missing" and key not in missing_tokens:
                    missing_tokens.append(key)
            raw_status = str(result.get("status") or "").strip().lower()
            if (
                not explicit_results
                and raw_status in ("ok", "matched", "listening")
                and not missing_tokens
            ):
                endpoint_status = {key: "ok" for key in endpoints}
            status = _listener_evidence_status(
                endpoint_status,
                raw_status=raw_status,
                missing_tokens=missing_tokens,
            )
            error = str(result.get("error") or result.get("detail") or "")
            if status == "unknown" and not error:
                error = "监听核验状态未知"
            missing_list = [key for key, value in endpoint_status.items() if value == "missing"]
            foreign_list = [key for key, value in endpoint_status.items() if value == "foreign"]
            if status == "foreign" and not missing_list:
                missing_list = foreign_list
            for token in missing_tokens:
                if token not in missing_list and status == "missing":
                    missing_list.append(token)
            return {
                "available": True,
                "status": status,
                "missing": missing_list,
                "error": error if status in ("unknown",) else "",
                "endpoints": endpoint_status,
            }
        # 允许 {endpoint: bool} 或 {"status": ..., "detail": ...}
        if "status" in result:
            raw_status = str(result.get("status") or "").strip().lower()
            if raw_status in ("ok", "matched", "listening"):
                return {
                    "available": True,
                    "status": "ok",
                    "missing": [],
                    "error": "",
                    "endpoints": {key: "ok" for key in endpoints},
                }
            if raw_status in ("missing", "failed", "mismatch"):
                return {
                    "available": True,
                    "status": "missing",
                    "missing": [str(result.get("detail") or "监听核实失败")],
                    "error": str(result.get("detail") or ""),
                    "endpoints": {key: "missing" for key in endpoints},
                }
            return {
                "available": True,
                "status": "unknown",
                "missing": [],
                "error": str(result.get("detail") or "监听核验状态未知"),
                "endpoints": {key: "unknown" for key in endpoints},
            }
        endpoint_status = {key: "unknown" for key in endpoints}
        for raw_key, value in result.items():
            key = _listener_result_endpoint(raw_key, endpoints)
            endpoint_status[key] = _normalize_endpoint_value(value)
        status = _listener_evidence_status(endpoint_status)
        missing = [key for key, value in endpoint_status.items() if value == "missing"]
        foreign = [key for key, value in endpoint_status.items() if value == "foreign"]
        if status == "foreign" and not missing:
            missing = foreign
        return {
            "available": True,
            "status": status,
            "missing": missing,
            "error": "" if status != "unknown" else "监听核验状态未知",
            "endpoints": endpoint_status,
        }
    return {
        "available": False,
        "status": "unknown",
        "missing": [],
        "error": f"无法识别的监听核验结果：{type(result).__name__}",
        "endpoints": {},
    }

def _evaluate_listeners(
    listener_checker: Callable[[Any], Any] | None,
    verification_plan: RoutePlan,
) -> dict[str, Any]:
    if listener_checker is None:
        return _normalize_listener_result(None, verification_plan)
    if not callable(listener_checker):
        # 允许直接传入布尔/列表等核验结果；False 明确失败，None/不支持值未知。
        if isinstance(
            listener_checker, (bool, list, tuple, set, dict, str)
        ):
            return _normalize_listener_result(listener_checker, verification_plan)
        return _normalize_listener_result(object(), verification_plan)
    try:
        result = listener_checker(verification_plan)
    except Exception as exc:  # noqa: BLE001
        return {
            "available": False,
            "status": "unknown",
            "missing": [],
            "error": f"监听核实失败：{exc}",
            "endpoints": {},
        }
    return _normalize_listener_result(result, verification_plan)


def _scope_required_listener_evidence(
    listener_evidence: dict[str, Any], required_plan: RoutePlan | None
) -> dict[str, Any]:
    """W08-B07.1：仅以当前路由清单的必需监听作为全局监听健康结论。

    残留历史端点（应关闭）仍保留在完整 endpoints 证据中供实例撤回判定，
    但它们的缺失/占用不得污染全局 doctor listeners 或其他实例。
    """
    endpoints_map = dict(listener_evidence.get("endpoints") or {})
    required = (
        sorted({_route_endpoint(route) for route in required_plan.routes})
        if required_plan is not None
        else []
    )
    available = bool(listener_evidence.get("available"))
    if not available:
        return {
            **listener_evidence,
            "status": "unknown",
            "missing": [],
            "endpoints": {key: "unknown" for key in required},
            "requiredEndpoints": required,
            "residualEndpoints": sorted(set(endpoints_map) - set(required)),
        }
    scoped = {key: str(endpoints_map.get(key) or "unknown") for key in required}
    if not required:
        original_status = str(listener_evidence.get("status") or "unknown")
        original_error = str(listener_evidence.get("error") or "").strip()
        original_missing = [str(item) for item in (listener_evidence.get("missing") or [])]
        if original_status == "ok":
            status = "ok"
        elif original_status in ("unknown", "foreign"):
            status = original_status
        elif original_status == "missing":
            # 没有必需监听时，只有“缺失项都是可解析的非必需端点且无错误”才算健康；
            # 无法归属的失败（仅文字说明）或未识别的状态值不得洗白成 ok。
            status = (
                "ok"
                if original_missing
                and not original_error
                and all(_parse_endpoint_token(token) is not None for token in original_missing)
                else "missing"
            )
        else:
            status = "unknown"
        missing = [] if status == "ok" else original_missing
    else:
        status = _listener_evidence_status(scoped)
        if status == "missing":
            missing = [key for key in required if scoped.get(key) == "missing"]
        elif status == "foreign":
            missing = [key for key in required if scoped.get(key) == "foreign"]
        else:
            missing = []
    return {
        **listener_evidence,
        "status": status,
        "missing": missing,
        "endpoints": scoped,
        "requiredEndpoints": required,
        "residualEndpoints": sorted(set(endpoints_map) - set(required)),
    }


def transient_runtime_error(exc: BaseException) -> bool:
    """仅标记可恢复的管理接口传输故障，不按错误文本猜测。"""
    from http.client import IncompleteRead
    from urllib.error import HTTPError, URLError

    if isinstance(exc, HTTPError):
        return exc.code in (502, 503, 504)
    if isinstance(exc, URLError):
        exc = exc.reason
    return isinstance(exc, (ConnectionError, TimeoutError, IncompleteRead))


def _evaluate_runtime(
    runtime_loader: Callable[[], Any] | None,
    plan: RoutePlan | None,
    gateway_running: bool | None,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "not_configured" if plan is None else "unknown",
        "verified": False,
        "detail": "",
        "actual": None,
        "diagnostics": None,
        "error": "",
        "gatewayRunning": gateway_running,
    }
    if plan is None:
        base["detail"] = "尚未生成路由清单"
        return base
    if gateway_running is False:
        base["status"] = "not_running"
        base["detail"] = "网关进程未运行，不能确认路由已生效"
        return base
    if runtime_loader is None:
        base["status"] = "unknown"
        base["detail"] = "未提供运行配置核实器"
        return base
    try:
        actual = runtime_loader()
    except Exception as exc:  # noqa: BLE001
        base["status"] = "unknown"
        base["retryable"] = transient_runtime_error(exc)
        base["detail"] = f"读取运行配置失败：{exc}"
        base["error"] = str(exc)
        return base
    try:
        diagnostics = runtime_config_diagnostics(actual, plan)
        matched = bool(diagnostics.get("matched"))
        detail = str(diagnostics.get("detail") or "")
    except Exception as exc:  # noqa: BLE001
        base["status"] = "unknown"
        base["detail"] = f"核对运行配置失败：{exc}"
        base["error"] = str(exc)
        base["actual"] = actual
        return base
    base.update(
        {
            "status": "matched" if matched else "mismatch",
            "verified": matched,
            "detail": detail,
            "actual": actual,
            "diagnostics": diagnostics,
        }
    )
    return base


def _listener_status_for_endpoint(
    listener_evidence: dict[str, Any], host: str, port: int
) -> str:
    if not listener_evidence.get("available"):
        return "unknown"
    key = _endpoint_text(host, port)
    endpoints = listener_evidence.get("endpoints") or {}
    if key in endpoints:
        return str(endpoints[key])
    # 监听器返回了明确失败但未能对应到具体地址时，不得当作已核实。
    if listener_evidence.get("status") == "missing":
        for token in listener_evidence.get("missing") or []:
            parsed = _parse_endpoint_token(token)
            if parsed is not None and _endpoint_text(*parsed) == key:
                return "missing"
        if not endpoints:
            return "missing"
    return "unknown"


def _runtime_status_for_endpoint(
    runtime_evidence: dict[str, Any], host: str, port: int
) -> tuple[str, str]:
    status = runtime_evidence.get("status")
    if status == "not_running":
        return "not_running", str(runtime_evidence.get("detail") or "网关进程未运行")
    if status in ("unknown", "not_configured"):
        return "unknown", str(runtime_evidence.get("detail") or "")
    key = _endpoint_text(host, port)
    diagnostics = runtime_evidence.get("diagnostics") or {}
    listeners = diagnostics.get("listeners") if isinstance(diagnostics, dict) else None
    if isinstance(listeners, dict):
        entry = listeners.get(key)
        if not isinstance(entry, dict):
            for raw_key, raw_entry in listeners.items():
                parsed = _parse_endpoint_token(raw_key)
                if parsed is not None and _endpoint_text(*parsed) == key:
                    entry = raw_entry
                    break
        if isinstance(entry, dict):
            if entry.get("matched"):
                return "matched", ""
            return "mismatch", str(entry.get("detail") or runtime_evidence.get("detail") or "")
        # 该监听不在清单中（例如残留旧入口），尝试直接从结构化运行配置核实。
        actual = runtime_evidence.get("actual")
        if isinstance(actual, dict):
            present = _runtime_listener_present(actual, host, port)
            if present is True:
                return "residual_listener", f"运行配置仍包含旧监听 {key}"
            if present is False:
                return "matched", ""
        return "unknown", str(runtime_evidence.get("detail") or "")
    if status == "matched":
        return "matched", ""
    if status == "mismatch":
        return "mismatch", str(runtime_evidence.get("detail") or "")
    return "unknown", str(runtime_evidence.get("detail") or "")


def _scope_runtime_evidence_to_routes(
    runtime_evidence: dict[str, Any], routes: list[RouteEntry]
) -> dict[str, Any]:
    """W08-B07.3：按实例所属监听收窄运行配置诊断，隔离其他实例的故障。

    * 整个运行配置读取失败/未运行/全局结构异常且无法归因时，继续继承全局；
    * 仅其他实例监听（含 TLS 主体缺失）异常时，本实例保持 matched；
    * 本实例监听自身不匹配时，只返回本实例的 mismatch 详情。
    """
    if runtime_evidence.get("status") != "mismatch":
        return runtime_evidence
    diagnostics = runtime_evidence.get("diagnostics")
    if not isinstance(diagnostics, dict):
        return runtime_evidence
    unattributable = diagnostics.get("unattributableIssues")
    if not isinstance(unattributable, list):
        return runtime_evidence
    if unattributable:
        return runtime_evidence
    mismatched: list[str] = []
    for route in routes:
        state, detail = _runtime_status_for_endpoint(
            runtime_evidence, route.listen_host, route.listen_port
        )
        if state == "mismatch":
            label = _endpoint_text(route.listen_host, route.listen_port)
            mismatched.append(detail or f"监听 {label} 运行配置不匹配")
        elif state != "matched":
            # 自身监听无法确定时保守继承全局异常。
            return runtime_evidence
    if mismatched:
        return {
            **runtime_evidence,
            "status": "mismatch",
            "verified": False,
            "detail": "；".join(dict.fromkeys(mismatched)),
        }
    own_keys = {
        _endpoint_text(route.listen_host, route.listen_port) for route in routes
    }
    listeners = diagnostics.get("listeners")
    scoped_listeners = (
        {
            str(key): value
            for key, value in listeners.items()
            if _listener_result_endpoint(key, list(own_keys)) in own_keys
        }
        if isinstance(listeners, dict)
        else {}
    )
    return {
        **runtime_evidence,
        "status": "matched",
        "verified": True,
        "detail": "",
        "diagnostics": {
            "matched": True,
            "detail": "",
            "listeners": scoped_listeners,
            "globalIssues": [],
            "unattributableIssues": [],
        },
    }


def _runtime_residual_state(
    runtime_evidence: dict[str, Any], host: str, port: int
) -> str:
    """判断旧公网绑定在运行配置中是否仍存在：open / closed / unknown。"""
    status = runtime_evidence.get("status")
    if status == "not_running":
        return "closed"
    if status in ("unknown", "not_configured"):
        return "unknown"
    actual = runtime_evidence.get("actual")
    if isinstance(actual, dict) and ("apps" in actual or not actual):
        present = _runtime_listener_present(actual, host, port)
        if present is True:
            return "open"
        if present is False:
            return "closed"
        return "unknown"
    if status == "matched":
        return "closed"
    return "unknown"


def _normalize_host_port_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict):
        status = str(result.get("status") or "unknown").lower()
        if status in ("ok", "listening", "open", "true"):
            return {"status": "ok", "detail": str(result.get("detail") or "")}
        if status in ("missing", "not_listening", "closed", "false"):
            return {"status": "missing", "detail": str(result.get("detail") or "")}
        return {"status": "unknown", "detail": str(result.get("detail") or "")}
    if result is True:
        return {"status": "ok", "detail": ""}
    if result is False:
        return {"status": "missing", "detail": ""}
    return {"status": "unknown", "detail": str(result) if result is not None else ""}


def _call_host_port_checker(checker: Any, instance_id: str, port: int) -> Any:
    if callable(checker):
        try:
            return checker(instance_id, port)
        except TypeError:
            try:
                return checker(port)
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None
    if isinstance(checker, dict):
        if instance_id in checker:
            return checker[instance_id]
        if port in checker:
            return checker[port]
        if str(port) in checker:
            return checker[str(port)]
    return None


# ---- instance materials & snapshot computation ------------------------------


def _plan_from_dict(raw: Any) -> RoutePlan | None:
    if isinstance(raw, RoutePlan):
        return raw
    if not isinstance(raw, dict):
        return None
    try:
        return RoutePlan.from_dict(raw)
    except Exception:  # noqa: BLE001
        return None


def _merge_operations(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按操作 ID 去重，同一更新时间保留查询返回的顺序（新行在前）。"""
    by_id: dict[str, dict[str, Any]] = {}
    for group in groups:
        for op in group:
            by_id.setdefault(str(op["operation_id"]), op)
    return sorted(
        by_id.values(),
        key=lambda op: str(op.get("updated_at") or op.get("created_at") or ""),
        reverse=True,
    )


def _load_operation_history(
    registry: Any, *, instance_id: str | None = None, limit: int = 500
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    """最近历史有上限，影响撤回确认的未完成操作必须单独查全。"""
    error = None
    try:
        recent = list_operations(registry, instance_id=instance_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        recent = []
        error = str(exc)
    try:
        unfinished = list_unfinished_operations(registry, instance_id=instance_id)
    except Exception as exc:  # noqa: BLE001
        error = error or str(exc)
        unfinished = [op for op in recent if op.get("status") in ("pending", "running")]
    return _merge_operations(recent, unfinished), unfinished, error


def _instance_operations(
    operations: list[dict[str, Any]], instance_id: str, identity: str
) -> list[dict[str, Any]]:
    result = []
    for op in operations:
        if str(op.get("instance_id") or "") != instance_id:
            continue
        op_identity = op.get("instance_identity")
        if op_identity and identity and str(op_identity) != identity:
            continue
        result.append(op)
    return result


def _build_instance_materials(
    instance_id: str,
    identity: str,
    state: dict[str, Any],
    *,
    grants_history: list[dict[str, Any]],
    manifest_plan: RoutePlan | None,
    applied_plan: RoutePlan | None,
    reservations: list[dict[str, Any]],
    operations: list[dict[str, Any]],
    reservations_unavailable: bool = False,
) -> dict[str, Any]:
    active_grants = [
        g
        for g in grants_history
        if g.get("instance_id") == instance_id
        and g.get("instance_identity") == identity
        and g.get("status") in ("active", "pending", "revoking")
    ]
    # W08-2：只有 active 公网授权才算当前授权；pending（尚未应用）与
    # revoking（撤回中）绝不能被当成就绪公网路由并推荐链接。
    public_grants = [
        g for g in active_grants if g.get("scope") == "public"
    ]
    public_grant = next(
        (g for g in public_grants if g.get("status") == "active"), None
    )
    pending_public_grant = next(
        (g for g in public_grants if g.get("status") == "pending"), None
    )
    revoking_public_grant = next(
        (g for g in public_grants if g.get("status") == "revoking"), None
    )
    private_scopes = sorted(
        g["scope"]
        for g in active_grants
        if g.get("scope") in ("lan", "tailscale") and g.get("status") == "active"
    )
    owner_routes = (
        [r for r in manifest_plan.routes if r.instance_identity == identity]
        if manifest_plan is not None
        else []
    )
    public_routes = [r for r in owner_routes if r.scope == "public"]
    private_routes = [r for r in owner_routes if r.scope == "private"]
    matching_route = bool(
        public_grant is not None
        and manifest_plan is not None
        and any(_route_matches_grant(r, public_grant, identity) for r in manifest_plan.routes)
    )
    unauthorized_routes = [
        r
        for r in public_routes
        if public_grant is None or not _route_matches_grant(r, public_grant, identity)
    ]
    revoked_public_grants = [
        g
        for g in grants_history
        if g.get("instance_id") == instance_id
        and g.get("instance_identity") == identity
        and g.get("scope") == "public"
        and g.get("status") == "revoked"
    ]
    instance_reservations = [
        r
        for r in reservations
        if (
            r.get("instance_id") == instance_id
            or r.get("instance_identity") == identity
        )
        and (
            not r.get("instance_identity")
            or r.get("instance_identity") == identity
        )
    ]
    identity_ops = _instance_operations(operations, instance_id, identity)
    unfinished = [
        op
        for op in identity_ops
        if op.get("status") in ("pending", "running")
        and (not op.get("instance_identity") or op.get("instance_identity") == identity)
    ]

    residual_bindings: list[dict[str, Any]] = []
    seen_bindings: set[tuple[str, int, str]] = set()
    # 当前清单中由其他实例身份合法占用的公网端点仅豁免本实例历史撤回记录：
    # 必须同时满足（1）其他实例身份在 registry 中持有该端点的 active public grant，
    # （2）本实例在该端点上不存在未释放的 reserved 公网保留；
    # 严禁豁免 public_reservation / active / pending / revoking / route_manifest / applied_plan。
    _FOREIGN_REUSE_EXEMPT_SOURCES = frozenset(
        {"revoked_grant", "operation_binding", "operation_previous_binding"}
    )
    active_foreign_public_grants: set[tuple[str, int, str]] = {
        (
            _normalize_host(str(g.get("listen_host") or "")),
            int(g.get("listen_port") or 0),
            str(g.get("instance_identity") or ""),
        )
        for g in grants_history
        if g.get("scope") == "public"
        and g.get("status") == "active"
        and g.get("instance_identity")
        and g.get("instance_identity") != identity
        and int(g.get("listen_port") or 0) > 0
    }
    own_reserved_public_endpoints: set[tuple[str, int]] = {
        (
            _normalize_host(str(r.get("listen_host") or "")),
            int(r.get("port") or 0),
        )
        for r in instance_reservations
        if str(r.get("purpose") or "") == "public"
        and str(r.get("state") or "reserved") == "reserved"
        and int(r.get("port") or 0) > 0
    }
    foreign_public_endpoints: set[tuple[str, int]] = set()
    reused_endpoints: set[tuple[str, int]] = set()
    if manifest_plan is not None and not reservations_unavailable:
        for route in manifest_plan.routes:
            if route.scope != "public":
                continue
            if route.instance_identity and route.instance_identity != identity:
                ep = (_normalize_host(route.listen_host), int(route.listen_port))
                if (
                    (ep[0], ep[1], str(route.instance_identity)) in active_foreign_public_grants
                    and ep not in own_reserved_public_endpoints
                ):
                    foreign_public_endpoints.add(ep)

    def add_binding(
        host: Any,
        port: Any,
        *,
        source: str,
        protocol: str = "http",
        address_family: str | None = None,
        mode: str | None = None,
    ) -> None:
        raw_host = str(host or "").strip()
        try:
            port_int = int(port or 0)
        except (TypeError, ValueError):
            port_int = 0
        if not raw_host or port_int <= 0:
            return
        endpoint_key = (_normalize_host(raw_host), port_int)
        if source in _FOREIGN_REUSE_EXEMPT_SOURCES and endpoint_key in foreign_public_endpoints:
            reused_endpoints.add(endpoint_key)
            return
        key = (endpoint_key[0], port_int, source)
        if key in seen_bindings:
            return
        seen_bindings.add(key)
        residual_bindings.append(
            {
                "host": raw_host,
                "port": port_int,
                "source": source,
                "protocol": str(protocol or "http").strip().lower(),
                "address_family": address_family
                or ("ipv6" if ":" in raw_host else "ipv4"),
                "mode": mode or "direct",
            }
        )

    if public_grant is not None:
        add_binding(
            public_grant.get("listen_host"),
            public_grant.get("listen_port"),
            source="active_grant",
            protocol=str(public_grant.get("protocol") or "http"),
            address_family=public_grant.get("address_family"),
            mode=public_grant.get("public_mode"),
        )
    if pending_public_grant is not None:
        add_binding(
            pending_public_grant.get("listen_host"),
            pending_public_grant.get("listen_port"),
            source="pending_grant",
            protocol=str(pending_public_grant.get("protocol") or "http"),
            address_family=pending_public_grant.get("address_family"),
            mode=pending_public_grant.get("public_mode"),
        )
    if revoking_public_grant is not None:
        add_binding(
            revoking_public_grant.get("listen_host"),
            revoking_public_grant.get("listen_port"),
            source="revoking_grant",
            protocol=str(revoking_public_grant.get("protocol") or "http"),
            address_family=revoking_public_grant.get("address_family"),
            mode=revoking_public_grant.get("public_mode"),
        )
    for route in public_routes:
        add_binding(
            route.listen_host,
            route.listen_port,
            source="route_manifest_public",
            protocol=route.protocol,
            address_family=route.address_family,
            mode=route.access_mode,
        )
    if applied_plan is not None:
        for route in applied_plan.routes:
            if route.scope != "public":
                continue
            # 同名重建会生成新 identity；旧 identity 的历史路由不属于当前实例。
            if route.instance_identity and route.instance_identity != identity:
                continue
            if route.instance_id and route.instance_id != instance_id:
                continue
            add_binding(
                route.listen_host,
                route.listen_port,
                source="applied_plan_public",
                protocol=route.protocol,
                address_family=route.address_family,
                mode=route.access_mode,
            )
    for grant in revoked_public_grants:
        add_binding(
            grant.get("listen_host"),
            grant.get("listen_port"),
            source="revoked_grant",
            protocol=str(grant.get("protocol") or "http"),
            address_family=grant.get("address_family"),
            mode=grant.get("public_mode"),
        )
    if state.get("public_mode"):
        for grant in reversed(revoked_public_grants):
            add_binding(
                grant.get("listen_host"),
                grant.get("listen_port"),
                source="identity_public_mode",
                protocol=str(grant.get("protocol") or "http"),
                address_family=grant.get("address_family"),
                mode=grant.get("public_mode"),
            )
    for reservation in instance_reservations:
        if str(reservation.get("purpose") or "") != "public":
            continue
        add_binding(
            reservation.get("listen_host"),
            reservation.get("port"),
            source="public_reservation",
            address_family=reservation.get("address_family"),
        )
    for op in identity_ops:
        payload = op.get("payload") if isinstance(op.get("payload"), dict) else {}
        binding = payload.get("public_binding")
        if isinstance(binding, dict):
            add_binding(
                binding.get("listen_host") or binding.get("listenHost"),
                binding.get("listen_port") or binding.get("listenPort"),
                source="operation_binding",
                address_family=binding.get("address_family") or binding.get("addressFamily"),
            )
        previous = payload.get("previous_binding")
        if isinstance(previous, dict):
            add_binding(
                previous.get("listen_host") or previous.get("listenHost"),
                previous.get("listen_port") or previous.get("listenPort"),
                source="operation_previous_binding",
                address_family=previous.get("address_family") or previous.get("addressFamily"),
            )

    def _nonempty_binding(value: Any) -> bool:
        return isinstance(value, dict) and bool(value)

    has_public_operation = any(
        (
            isinstance(op.get("payload"), dict)
            and (
                _nonempty_binding((op.get("payload") or {}).get("public_binding"))
                or _nonempty_binding(
                    ((op.get("payload") or {}).get("requested") or {}).get("public")
                )
                or _nonempty_binding((op.get("payload") or {}).get("previous_binding"))
            )
        )
        for op in identity_ops
    )
    has_public_history = bool(
        public_grant is not None
        or pending_public_grant is not None
        or revoking_public_grant is not None
        or revoked_public_grants
        or public_routes
        or state.get("public_mode")
        or any(str(r.get("purpose") or "") == "public" for r in instance_reservations)
        or any(r for r in residual_bindings if r["source"] in ("applied_plan_public", "operation_binding", "operation_previous_binding"))
        or has_public_operation
    )
    return {
        "instanceId": instance_id,
        "identity": identity,
        "identityState": str(state.get("state") or "active"),
        "state": state,
        "activeGrants": active_grants,
        "publicGrant": public_grant,
        "pendingPublicGrant": pending_public_grant,
        "revokingPublicGrant": revoking_public_grant,
        "privateScopes": private_scopes,
        "httpShareScopes": [
            scope
            for scope in (state.get("http_share_scopes") or [])
            if scope in private_scopes
        ],
        "httpShareScopesCorrupt": bool(state.get("http_share_scopes_corrupt")),
        "ownerRoutes": owner_routes,
        "publicRoutes": public_routes,
        "privateRoutes": private_routes,
        "matchingRoute": matching_route,
        "unauthorizedRoutes": unauthorized_routes,
        "residualBindings": residual_bindings,
        "reusedEndpoints": sorted(reused_endpoints),
        "hasPublicHistory": has_public_history,
        "reservations": instance_reservations,
        "reservationsUnavailable": reservations_unavailable,
        "unfinished": unfinished,
        "identityOperations": identity_ops,
    }


def _public_revoke_failed(
    materials: dict[str, Any], apply_state: dict[str, Any] | None
) -> tuple[bool, str]:
    fail_stages = {
        "withdraw_failed",
        "withdraw_retry",
        "retract_failed",
        "retract_verify_failed",
        "retract_persist_failed",
    }
    ops = list(materials.get("identityOperations") or [])
    ops.sort(
        key=lambda op: str(op.get("updated_at") or op.get("created_at") or ""),
        reverse=True,
    )
    # 操作按新到旧检查：重试撤回成功后，历史失败记录不得永久锁死状态机。
    latest_success: dict[str, Any] | None = None
    for op in ops:
        status = str(op.get("status") or "")
        if status == "succeeded":
            latest_success = op
            break
    apply_stage = str((apply_state or {}).get("stage") or "")
    superseded_by_success = False
    if apply_stage in fail_stages and latest_success is not None:
        apply_time = str((apply_state or {}).get("updated_at") or "")
        success_time = str(
            latest_success.get("updated_at")
            or latest_success.get("created_at")
            or ""
        )
        if apply_time and success_time and success_time >= apply_time:
            superseded_by_success = True
    if apply_stage in fail_stages and not superseded_by_success:
        return True, f"上次公网撤回失败（阶段 {apply_stage}）"
    for op in ops:
        status = str(op.get("status") or "")
        op_stage = str(op.get("stage") or "")
        if status == "succeeded":
            # 最近的终态成功记录已覆盖此前失败。
            return False, ""
        if status in ("pending", "running"):
            # 更新的操作尚未结束：交给未完成操作分支处理，不沿用旧失败。
            return False, ""
        if status in ("failed", "rejected", "rolled_back") and op_stage in {
            "retract_failed",
            "retract_verify_failed",
            "retract_persist_failed",
            "withdraw_failed",
            "withdraw_retry",
            "rollback_failed",
            "rollback_unknown",
        }:
            return True, f"操作 {op.get('operation_id')} 撤回失败（{op_stage}）"
    return False, ""



def _recommended_urls(entry: dict[str, Any]) -> list[dict[str, Any]]:
    urls: list[dict[str, Any]] = []
    loop = entry.get("loopbackUrl")
    if loop:
        urls.append({"kind": "loopback", "url": loop, "authorized": True, "internet": False})
    for route in entry.get("routes", []):
        if route.get("scope") == "private":
            host = str(route.get("listenHost") or "").strip("[]")
            port = route.get("listenPort")
            mode = str(route.get("accessMode") or "")
            if not host or not port or mode not in ("lan", "tailscale"):
                continue
            protocol = str(route.get("protocol") or "http").lower()
            is_http_share = bool(
                entry.get("tlsEnabled")
                and protocol == "http"
                and mode in (entry.get("httpShareScopes") or [])
            )
            scheme = "https" if protocol == "https" else "http"
            host_text = f"[{host}]" if ":" in host else host
            aliases = [str(a) for a in (route.get("aliases") or []) if a]
            suffix = f"/{aliases[0]}/" if aliases else "/"
            base_note = (
                f"仅别名路径 /{aliases[0]}/ 可用，根路径 / 返回 404"
                if aliases
                else "私网专用入口（独立网关端口）"
            )
            if is_http_share:
                note = "额外私网 HTTP 明文分享入口（HTTPS 主入口仍保留）；" + base_note
                urls.append(
                    {
                        "kind": f"http-share-{mode}",
                        "url": f"{scheme}://{host_text}:{port}{suffix}",
                        "authorized": True,
                        "internet": False,
                        "protocol": "http",
                        "scope": mode,
                        "addressFamily": route.get("addressFamily"),
                        "note": note,
                    }
                )
            else:
                urls.append(
                    {
                        "kind": f"private-{mode}",
                        "url": f"{scheme}://{host_text}:{port}{suffix}",
                        "authorized": True,
                        "internet": False,
                        "protocol": protocol,
                        "scope": mode,
                        "addressFamily": route.get("addressFamily"),
                        "note": base_note,
                    }
                )
            continue
        if route.get("scope") == "public":
            host = str(route.get("listenHost") or "").strip("[]")
            port = route.get("listenPort")
            if not host or not port:
                continue
            host_text = f"[{host}]" if ":" in host else host
            scheme = "https" if str(route.get("protocol") or "http").lower() == "https" else "http"
            aliases = [str(a) for a in (route.get("aliases") or []) if a]
            suffix = f"/{aliases[0]}/" if aliases else ""
            alias_note = (
                f"仅别名路径 /{aliases[0]}/ 可用，根路径 / 返回 404"
                if aliases
                else ""
            )
            if route.get("accessMode") == "loopback":
                note = "仅回环回源地址，供运维代理/隧道使用；不是互联网链接"
                if alias_note:
                    note += "；" + alias_note
                urls.append(
                    {
                        "kind": "public-loopback",
                        "url": f"{scheme}://{host_text}:{port}{suffix}",
                        "authorized": True,
                        "internet": False,
                        "note": note,
                    }
                )
            else:
                note = f"直接监听地址；不保证外部网络可达，实际协议 {scheme}"
                if alias_note:
                    note += "；" + alias_note
                urls.append(
                    {
                        "kind": "public-direct",
                        "url": f"{scheme}://{host_text}:{port}{suffix}",
                        "authorized": True,
                        "internet": False,
                        "note": note,
                    }
                )
    def _url_order(item: dict[str, Any]) -> int:
        kind = str(item.get("kind") or "")
        if kind == "loopback":
            return 0
        if kind.startswith("http-share-"):
            return 2
        return 1

    urls.sort(key=_url_order)
    return urls


def _binding_listener_state(
    listener_evidence: dict[str, Any], binding: dict[str, Any]
) -> str:
    status = _listener_status_for_endpoint(
        listener_evidence, str(binding.get("host") or ""), int(binding.get("port") or 0)
    )
    if status in ("ok", "foreign"):
        return "open"
    if status == "missing":
        return "closed"
    return "unknown"


def _instance_snapshot_from_materials(
    materials: dict[str, Any],
    *,
    manifest_plan: RoutePlan | None,
    apply_state: dict[str, Any] | None,
    runtime_evidence: dict[str, Any],
    listener_evidence: dict[str, Any],
    host_port: int | None,
    host_port_evidence: dict[str, Any] | None,
    gateway_running: bool | None,
    workspace_root: str | None = None,
    required_listener_evidence: dict[str, Any],
    operations_unavailable: bool,
    reservations_unavailable: bool | None = None,
    default_lan_networks: list[str] | None = None,
    tls_enabled_flag: bool = False,
    instance_stopped: bool = False,
) -> dict[str, Any]:
    if reservations_unavailable is None:
        reservations_unavailable = bool(materials.get("reservationsUnavailable"))
    instance_id = materials["instanceId"]
    identity = materials["identity"]
    state = materials["state"]
    public_grant = materials["publicGrant"]
    private_scopes = materials["privateScopes"]
    http_share_scopes = list(materials.get("httpShareScopes") or [])
    http_share_corrupt = bool(materials.get("httpShareScopesCorrupt"))
    owner_routes = materials["ownerRoutes"]
    # 旧身份没有新持有者的路由。收窄诊断之前先独立核对每个复用端点。
    unverified_reuse = [
        _endpoint_text(host, port)
        for host, port in materials["reusedEndpoints"]
        if _runtime_status_for_endpoint(runtime_evidence, host, port)[0] != "matched"
        or _listener_status_for_endpoint(listener_evidence, host, port) != "ok"
    ]
    workspace_runtime_matched = runtime_evidence.get("status") == "matched"
    runtime_evidence = _scope_runtime_evidence_to_routes(runtime_evidence, owner_routes)
    unauthorized_routes = materials["unauthorizedRoutes"]
    matching_route = materials["matchingRoute"]
    residual_bindings = materials["residualBindings"]
    unfinished = materials["unfinished"]
    loopback_url = f"http://127.0.0.1:{int(host_port)}/" if host_port else None
    apply_status = (apply_state or {}).get("status") if apply_state else None
    apply_error = (apply_state or {}).get("error") if apply_state else None
    block_reuse = bool((apply_state or {}).get("block_reuse")) if apply_state else False

    routes_payload = [_route_dict(route) for route in owner_routes]

    # 实例级运行配置与监听证据（共享结果按 endpoint 归因，避免单实例故障扩散）。
    instance_runtime_status = str(runtime_evidence.get("status") or "unknown")
    instance_runtime_detail = str(runtime_evidence.get("detail") or "")
    listener_status = "unknown"
    listener_missing: list[str] = []
    public_binding: tuple[str, int] | None = None
    if public_grant is not None:
        host = str(public_grant.get("listen_host") or "")
        port = 0
        with contextlib.suppress(TypeError, ValueError):
            port = int(public_grant.get("listen_port") or 0)
        if host and port > 0:
            public_binding = (host, port)
    if public_binding is not None:
        host, port = public_binding
        rt_state, rt_detail = _runtime_status_for_endpoint(runtime_evidence, host, port)
        instance_runtime_status = rt_state if rt_state in ("matched", "mismatch", "unknown", "not_running") else ("matched" if rt_state == "matched" else "unknown")
        if rt_detail:
            instance_runtime_detail = rt_detail
        listener_state = _listener_status_for_endpoint(listener_evidence, host, port)
        if listener_state == "ok":
            listener_status = "ok"
        elif listener_state == "missing":
            listener_status = "missing"
            listener_missing = [_endpoint_text(host, port)]
        elif listener_state == "foreign":
            listener_status = "foreign"
            listener_missing = [_endpoint_text(host, port)]
        else:
            listener_status = "unknown"
    elif public_grant is None:
        # 无活动公网授权时，实例级运行时状态沿用整体结果。
        instance_runtime_status = str(runtime_evidence.get("status") or "unknown")
        if instance_runtime_status == "matched" and not apply_state:
            # 保留整体状态语义；清理判定另外使用残留绑定。
            pass

    host_port_evidence = host_port_evidence or {}
    host_port_status = str(host_port_evidence.get("status") or "unknown")

    possibly_public = False
    alias_only = False
    status = "unknown"
    reason = ""
    if public_grant is None:
        identity_state = str(state.get("state") or "active")
        history = bool(materials["hasPublicHistory"])
        apply_uncertain = bool(
            apply_state
            and (
                block_reuse
                or apply_status in ("unknown", "failed", "rolled_back")
                or str(apply_state.get("stage") or "")
                in {
                    "rollback_failed",
                    "rollback_unknown",
                    "recovery_required",
                    "withdraw_failed",
                    "withdraw_retry",
                    "retract_failed",
                    "retract_verify_failed",
                    "retract_persist_failed",
                }
            )
        )
        runtime_anomaly = bool(
            runtime_evidence.get("status") == "mismatch"
            or (
                runtime_evidence.get("status") == "unknown"
                and str(runtime_evidence.get("error") or "").strip()
            )
        )
        # 只核对本实例使用的必需监听，共用端点故障影响所有使用者。
        # 历史端点仍按完整证据逐一核对，无法归属的全局核验失败保持未知。
        endpoints = required_listener_evidence.get("endpoints")
        if required_listener_evidence.get("available") and endpoints:
            listener_anomaly = any(
                endpoints.get(_route_endpoint(route)) != "ok" for route in owner_routes
            )
        else:
            listener_error = str(required_listener_evidence.get("error") or "").strip()
            listener_anomaly = bool(
                (
                    required_listener_evidence.get("available")
                    and required_listener_evidence.get("status") != "ok"
                )
                or (listener_error and "未提供监听核实器" not in listener_error)
            )
        if not history:
            if identity_state in (
                "retracted_pending",
                "recovery_required",
                "migrating",
            ):
                history = True
        if not history:
            # W08：没有公网历史时也不能在应用/运行配置/监听核验异常时
            # 断言“未公开”；这些异常优先返回未知并保留风险标记。
            # 纯别名墓碑没有可监听的端口。只有完整证据证明没有公网历史、
            # 绑定和在途操作时才排除，不能掩盖撤回失败或证据读取错误。
            alias_only = (
                identity_state == "deleted"
                and not host_port and not owner_routes and not unauthorized_routes
                and not residual_bindings and not materials["reusedEndpoints"]
                and not materials.get("pendingPublicGrant")
                and not unfinished and not operations_unavailable and not reservations_unavailable
                and not apply_uncertain and not private_scopes and not http_share_scopes
                and bool(materials["reservations"])
                and all(
                    r.get("purpose") == "alias" and not r.get("listen_host")
                    and r.get("port") == 0 and r.get("alias")
                    for r in materials["reservations"]
                )
            )
            if alias_only:
                status = "not_published"
                reason = "实例已删除，仅保留别名，无公网授权或监听记录"
            elif apply_uncertain:
                status = "unknown"
                reason = "上次网关应用/回滚/撤回结果未知，不能确认公网未公开"
                possibly_public = True
            elif runtime_anomaly:
                status = "unknown"
                reason = "运行配置与期望不一致或读取失败，不能确认公网未公开"
                possibly_public = True
            elif listener_anomaly:
                status = "unknown"
                reason = "实际监听核实失败，不能确认公网未公开"
                possibly_public = True
            else:
                status = "not_published"
                reason = "未授权公网入口（本机回环与已授权私网除外）"
                possibly_public = False
        else:
            apply_unknown = (
                apply_status == "unknown"
                or block_reuse
                or str((apply_state or {}).get("stage") or "")
                in {"rollback_failed", "rollback_unknown", "recovery_required"}
            )
            revoke_failed, revoke_detail = _public_revoke_failed(materials, apply_state)
            # 判定残留监听：监听证据 + 运行配置证据。
            open_endpoints: list[str] = []
            unknown_endpoints = list(unverified_reuse)
            for binding in residual_bindings:
                listener_state = _binding_listener_state(listener_evidence, binding)
                runtime_state = _runtime_residual_state(
                    runtime_evidence, binding["host"], binding["port"]
                )
                label = _endpoint_text(binding["host"], binding["port"])
                if listener_state in ("open", "foreign") or runtime_state == "open":
                    open_endpoints.append(label)
                elif listener_state == "unknown" or runtime_state == "unknown":
                    unknown_endpoints.append(label)
            pending_public = materials.get("pendingPublicGrant")
            revoking_public = materials.get("revokingPublicGrant")
            if identity_state == "recovery_required":
                status = "unknown"
                reason = "实例可见范围身份处于 recovery_required 恢复态，旧公网入口未确认清理"
                possibly_public = True
            elif identity_state == "migrating":
                status = "unknown"
                reason = "实例可见范围身份处于迁移态，公网入口尚未核实"
                possibly_public = True
            elif revoke_failed:
                status = "retract_failed"
                reason = f"{revoke_detail}，可能仍公开"
                possibly_public = True
            elif revoking_public is not None:
                status = "retracted_pending"
                reason = "公网授权仍处于 revoking（撤回未完成确认）"
                possibly_public = True
            elif unauthorized_routes:
                status = "retracted_pending"
                reason = "撤回记录尚未核实完成，或路由清单仍残留旧公开入口"
                possibly_public = True
            elif open_endpoints:
                status = "residual_public"
                reason = "授权已撤销但旧公网监听仍然存在：" + ", ".join(sorted(set(open_endpoints)))
                possibly_public = True
            elif pending_public is not None:
                if apply_unknown:
                    status = "unknown"
                    reason = "上次网关应用/回滚结果未知，待生效公网入口未确认"
                    possibly_public = True
                else:
                    status = "saved_not_effective"
                    reason = "公网授权处于 pending，尚未应用生效"
                    possibly_public = bool(
                        unknown_endpoints
                        or not listener_evidence.get("available")
                        or runtime_evidence.get("status") in ("unknown", "not_configured")
                    )
            elif apply_unknown:
                status = "unknown"
                reason = "上次网关应用/回滚/撤回结果未知，旧公网入口未确认清理"
                possibly_public = True
            elif identity_state == "deleted" and (
                not unknown_endpoints
                and not unfinished
                and not operations_unavailable
                and not reservations_unavailable
                and listener_evidence.get("available")
                and runtime_evidence.get("status") not in ("unknown", "not_configured")
                and not any(
                    str(r.get("purpose") or "") == "public"
                    and str(r.get("state") or "reserved") == "reserved"
                    for r in materials["reservations"]
                )
            ):
                status = "retracted"
                reason = "实例已删除，旧公网入口已确认清理且相关保留已释放"
                possibly_public = False
            elif identity_state == "retracted_pending":
                status = "retracted_pending"
                reason = "实例可见范围身份处于撤回待确认态，旧公网入口未确认清理"
                possibly_public = True
            elif unfinished or operations_unavailable or reservations_unavailable:
                status = "retracted_pending"
                if unfinished:
                    reason = "撤回记录尚未核实完成，或存在未完成操作"
                elif reservations_unavailable:
                    reason = "资源保留记录读取失败，无法确认旧公网保留已释放"
                else:
                    reason = "操作记录读取失败，无法确认撤回已完成"
                possibly_public = True
            elif (
                unknown_endpoints
                or (not residual_bindings and identity_state != "deleted")
                or not listener_evidence.get("available")
                or runtime_evidence.get("status") in ("unknown", "not_configured")
            ):
                status = "retracted_pending"
                reason = "历史公开入口尚未完成清理核验，不能确认公网已关闭"
                possibly_public = True
            elif any(
                str(r.get("purpose") or "") == "public"
                and str(r.get("state") or "reserved") == "reserved"
                for r in materials["reservations"]
            ):
                reserved_ports = sorted(
                    {
                        str(r.get("port"))
                        for r in materials["reservations"]
                        if str(r.get("purpose") or "") == "public"
                        and str(r.get("state") or "reserved") == "reserved"
                        and r.get("port")
                    }
                )
                status = "retracted_reserved"
                reason = (
                    "本机监听已确认关闭，旧公网资源保留尚未释放："
                    + (", ".join(reserved_ports) or "未知端口")
                    + "（需核实外部映射并完成资源释放确认）"
                )
                possibly_public = False
            else:
                status = "retracted"
                reason = "旧公网入口已核实清理（运行配置与监听均确认关闭）"
                possibly_public = False
    else:
        identity_state = str(state.get("state") or "active")
        if identity_state in ("deleted", "retracted_pending", "migrating", "recovery_required"):
            status = (
                "retracted_pending"
                if identity_state in ("deleted", "retracted_pending")
                else "unknown"
            )
            reason = f"实例可见范围身份处于 {identity_state} 状态，公网授权不能视为生效"
            possibly_public = True
        elif materials.get("revokingPublicGrant") is not None:
            status = "retracted_pending"
            reason = "公网授权处于 revoking（撤回未完成确认），不能视为生效"
            possibly_public = True
        elif gateway_running is False or runtime_evidence.get("status") == "not_running":
            status = "gateway_not_running"
            reason = "网关进程未运行，不能确认公网入口已生效"
            possibly_public = True
        elif apply_status == "unknown" or block_reuse:
            status = "unknown"
            reason = "上次网关应用/回滚结果未知，阻止复用"
            possibly_public = True
        elif apply_status in ("failed", "rolled_back"):
            if (
                instance_runtime_status == "matched"
                and listener_status == "ok"
                and host_port_status != "missing"
            ):
                status = "effective" if matching_route else "saved_not_effective"
                reason = "最近一次应用失败或回滚，实际运行配置已核实"
                possibly_public = bool(
                    materials["publicRoutes"] or listener_status in ("ok", "foreign")
                )
            else:
                status = "saved_not_effective"
                reason = f"策略保存但网关应用失败/回滚：{apply_error or apply_status}"
                possibly_public = True
        elif not matching_route:
            status = "saved_not_effective"
            reason = "授权已保存但路由清单尚无对应公网路由"
            possibly_public = bool(
                materials["publicRoutes"] or listener_status in ("ok", "foreign")
            )
        elif instance_runtime_status == "not_running":
            status = "gateway_not_running"
            reason = "网关进程未运行，不能确认公网入口已生效"
            possibly_public = True
        elif instance_runtime_status == "mismatch":
            status = "saved_not_effective"
            reason = f"运行配置与清单不匹配：{instance_runtime_detail}"
            possibly_public = True
        elif listener_status == "missing":
            status = "saved_not_effective"
            reason = "专用监听核实缺失：" + ", ".join(listener_missing)
            possibly_public = True
        elif listener_status == "foreign":
            status = "saved_not_effective"
            reason = (
                "专用监听被非 LWA Caddy 进程占用，不能确认路由已生效："
                + ", ".join(listener_missing)
            )
            possibly_public = True
        elif instance_runtime_status == "unknown":
            status = "unknown"
            reason = (
                "缺少运行配置核实，不能确认公网入口已生效"
                if not str(runtime_evidence.get("detail") or "")
                else str(runtime_evidence.get("detail"))
            )
            if "核实器" not in reason and "失败" not in reason:
                reason = "缺少运行配置/实际监听核实，不能仅凭本机响应确认生效"
            possibly_public = True
        elif listener_status == "unknown":
            status = "unknown"
            detail = str(listener_evidence.get("error") or "").strip()
            reason = (
                f"实际监听未核实：{detail}"
                if detail
                else "缺少实际监听核实，不能确认公网入口已生效"
            )
            possibly_public = True
        elif host_port_status == "missing":
            status = "saved_not_effective"
            reason = f"实例后端主机端口 {host_port} 未监听"
            possibly_public = True
        elif instance_runtime_status != "matched" and public_binding is None:
            status = "unknown"
            reason = "运行配置核实状态不完整，不能确认公网入口已生效"
            possibly_public = True
        else:
            status = "effective"
            reason = "授权、路由清单、运行配置与实际监听均已核实"
            possibly_public = True

    # 推荐地址：私网地址只来自仍被授权且运行配置/监听均核实的私网路由；
    # 公网地址只在核实生效后展示。
    from local_webpage_access.visibility_policy import normalize_lan_networks

    raw_lan_networks = state.get("lan_networks")
    lan_networks = normalize_lan_networks(
        list(raw_lan_networks)
        if raw_lan_networks is not None
        else list(default_lan_networks or [])
    )

    def _private_route_policy_risk(route: RouteEntry) -> str | None:
        if route.access_mode == "lan":
            try:
                actual_sources = normalize_lan_networks(list(route.allowed_sources))
            except (TypeError, ValueError):
                actual_sources = []
            if actual_sources != lan_networks:
                return (
                    "实际 LAN 来源限制与当前授权不一致（实际："
                    + (", ".join(actual_sources) or "空")
                    + "；授权："
                    + (", ".join(lan_networks) or "空")
                    + "）"
                )
        if (
            tls_enabled_flag
            and route.protocol == "http"
            and route.serve == "proxy"
            and host_port is not None
            and route.upstream_port is not None
            and int(route.upstream_port) != int(host_port)
        ):
            return (
                f"实际上游端口 {route.upstream_port} 与实例后端端口 {int(host_port)} 不一致"
            )
        return None

    visible_routes: list[dict[str, Any]] = []
    unverified_private: set[str] = set()
    active_private_scopes = set(private_scopes)

    def _is_http_share_route(route: RouteEntry) -> bool:
        # 内部 HTTPS 下所有私网 HTTP 路由都属于分享路由：即便没有同范围 HTTPS 主入口、
        # 或私网已撤销，残留 HTTP 路由也必须参与未授权/残留核查，不得被当作主路由。
        return (
            tls_enabled_flag
            and route.scope == "private"
            and route.protocol == "http"
        )

    for route in owner_routes:
        if route.scope == "private":
            if route.access_mode not in active_private_scopes:
                continue
            if _is_http_share_route(route) and route.access_mode not in http_share_scopes:
                continue
            rt_state, _rt_detail = _runtime_status_for_endpoint(
                runtime_evidence, route.listen_host, route.listen_port
            )
            ls_state = _listener_status_for_endpoint(
                listener_evidence, route.listen_host, route.listen_port
            )
            if rt_state == "matched" and ls_state == "ok" and not _private_route_policy_risk(route):
                visible_routes.append(_route_dict(route))
            else:
                unverified_private.add(str(route.access_mode))
        elif route.scope == "public":
            if (
                status == "effective"
                and public_grant is not None
                and _route_matches_grant(route, public_grant, identity)
            ):
                visible_routes.append(_route_dict(route))
    # 逐范围核对额外私网 HTTP 分享的期望、实际与核实结果，绝不把授权当作已生效。
    private_routes = [r for r in owner_routes if r.scope == "private"]
    http_share_routes = [r for r in private_routes if _is_http_share_route(r)]
    share_risk_reasons: list[str] = []
    if http_share_corrupt:
        share_risk_reasons.append("私网 HTTP 分享记录损坏或越权，已忽略并等待核实修复")
    if not tls_enabled_flag and http_share_scopes:
        share_risk_reasons.append("工作区未启用内部 HTTPS，私网 HTTP 分享未生效")
    http_share_entries: list[dict[str, Any]] = []
    all_share_verified = True
    # 仅在全部运行证据足以证实「实例正常停服且无任何活动 HTTP 分享路由」时，
    # 才允许将已授权的私网 HTTP 分享归类为无风险停服态（inactive）；
    # 若路由仍在、后端端口仍存活，或网关/运行配置处于未知/阻断/回滚失败态，
    # 一律走常规严格核验路径，确保管理页快照与 doctor 结论完全一致。
    gateway_apply_stage = str((apply_state or {}).get("stage") or "")
    gateway_evidence_healthy = (
        not block_reuse
        and gateway_running is True
        and (not apply_state or apply_status == "verified")
        and gateway_apply_stage not in ("rollback_failed", "rollback_unknown", "recovery_required")
        and workspace_runtime_matched
    )
    stopped_clean_inactive = (
        instance_stopped
        and not http_share_corrupt
        and tls_enabled_flag
        and bool(http_share_scopes)
        and not http_share_routes
        and host_port_status == "missing"
        and gateway_evidence_healthy
    )
    for scope in ("lan", "tailscale"):
        if scope not in http_share_scopes:
            continue
        matching_routes = [r for r in http_share_routes if r.access_mode == scope]
        https_primary = any(
            r.access_mode == scope
            and (r.protocol == "https" if tls_enabled_flag else r.protocol == "http")
            and _runtime_status_for_endpoint(runtime_evidence, r.listen_host, r.listen_port)[0]
            == "matched"
            and _listener_status_for_endpoint(listener_evidence, r.listen_host, r.listen_port)
            == "ok"
            for r in private_routes
            if not (tls_enabled_flag and r.protocol == "http")
        )
        if stopped_clean_inactive:
            all_share_verified = False
            http_share_entries.append(
                {
                    "scope": scope,
                    "protocol": "http",
                    "addressFamily": None,
                    "listenHost": None,
                    "listenPort": None,
                    "aliases": [],
                    "pathPrefix": "/",
                    "expected": False,
                    "actual": False,
                    "verified": False,
                    "httpsPreserved": https_primary,
                    "url": None,
                    "risk": None,
                    "note": "实例已停止，HTTP 分享入口已暂停",
                }
            )
            continue
        if not https_primary:
            all_share_verified = False
            share_risk_reasons.append(f"{scope}: HTTPS 主入口缺失或未核实，HTTP 分享不可复制")
        if host_port_status == "missing":
            all_share_verified = False
            share_risk_reasons.append(f"{scope}: 实例后端主机端口 {host_port} 未监听")
        if not matching_routes:
            all_share_verified = False
            risk = "私网 HTTP 分享入口尚未生成或已失效"
            share_risk_reasons.append(f"{scope}: {risk}")
            http_share_entries.append(
                {
                    "scope": scope,
                    "protocol": "http",
                    "addressFamily": None,
                    "listenHost": None,
                    "listenPort": None,
                    "aliases": [],
                    "pathPrefix": "/",
                    "expected": True,
                    "actual": False,
                    "verified": False,
                    "httpsPreserved": https_primary,
                    "url": None,
                    "risk": risk,
                }
            )
            continue
        for route in matching_routes:
            rt_state, rt_detail = _runtime_status_for_endpoint(
                runtime_evidence, route.listen_host, route.listen_port
            )
            ls_state = _listener_status_for_endpoint(
                listener_evidence, route.listen_host, route.listen_port
            )
            policy_risk = _private_route_policy_risk(route)
            verified = (
                rt_state == "matched"
                and ls_state == "ok"
                and host_port_status != "missing"
                and https_primary
                and not policy_risk
            )
            risk = None
            if not verified:
                all_share_verified = False
                if policy_risk:
                    risk = policy_risk
                elif host_port_status == "missing":
                    risk = f"实例后端主机端口 {host_port} 未监听，HTTP 请求将不可用"
                elif not https_primary:
                    risk = "HTTPS 主入口缺失或未核实，不能确认 HTTP 分享保留了安全入口"
                elif rt_state != "matched":
                    risk = f"运行配置未核实（{rt_detail or rt_state}）"
                elif ls_state != "ok":
                    risk = f"实际监听未核实（{ls_state}）"
                share_risk_reasons.append(f"{scope}: {risk}")
            host = str(route.listen_host).strip("[]")
            host_text = f"[{host}]" if ":" in host else host
            aliases = [str(a) for a in (route.aliases or []) if a]
            suffix = f"/{aliases[0]}/" if aliases else "/"
            url = (
                f"http://{host_text}:{route.listen_port}{suffix}"
                if verified
                else None
            )
            http_share_entries.append(
                {
                    "scope": scope,
                    "protocol": "http",
                    "addressFamily": route.address_family,
                    "listenHost": route.listen_host,
                    "listenPort": route.listen_port,
                    "aliases": aliases,
                    "pathPrefix": route.path_prefix,
                    "expected": True,
                    "actual": True,
                    "verified": verified,
                    "httpsPreserved": https_primary,
                    "url": url,
                    "risk": risk,
                }
            )
    # 未授权或撤销残留的 HTTP 路由单独列为风险。
    unauthorized_share_routes = [
        r
        for r in http_share_routes
        if r.access_mode not in http_share_scopes
    ]
    for route in unauthorized_share_routes:
        all_share_verified = False
        risk = "未授权的私网 HTTP 分享路由或撤销残留"
        share_risk_reasons.append(f"{route.access_mode}: {risk}")
        aliases = [str(a) for a in (route.aliases or []) if a]
        http_share_entries.append(
            {
                "scope": route.access_mode,
                "protocol": "http",
                "addressFamily": route.address_family,
                "listenHost": route.listen_host,
                "listenPort": route.listen_port,
                "aliases": aliases,
                "pathPrefix": route.path_prefix,
                "expected": False,
                "actual": True,
                "verified": False,
                "httpsPreserved": None,
                "url": None,
                "risk": risk,
            }
        )
    if http_share_corrupt or unauthorized_share_routes:
        http_share_status = "risk"
    elif not http_share_scopes:
        http_share_status = "disabled"
    elif stopped_clean_inactive and not share_risk_reasons:
        http_share_status = "inactive"
    elif http_share_entries and all_share_verified:
        http_share_status = "verified"
    elif any(entry.get("expected") and not entry.get("actual") for entry in http_share_entries):
        http_share_status = "missing"
    else:
        http_share_status = "unverified"

    backend_down = host_port_status == "missing"
    recommended = (
        []
        if backend_down
        else _recommended_urls(
            {
                "loopbackUrl": loopback_url,
                "routes": visible_routes,
                "tlsEnabled": tls_enabled_flag,
                "httpShareScopes": http_share_scopes,
            }
        )
    )
    address_warnings: list[str] = []
    if backend_down:
        address_warnings.append(
            f"实例后端主机端口 {host_port} 未监听（后端服务可能已停止），不推荐访问地址"
        )
        if "未监听" not in reason:
            reason = (
                f"{reason}；后端主机端口 {host_port} 未监听（服务可能已停止），"
                "不推荐访问地址"
            )
    if public_grant is None and possibly_public:
        address_warnings.append("旧公网地址已撤回或未核实，不推荐作为链接")
    elif public_grant is not None and status != "effective":
        address_warnings.append("公网入口尚未核实生效，不推荐作为可用链接")
    if not tls_enabled_flag or not http_share_scopes:
        if any(entry.get("expected") and not entry.get("actual") for entry in http_share_entries):
            address_warnings.append("私网 HTTP 分享入口尚未生成或已失效，不推荐作为链接")
    if share_risk_reasons:
        address_warnings.extend(
            f"私网 HTTP 分享风险：{reason}" for reason in dict.fromkeys(share_risk_reasons)
        )
    if private_scopes:
        missing_private = [
            scope
            for scope in private_scopes
            if not any(
                route.scope == "private" and route.access_mode == scope
                for route in owner_routes
            )
        ]
        if missing_private:
            address_warnings.append(
                "私网入口尚未生成或已失效：" + ", ".join(sorted(missing_private))
            )
        if unverified_private:
            address_warnings.append(
                "私网入口尚未核实生效，不推荐作为可用链接："
                + ", ".join(sorted(unverified_private))
            )

    runtime_verified = instance_runtime_status == "matched"
    available_aliases = sorted(
        {
            str(alias)
            for route in owner_routes
            for alias in (getattr(route, "aliases", None) or ())
            if str(alias)
        }
    )
    if not private_scopes and public_grant is None:
        no_route_reason = "未授权任何私网或公网入口"
    elif not recommended:
        no_route_reason = "；".join(address_warnings) or "暂无可核实的可用访问路由"
    else:
        no_route_reason = ""
    identity_state_value = str(materials.get("identityState", "active"))
    private_source = str(state.get("private_scope_source") or "unknown")
    entry_payload = {
        "instanceId": instance_id,
        "managed": True,
        "orphan": False,
        "writable": identity_state_value == "active",
        "reviewRequired": state.get("operation_stage") == "review_required",
        "recoverRequired": identity_state_value == "recovery_required",
        "privateScopeSource": private_source,
        "privateScopeSourceLabel": _PRIVATE_SCOPE_SOURCE_LABELS.get(
            private_source, private_source
        ),
        "instanceIdentity": identity,
        "identityState": identity_state_value,
        "policyRevision": int(state["policy_revision"]),
        "routeVersion": int(state["route_version"]),
        "operationStage": state.get("operation_stage"),
        "authorized": {
            "private": private_scopes,
            "httpShareScopes": http_share_scopes,
            "public": (
                {
                    "mode": public_grant.get("public_mode"),
                    "protocol": public_grant.get("protocol"),
                    "addressFamily": public_grant.get("address_family"),
                    "listenHost": public_grant.get("listen_host"),
                    "listenPort": public_grant.get("listen_port"),
                }
                if public_grant is not None
                else None
            ),
        },
        "status": status,
        "statusLabel": STATUS_LABELS.get(status, status),
        "reason": reason,
        "runtimeConfig": {
            "status": instance_runtime_status,
            "verified": runtime_verified,
            "detail": instance_runtime_detail,
        },
        "listeners": {
            "status": listener_status,
            "missing": listener_missing,
        },
        "hostPort": (
            {
                "port": int(host_port),
                "status": host_port_status,
                "detail": str(host_port_evidence.get("detail") or ""),
            }
            if host_port is not None
            else None
        ),
        "applyStatus": apply_status,
        "applyError": _redact_text(apply_error, workspace_root) if apply_error else apply_error,
        "routes": routes_payload,
        "loopbackUrl": loopback_url,
        "reservations": [
            {
                "kind": "alias" if r.get("alias") else "port",
                "port": r.get("port"),
                "addressFamily": r.get("address_family")
                or ("ipv6" if ":" in str(r.get("listen_host") or "") else "ipv4"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "instanceId": r.get("instance_id"),
                "instanceIdentity": r.get("instance_identity"),
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for r in materials["reservations"]
        ],
        "unfinishedOperations": [op.get("operation_id") for op in unfinished],
        "possiblyPublic": possibly_public,
        "deletedAliasOnly": alias_only,
        "publicListening": status == "effective",
        "httpShareStatus": http_share_status,
        "httpShare": {
            "status": http_share_status,
            "authorizedScopes": http_share_scopes,
            "corrupt": http_share_corrupt,
            "expected": bool(http_share_scopes),
            "actual": bool(http_share_routes),
            "verified": http_share_status == "verified",
            "entries": http_share_entries,
            "unverified": [
                entry for entry in http_share_entries if not entry.get("verified")
            ],
            "riskReasons": list(dict.fromkeys(share_risk_reasons)),
        },
        "recommendedUrls": recommended,
        "addressWarnings": address_warnings,
        "lanNetworks": lan_networks,
        "availableAliases": available_aliases,
        "noRouteReason": no_route_reason,
    }
    return _redact_payload(entry_payload, workspace_root)


def _unmanaged_snapshot(instance_id: str, host_port: int | None) -> dict[str, Any]:
    loopback_url = f"http://127.0.0.1:{int(host_port)}/" if host_port else None
    return {
        "instanceId": instance_id,
        "managed": False,
        "orphan": False,
        "writable": False,
        "reviewRequired": False,
        "recoverRequired": False,
        "privateScopeSource": None,
        "privateScopeSourceLabel": "",
        "identityState": None,
        "status": "unknown",
        "statusLabel": STATUS_LABELS["unknown"],
        "reason": "实例没有新模型可见范围身份或已删除（旧工作区按旧模型处理）",
        "loopbackUrl": loopback_url,
        "routes": [],
        "recommendedUrls": _recommended_urls({"loopbackUrl": loopback_url, "routes": []}),
        "authorized": None,
        "lanNetworks": [],
        "availableAliases": [],
        "noRouteReason": "实例未纳入新模型管理",
        "possiblyPublic": False,
        "publicListening": False,
    }


def _orphan_snapshot(
    group: dict[str, Any],
    *,
    listener_evidence: dict[str, Any],
    runtime_evidence: dict[str, Any],
    workspace_root: str | None,
) -> dict[str, Any]:
    """W08：身份墓碑/旧身份残留路由或保留记录的只读风险快照。"""
    routes = list(group.get("routes") or [])
    reservations = list(group.get("reservations") or [])
    open_endpoints: list[str] = []
    unknown_endpoints: list[str] = []
    for route in routes:
        host = str(route.listen_host)
        port = int(route.listen_port or 0)
        label = _endpoint_text(host, port)
        listener_state = _listener_status_for_endpoint(listener_evidence, host, port)
        runtime_state = _runtime_residual_state(runtime_evidence, host, port)
        if listener_state in ("ok", "foreign") or runtime_state == "open":
            open_endpoints.append(label)
        elif listener_state == "unknown" or runtime_state == "unknown":
            unknown_endpoints.append(label)
    for reservation in reservations:
        host = str(reservation.get("listen_host") or "")
        try:
            port = int(reservation.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not host or port <= 0:
            continue
        label = _endpoint_text(host, port)
        listener_state = _listener_status_for_endpoint(listener_evidence, host, port)
        runtime_state = _runtime_residual_state(runtime_evidence, host, port)
        if listener_state in ("ok", "foreign") or runtime_state == "open":
            open_endpoints.append(label)
        elif listener_state == "unknown" or runtime_state == "unknown":
            unknown_endpoints.append(label)
    if open_endpoints:
        status = "residual_public"
        reason = "发现孤儿公开路由/资源保留且端口仍在监听：" + ", ".join(
            sorted(set(open_endpoints))
        )
    else:
        status = "retracted_pending"
        reason = "发现孤儿公开路由/资源保留（身份已删除或重建），尚未核实清理完成"
        if unknown_endpoints:
            reason += "；未能核实端口：" + ", ".join(sorted(set(unknown_endpoints)))
    return {
        "instanceId": group.get("instanceId"),
        "managed": True,
        "orphan": True,
        "writable": False,
        "reviewRequired": False,
        "recoverRequired": False,
        "privateScopeSource": None,
        "privateScopeSourceLabel": "",
        "instanceIdentity": group.get("identity"),
        "identityState": "deleted",
        "policyRevision": None,
        "routeVersion": None,
        "operationStage": None,
        "authorized": {"private": [], "public": None},
        "status": status,
        "statusLabel": STATUS_LABELS.get(status, status),
        "reason": _redact_text(reason, workspace_root),
        "runtimeConfig": {
            "status": str(runtime_evidence.get("status") or "unknown"),
            "verified": bool(runtime_evidence.get("verified")),
            "detail": _redact_text(str(runtime_evidence.get("detail") or ""), workspace_root),
        },
        "listeners": {"status": str(listener_evidence.get("status") or "unknown"), "missing": []},
        "hostPort": None,
        "applyStatus": None,
        "applyError": None,
        "routes": [_route_dict(route) for route in routes],
        "loopbackUrl": None,
        "reservations": [
            {
                "kind": "alias" if r.get("alias") else "port",
                "port": r.get("port"),
                "addressFamily": r.get("address_family")
                or ("ipv6" if ":" in str(r.get("listen_host") or "") else "ipv4"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "instanceId": r.get("instance_id"),
                "instanceIdentity": r.get("instance_identity"),
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for r in reservations
        ],
        "unfinishedOperations": [],
        "possiblyPublic": True,
        "publicListening": False,
        "recommendedUrls": [],
        "addressWarnings": ["孤儿公网入口未核实清理，不推荐作为链接"],
    }


def _synthetic_route(
    entry_id: str,
    binding: dict[str, Any],
    *,
    workspace_id: str,
    instance_id: str | None = None,
    instance_identity: str | None = None,
    scope: str = "public",
) -> RouteEntry:
    host = str(binding.get("host") or binding.get("listen_host") or "").strip()
    try:
        port = int(binding.get("port") or binding.get("listen_port") or 0)
    except (TypeError, ValueError):
        port = 0
    family = str(binding.get("address_family") or ("ipv6" if ":" in host else "ipv4"))
    return RouteEntry(
        entry_id=entry_id,
        workspace_id=workspace_id,
        scope=scope,  # type: ignore[arg-type]
        access_mode=str(binding.get("mode") or "direct"),
        address_family=family,
        listen_host=host,
        listen_port=port,
        protocol=str(binding.get("protocol") or "http"),  # type: ignore[arg-type]
        instance_id=instance_id,
        instance_identity=instance_identity,
    )


def _effective_default_lan_networks(config: Any) -> list[str]:
    if config is None or getattr(config, "visibility", None) is None:
        return []
    from local_webpage_access.visibility_routes import (
        resolve_effective_default_lan_networks,
    )

    try:
        return resolve_effective_default_lan_networks(config)
    except Exception:  # noqa: BLE001
        visibility = getattr(config, "visibility", None)
        if hasattr(visibility, "application_lan_networks"):
            try:
                return list(visibility.application_lan_networks())
            except Exception:  # noqa: BLE001
                return []
        return list(getattr(visibility, "lanNetworks", None) or [])


def instance_visibility_snapshot(
    registry: Any,
    instance_id: str,
    *,
    manifest_plan: Any = None,
    apply_state: dict[str, Any] | None = None,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    config: Any = None,
    workspace: Any = None,
    host_port: int | None = None,
    gateway_running: bool | None = None,
    host_port_checker: Any = None,
) -> dict[str, Any]:
    """构造单实例只读快照，区分已生效/未生效/未知/撤回未完成。"""
    state = get_instance_state(registry, instance_id)
    if state is None:
        return _unmanaged_snapshot(instance_id, host_port)
    identity = state["identity"]
    # 读取完整授权历史（含其他实例的 active 公网授权），以便单实例快照也能
    # 核实被新实例合法复用的端点。
    try:
        grants_history = list_grants(registry, include_revoked=True)
    except Exception:  # noqa: BLE001
        try:
            grants_history = list_grants(registry)
        except Exception:  # noqa: BLE001
            grants_history = list_grants(registry, instance_id=instance_id)
    reservations_error: str | None = None
    try:
        reservations = [
            r
            for r in active_reservations(registry)
            if r.get("instance_id") == instance_id or r.get("instance_identity") == identity
        ]
    except Exception as exc:  # noqa: BLE001
        reservations = []
        reservations_error = str(exc) or type(exc).__name__
    operations, _, operations_error = _load_operation_history(registry, instance_id=instance_id)
    plan = manifest_plan if isinstance(manifest_plan, RoutePlan) else None
    applied_plan = _plan_from_dict((apply_state or {}).get("applied_plan"))
    materials = _build_instance_materials(
        instance_id,
        identity,
        state,
        grants_history=grants_history,
        manifest_plan=plan,
        applied_plan=applied_plan,
        reservations=reservations,
        operations=operations,
        reservations_unavailable=reservations_error is not None,
    )
    if gateway_running is None and workspace is not None and config is not None:
        detected, _loader = _detect_gateway_state(workspace, config)
        gateway_running = detected
    runtime_evidence = _evaluate_runtime(runtime_loader, plan, gateway_running)
    verification_routes: list[RouteEntry] = list(plan.routes) if plan is not None else []
    endpoints = {_route_endpoint(route) for route in verification_routes}
    for binding in materials["residualBindings"]:
        endpoint = _endpoint_text(binding["host"], binding["port"])
        if endpoint in endpoints:
            continue
        endpoints.add(endpoint)
        verification_routes.append(
            _synthetic_route(
                f"verify:{instance_id}:{len(verification_routes)}",
                binding,
                workspace_id=plan.workspace_id if plan is not None else "",
                instance_id=instance_id,
                instance_identity=identity,
            )
        )
    verification_plan = RoutePlan(
        workspace_id=plan.workspace_id if plan is not None else "",
        routes=tuple(verification_routes),
        policy_revision=int(getattr(plan, "policy_revision", 0) or 0),
    )
    listener_evidence = _evaluate_listeners(listener_checker, verification_plan)
    host_port_evidence = None
    if host_port_checker is not None and host_port is not None:
        host_port_evidence = _normalize_host_port_result(
            _call_host_port_checker(host_port_checker, instance_id, int(host_port))
        )
    return _instance_snapshot_from_materials(
        materials,
        manifest_plan=plan,
        apply_state=apply_state,
        runtime_evidence=runtime_evidence,
        listener_evidence=listener_evidence,
        host_port=host_port,
        host_port_evidence=host_port_evidence,
        gateway_running=gateway_running,
        workspace_root=str(getattr(workspace, "root", "") or "") or None,
        required_listener_evidence=(
            _scope_required_listener_evidence(listener_evidence, plan)
            if plan is not None
            else listener_evidence
        ),
        operations_unavailable=operations_error is not None,
        reservations_unavailable=reservations_error is not None,
        default_lan_networks=_effective_default_lan_networks(config),
        tls_enabled_flag=bool(config is not None and tls_enabled(config)),
    )


# ---- workspace snapshot ------------------------------------------------------


def collect_visibility_snapshot(
    workspace: Any,
    config: Any = None,
    registry: Any = None,
    *,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    host_ports: dict[str, int] | None = None,
    host_port_checker: Any = None,
    gateway_running: bool | None = None,
    docker_checker: Any = None,
    wsl_checker: Any = None,
    instance_id: str | None = None,
    recent_operations_limit: int = 10,
    auto_detect_gateway: bool = True,
) -> dict[str, Any]:
    """只读工作区状态快照；供 CLI 文本/JSON、诊断与管理页共用。"""
    cfg = config or load_config(workspace)
    new_model = uses_visibility_model(cfg)
    model = "visibility-v1" if new_model else "legacy"
    apply_state = read_apply_state(workspace)
    plan = load_route_manifest(workspace) if new_model else None
    notes: list[str] = []
    if not new_model:
        notes.append("旧工作区未启用可见范围新模型；不自动迁移、不将 0.0.0.0 转为 public")
    migration_recovery = migration_journal_diagnostics(workspace)
    if migration_recovery and migration_recovery.get("message"):
        notes.append(str(migration_recovery["message"]))
    workspace_root = str(getattr(workspace, "root", workspace) or "") or None

    auto_detected_gateway = False
    if (
        auto_detect_gateway
        and gateway_running is None
        and new_model
        and runtime_loader is None
        and listener_checker is None
    ):
        detected_running, detected_loader = _detect_gateway_state(workspace, cfg)
        gateway_running = detected_running
        auto_detected_gateway = True
        if runtime_loader is None and detected_running:
            runtime_loader = detected_loader
    if (
        auto_detected_gateway
        and new_model
        and listener_checker is None
        and gateway_running is True
    ):
        listener_checker = _make_socket_listener_checker(
            workspace_root=str(getattr(workspace, "root", workspace) or "") or None
        )

    gateway_actual: str | None = None
    if gateway_running is True:
        gateway_actual = "caddy"
    elif verified_builtin_preview_running(workspace):
        # gateway_running 只表示 Caddy 探测结果；False 时 builtin 预览仍可能在运行，
        # 必须独立核实，不能因 Caddy 未运行而短路。
        gateway_actual = "builtin"
    gateway = gateway_runtime_status(
        cfg,
        workspace_root=workspace_root,
        running=True if gateway_actual == "builtin" else gateway_running,
        actual_gateway=gateway_actual,
    )

    runtime_evidence = _evaluate_runtime(runtime_loader, plan, gateway_running)
    # 统一运行状态（BUG-1546 / P07.03）：保留期望、允许后端与实际证据的区分，
    # 同时把恢复/失败类别与下一步步骤透出给 CLI/doctor/管理页，不启动任何服务。
    gateway_state_info: dict[str, Any] = {}
    try:
        from local_webpage_access.gateway_service import read_state as _read_gateway_state
        from local_webpage_access.service_failures import (
            classify_start_failure,
            start_failure_guidance,
        )

        gw_state = _read_gateway_state(workspace) if workspace is not None else None
        failure_category = None
        if gw_state is not None:
            failure_category = gw_state.last_failure_category
            if not failure_category and gw_state.last_start_error is not None:
                failure_category = classify_start_failure(gw_state.last_start_error.message)
            gateway_state_info = {
                "failureCategory": failure_category,
                "consecutiveStartFailures": int(gw_state.consecutive_start_failures or 0),
                "recoveryAttempts": int(gw_state.recovery_attempts or 0),
                "recoveryNextRetryAt": gw_state.recovery_next_retry_at,
                "recoveryStoppedReason": gw_state.recovery_stopped_reason,
                "recoverySteps": start_failure_guidance(failure_category) if failure_category else [],
                "lastStartError": (
                    gw_state.last_start_error.to_dict()
                    if gw_state.last_start_error is not None
                    else None
                ),
            }
    except Exception:  # noqa: BLE001 — 运维状态读取失败不阻断快照
        gateway_state_info = {}
    gw_state_name = "unverified"
    if gateway.blocked:
        gw_state_name = "blocked"
    elif gateway.restricted or gateway.status == "restricted_preview":
        gw_state_name = "restricted_preview"
    elif gateway_state_info.get("recoveryStoppedReason"):
        # 已停止自动恢复：需人工处理，不得继续报“恢复中”。
        gw_state_name = "unavailable"
    elif gateway_state_info.get("recoveryNextRetryAt") or (
        int(gateway_state_info.get("recoveryAttempts") or 0) > 0
        and gateway_running is not True
    ):
        gw_state_name = "recovering"
    elif (
        gateway_running is not True
        and gateway_actual is None
        and gateway_state_info.get("failureCategory")
    ):
        gw_state_name = "unavailable"
    elif gateway_running is False:
        gw_state_name = "not_running"
    elif gateway_running is None and gateway_actual is None:
        gw_state_name = "unverified"
    elif plan is not None and runtime_evidence.get("status") == "mismatch":
        gw_state_name = "unavailable"
    elif gateway_running is True or gateway_actual is not None:
        gw_state_name = "running"
    gateway_info = {
        **gateway.to_dict(),
        "running": gateway_running,
        "processStatus": (
            "running"
            if gateway_running is True
            else "not_running"
            if gateway_running is False
            else "unknown"
        ),
        "state": gw_state_name,
        "recovery": gateway_state_info,
    }
    if plan is not None:
        if runtime_evidence["status"] == "unknown":
            if runtime_loader is None:
                notes.append("未提供运行配置核实器：路由生效状态标记为未知")
            elif runtime_evidence.get("error"):
                notes.append(f"无法核实运行配置：{runtime_evidence['error']}")
        elif runtime_evidence["status"] == "not_running":
            notes.append("网关进程未运行：路由不能标记为已生效")
        elif runtime_evidence["status"] == "mismatch":
            notes.append(f"运行配置与路由清单不一致：{runtime_evidence['detail']}")

    # 一次读取授权、保留与操作日志，避免每实例重复查询。
    all_grants: list[dict[str, Any]] = []
    if registry is not None:
        try:
            all_grants = list_grants(registry, include_revoked=True)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"无法读取可见范围授权：{exc}")
            try:
                all_grants = list_grants(registry)
            except Exception:  # noqa: BLE001
                all_grants = []
    reservations_all: list[dict[str, Any]] = []
    reservations_error: str | None = None
    if registry is not None:
        try:
            reservations_all = active_reservations(registry)
        except Exception as exc:  # noqa: BLE001
            reservations_error = str(exc) or type(exc).__name__
            notes.append(f"无法读取资源保留记录：{exc}")
    operations_all: list[dict[str, Any]] = []
    unfinished_all: list[dict[str, Any]] = []
    operations_error: str | None = None
    if registry is not None:
        operations_all, unfinished_all, operations_error = _load_operation_history(
            registry, limit=max(500, recent_operations_limit)
        )

    applied_plan = _plan_from_dict((apply_state or {}).get("applied_plan"))
    # 停服证据只计算一次。期望清单可独立更新，不能据此推断旧分享已经撤回。
    applied_matches = bool(
        plan is not None and applied_plan is not None and apply_state
        and apply_state.get("block_reuse") is False and apply_state.get("status") == "verified"
        and not apply_state.get("pending_route_withdrawals")
        and apply_state.get("applied_digest") == plan.digest() == applied_plan.digest()
    )

    # 收集所有实例材料，构建统一核验计划（含授权/残留公网绑定，供监听一次探测）。
    instance_rows: list[dict[str, Any]] = []
    materials_by_instance: dict[str, dict[str, Any]] = {}
    if registry is not None and hasattr(registry, "list_instances"):
        try:
            instance_rows = list(registry.list_instances())
        except Exception as exc:  # noqa: BLE001
            notes.append(f"无法读取实例列表：{exc}")
            instance_rows = []
    identity_rows_all: list[dict[str, Any]] = []
    if new_model and registry is not None:
        listed_ids = {str(row.get("id") or "") for row in instance_rows}
        try:
            identity_rows_all = [
                dict(row)
                for row in registry._fetchall(
                    "SELECT instance_id, identity, state FROM visibility_identities"
                )
            ]
        except Exception:  # noqa: BLE001
            identity_rows_all = []
        for ident_row in identity_rows_all:
            tid = str(ident_row.get("instance_id") or "")
            if tid and tid not in listed_ids:
                instance_rows.append({"id": tid})
                listed_ids.add(tid)
    for row in instance_rows:
        if not new_model:
            break
        iid = str(row.get("id") or "")
        if not iid:
            continue
        state = get_instance_state(registry, iid)
        if state is None:
            continue
        # W08-B04.1：按实例过滤后再取最近操作，避免被其他实例的 500 条操作挤出。
        instance_operations: list[dict[str, Any]] = operations_all
        if registry is not None:
            try:
                per_instance_ops = list_operations(registry, instance_id=iid, limit=500)
            except Exception:  # noqa: BLE001
                per_instance_ops = []
            if per_instance_ops:
                instance_operations = _merge_operations(per_instance_ops, operations_all)
        materials_by_instance[iid] = _build_instance_materials(
            iid,
            str(state["identity"]),
            state,
            grants_history=all_grants,
            manifest_plan=plan,
            applied_plan=applied_plan,
            reservations=reservations_all,
            operations=instance_operations,
            reservations_unavailable=reservations_error is not None,
        )

    # W08：枚举身份墓碑之外的孤儿公开路由/保留记录（例如同名重建后残留
    # 旧身份路由，或删除后身份行已替换）。这些残留必须进入快照并标记风险。
    occupied_instance_keys = {str(row.get("id") or "") for row in instance_rows}
    known_identity_by_id: dict[str, str] = {}
    known_instance_ids: set[str] = set()
    for ident_row in identity_rows_all:
        ident = str(ident_row.get("identity") or "")
        iid = str(ident_row.get("instance_id") or "")
        if ident:
            known_identity_by_id[ident] = iid
        if iid:
            known_instance_ids.add(iid)
    orphan_groups: dict[str, dict[str, Any]] = {}

    def orphan_group_for(iid: str, identity: str, suffix: str) -> dict[str, Any]:
        if iid and iid not in occupied_instance_keys:
            key = iid
        else:
            key = f"orphan:{iid or 'unknown'}:{identity or suffix}"
        group = orphan_groups.get(key)
        if group is None:
            group = {
                "instanceId": iid or key,
                "identity": identity or None,
                "routes": [],
                "reservations": [],
            }
            orphan_groups[key] = group
        return group

    if new_model and plan is not None:
        for route in plan.routes:
            if route.scope != "public":
                continue
            identity = str(route.instance_identity or "")
            if identity and identity in known_identity_by_id:
                continue
            iid = str(route.instance_id or "")
            group = orphan_group_for(iid, identity, route.entry_id)
            group["routes"].append(route)
    if new_model:
        for reservation in reservations_all:
            if str(reservation.get("purpose") or "") != "public":
                continue
            ident = str(reservation.get("instance_identity") or "")
            iid = str(reservation.get("instance_id") or "")
            if ident:
                if known_identity_by_id.get(ident) == iid:
                    continue
            elif iid and iid in known_instance_ids:
                continue
            suffix = str(reservation.get("port") or reservation.get("alias") or "res")
            group = orphan_group_for(iid, ident, suffix)
            group["reservations"].append(reservation)

    verification_routes: list[RouteEntry] = list(plan.routes) if plan is not None else []
    verification_endpoints: set[str] = {
        _route_endpoint(route) for route in verification_routes
    }

    def add_verification_binding(
        binding: dict[str, Any],
        *,
        instance_id_value: str | None = None,
        instance_identity: str | None = None,
        scope: str = "public",
    ) -> None:
        if not binding.get("host") or not int(binding.get("port") or 0):
            return
        endpoint = _endpoint_text(binding["host"], binding["port"])
        if endpoint in verification_endpoints:
            return
        verification_endpoints.add(endpoint)
        verification_routes.append(
            _synthetic_route(
                f"verify:{len(verification_routes)}:{endpoint}",
                binding,
                workspace_id=plan.workspace_id if plan is not None else "",
                instance_id=instance_id_value,
                instance_identity=instance_identity,
                scope=scope,
            )
        )

    for iid, materials in materials_by_instance.items():
        for binding in materials["residualBindings"]:
            add_verification_binding(
                binding,
                instance_id_value=iid,
                instance_identity=materials["identity"],
            )
    for group in orphan_groups.values():
        for route in group["routes"]:
            add_verification_binding(
                {
                    "host": route.listen_host,
                    "port": route.listen_port,
                    "protocol": route.protocol,
                    "address_family": route.address_family,
                    "mode": route.access_mode,
                },
                instance_id_value=str(group.get("instanceId") or "") or None,
                instance_identity=group.get("identity"),
            )
        for reservation in group["reservations"]:
            if reservation.get("listen_host") and reservation.get("port"):
                add_verification_binding(
                    {
                        "host": reservation.get("listen_host"),
                        "port": reservation.get("port"),
                        "protocol": "http",
                        "address_family": reservation.get("address_family"),
                        "mode": "direct",
                    },
                    instance_id_value=str(group.get("instanceId") or "") or None,
                    instance_identity=group.get("identity"),
                )

    base_outlet: dict[str, Any] | None = None
    if new_model:
        preloaded_identities: dict[str, dict[str, Any]] | None = None
        if registry is not None:
            try:
                preloaded_identities = {
                    str(row["instance_id"]): dict(row)
                    for row in registry._fetchall(
                        "SELECT * FROM visibility_identities WHERE state = 'active'"
                    )
                }
            except Exception:  # noqa: BLE001
                preloaded_identities = None
        outlet_preloaded = {
            "grants": all_grants,
            "reservations": reservations_all,
            "operations": operations_all,
            "operationsUnavailable": operations_error is not None,
            "applyState": apply_state or {},
            "manifest": plan,
            "workspace": workspace,
        }
        if preloaded_identities is not None:
            outlet_preloaded["identities"] = preloaded_identities
        try:
            base_outlet = outlet_status(registry, cfg, preloaded=outlet_preloaded) if registry is not None else {
                "enabled": bool(cfg.visibility.outlet.enabled),
                "dependencies": [],
                "empty": True,
                "publicListening": False,
                "capability": None,
            }
        except Exception as exc:  # noqa: BLE001
            notes.append(f"无法读取公网出口状态：{exc}")
            base_outlet = {
                "enabled": bool(cfg.visibility.outlet.enabled),
                "dependencies": [],
                "empty": True,
                "publicListening": False,
                "capability": None,
            }
        for dep in base_outlet.get("dependencies") or []:
            if dep.get("listen_host") and dep.get("listen_port"):
                add_verification_binding(
                    {
                        "host": dep.get("listen_host"),
                        "port": dep.get("listen_port"),
                        "protocol": dep.get("protocol") or "http",
                        "address_family": dep.get("address_family"),
                        "mode": dep.get("mode") or "direct",
                    },
                    instance_id_value=dep.get("instance_id"),
                    instance_identity=dep.get("instance_identity"),
                )

    verification_plan = RoutePlan(
        workspace_id=plan.workspace_id if plan is not None else "",
        routes=tuple(verification_routes),
        policy_revision=int(getattr(plan, "policy_revision", 0) or 0),
    )
    listener_evidence = _evaluate_listeners(listener_checker, verification_plan)
    required_listener_evidence = (
        _scope_required_listener_evidence(listener_evidence, plan)
        if plan is not None
        else listener_evidence
    )

    platform_checks: dict[str, Any] = {}
    if docker_checker is not None:
        try:
            platform_checks["docker"] = _normalize_check_result(docker_checker())
        except Exception as exc:  # noqa: BLE001
            platform_checks["docker"] = {
                "status": "unknown",
                "detail": f"Docker 检查不可用：{exc}",
                "issues": [],
            }
    if wsl_checker is not None:
        try:
            platform_checks["wsl"] = _normalize_check_result(wsl_checker())
        except Exception as exc:  # noqa: BLE001
            platform_checks["wsl"] = {
                "status": "unknown",
                "detail": f"WSL 检查不可用：{exc}",
                "issues": [],
            }

    ports = dict(host_ports or {})
    if not ports and workspace is not None and registry is not None:
        ports = _manifest_host_ports(workspace, registry)

    instances: dict[str, Any] = {}
    host_port_cache: dict[int, dict[str, Any]] = {}
    listener_endpoints = listener_evidence.get("endpoints") or {}
    for row in instance_rows:
        iid = str(row.get("id") or "")
        if not iid:
            continue
        materials = materials_by_instance.get(iid)
        if materials is None:
            instances[iid] = _unmanaged_snapshot(iid, ports.get(iid))
            continue
        host_port_value = ports.get(iid)
        host_port_evidence = None
        if host_port_value is not None:
            port_int = int(host_port_value)
            if port_int in host_port_cache:
                host_port_evidence = host_port_cache[port_int]
            else:
                endpoint_key = _endpoint_text("127.0.0.1", port_int)
                covered = (
                    bool(listener_evidence.get("available"))
                    and endpoint_key in listener_endpoints
                )
                if covered:
                    listener_state = str(listener_endpoints.get(endpoint_key) or "unknown")
                    mapped_status = {
                        "ok": "ok",
                        "foreign": "ok",
                        "missing": "missing",
                    }.get(listener_state, "unknown")
                    host_port_evidence = {
                        "status": mapped_status,
                        "detail": "复用同一端点的监听核验结果",
                    }
                elif host_port_checker is not None:
                    host_port_evidence = _normalize_host_port_result(
                        _call_host_port_checker(host_port_checker, iid, port_int)
                    )
                if host_port_evidence is not None:
                    host_port_cache[port_int] = host_port_evidence
        row_status = str(row.get("status") or "").strip().lower()
        row_desired = str(row.get("desired_state") or "").strip().lower()
        instance_stopped = (
            applied_matches and row_status == "stopped" and row_desired in ("", "stopped")
        )
        instances[iid] = _instance_snapshot_from_materials(
            materials,
            manifest_plan=plan,
            apply_state=apply_state,
            runtime_evidence=runtime_evidence,
            operations_unavailable=operations_error is not None,
            reservations_unavailable=reservations_error is not None,
            listener_evidence=listener_evidence,
            host_port=host_port_value,
            host_port_evidence=host_port_evidence,
            gateway_running=gateway_running,
            workspace_root=workspace_root,
            required_listener_evidence=required_listener_evidence,
            default_lan_networks=_effective_default_lan_networks(cfg),
            tls_enabled_flag=bool(tls_enabled(cfg)),
            instance_stopped=instance_stopped,
        )
    for key, group in orphan_groups.items():
        if not group["routes"] and not group["reservations"]:
            continue
        target_key = key
        suffix = 2
        while target_key in instances:
            target_key = f"{key}:{suffix}"
            suffix += 1
        instances[target_key] = _orphan_snapshot(
            group,
            listener_evidence=listener_evidence,
            runtime_evidence=runtime_evidence,
            workspace_root=workspace_root,
        )

    outlet: dict[str, Any] | None = None
    if new_model and base_outlet is not None:
        try:
            outlet = outlet_status(
                registry,
                cfg,
                verification={
                    "listener": listener_evidence,
                    "gateway_running": gateway_running,
                },
                dependencies=base_outlet.get("dependencies") or [],
            )
        except Exception:
            outlet = dict(base_outlet)
            outlet["publicListening"] = False
            outlet.setdefault("publicListeningStatus", "unknown")

    # 最近操作记录：真实查询、脱敏、按时间倒序稳定排序、可按实例过滤。
    recent_ops: list[dict[str, Any]] = []
    recent_error = operations_error
    if registry is not None and operations_error is None:
        try:
            if instance_id is not None:
                try:
                    filtered_ops = list_operations(
                        registry, instance_id=str(instance_id), limit=500
                    )
                except Exception:  # noqa: BLE001
                    filtered_ops = [
                        op
                        for op in operations_all
                        if str(op.get("instance_id") or "") == str(instance_id)
                    ]
                filtered_ops = _merge_operations(
                    filtered_ops,
                    [op for op in unfinished_all if op.get("instance_id") == instance_id],
                )
            else:
                filtered_ops = operations_all
            limit = max(1, min(int(recent_operations_limit or 10), 100))
            for op in filtered_ops[:limit]:
                recent_ops.append(_redact_operation(op, workspace_root))
        except Exception as exc:  # noqa: BLE001
            recent_error = str(exc)
    recent_status: dict[str, Any] = {
        "status": "unavailable" if recent_error else "ok",
        "error": _redact_text(recent_error, workspace_root) if recent_error else None,
    }
    if recent_error:
        notes.append(f"最近操作记录不可用：{recent_status['error']}")

    from local_webpage_access.visibility_policy import workspace_visibility_revision

    try:
        manager_port = int(getattr(cfg, "managerPort", 17800))
    except (TypeError, ValueError):
        manager_port = 17800
    recovery_url = f"http://127.0.0.1:{manager_port}/"
    recovery_available = bool(getattr(cfg, "managerEnabled", True))
    workspace_revision = workspace_visibility_revision(cfg)
    management_transport: dict[str, Any] | None = None
    if new_model:
        try:
            tls_req = management_tls_requirements(workspace, cfg)
            guide = ca_trust_guide(workspace)
            management_transport = {
                "scope": tls_req.get("scope"),
                "requiresHttps": bool(tls_req.get("requiresHttps")),
                "tlsMode": tls_req.get("tlsMode"),
                "port": tls_req.get("port"),
                "ready": bool(tls_req.get("ready")),
                "reasons": list(tls_req.get("reasons") or []),
                "rootCertPresent": bool(tls_req.get("rootCertPresent")),
                "rootFingerprint": tls_req.get("rootFingerprint"),
                "exportCommand": tls_req.get("exportCommand"),
                "plaintextFallback": False,
                "caPresent": bool(guide.get("present")),
                "caFingerprint": guide.get("fingerprint"),
            }
        except Exception as exc:  # noqa: BLE001
            management_transport = {
                "error": _redact_text(str(exc), workspace_root),
            }
    snapshot = {
        "model": model,
        "readOnly": True,
        "workspaceRevision": workspace_revision,
        "visibilityRevision": workspace_revision,
        "revision": workspace_revision,
        "managerPort": manager_port,
        "localRecoveryUrl": recovery_url,
        "localRecoveryAvailable": recovery_available,
        "localRecoveryHint": "本机回环恢复通道独立于远程管理范围；远程会话失联时请在本机打开此地址",
        "managementTransport": management_transport,
        "gateway": gateway_info,
        "management": (
            cfg.visibility.management.model_dump(mode="json") if new_model else None
        ),
        "applicationDefault": (
            cfg.visibility.applicationDefault.model_dump(mode="json") if new_model else None
        ),
        "outlet": outlet,
        "routePlan": {
            "present": plan is not None,
            "digest": plan.digest() if plan is not None else None,
            "policyRevision": getattr(plan, "policy_revision", None),
            "routeCount": len(plan.routes) if plan is not None else 0,
        },
        "runtime": {
            "status": (
                runtime_evidence["status"]
                if plan is not None
                else (
                    "not_running"
                    if gateway_running is False
                    else "not_configured"
                )
            ),
            "detail": runtime_evidence.get("detail") or "",
            "verified": bool(runtime_evidence.get("verified")),
            "gatewayRunning": gateway_running,
            "retryable": bool(runtime_evidence.get("retryable")),
        },
        "listeners": {
            "status": (
                required_listener_evidence.get("status")
                if plan is not None
                else "unknown"
            ),
            "missing": list(required_listener_evidence.get("missing") or []),
            "available": bool(required_listener_evidence.get("available")),
            "error": required_listener_evidence.get("error") or "",
            "requiredEndpoints": list(
                required_listener_evidence.get("requiredEndpoints") or []
            ),
            "residualEndpoints": list(
                required_listener_evidence.get("residualEndpoints") or []
            ),
        },
        "applyState": {
            "status": apply_state.get("status") if apply_state else None,
            "stage": apply_state.get("stage") if apply_state else None,
            "error": (
                _redact_text(apply_state.get("error"), workspace_root)
                if apply_state and apply_state.get("error")
                else None
            ),
            "appliedDigest": apply_state.get("applied_digest") if apply_state else None,
            "blockReuse": bool(apply_state.get("block_reuse")) if apply_state else False,
        },
        "instances": instances,
        "reservations": [
            {
                "port": r.get("port"),
                "addressFamily": r.get("address_family")
                or ("ipv6" if ":" in str(r.get("listen_host") or "") else "ipv4"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "instanceId": r.get("instance_id"),
                "instanceIdentity": r.get("instance_identity"),
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for r in reservations_all
        ],
        "reservationsStatus": {
            "status": "unavailable" if reservations_error is not None else "ok",
            "error": _redact_text(reservations_error, workspace_root) if reservations_error is not None else None,
        },
        "unfinishedOperations": [
            op.get("operation_id") for op in unfinished_all
        ],
        "recentOperations": recent_ops,
        "recentOperationsStatus": recent_status,
        "recentOperationsError": recent_status["error"],
        "platformChecks": platform_checks,
        "orphanRoutes": [
            {
                **_route_dict(route),
                "instanceId": group.get("instanceId"),
                "instanceIdentity": group.get("identity"),
            }
            for group in orphan_groups.values()
            for route in group["routes"]
        ],
        "orphanReservations": [
            {
                "port": r.get("port"),
                "addressFamily": r.get("address_family")
                or ("ipv6" if ":" in str(r.get("listen_host") or "") else "ipv4"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "instanceId": r.get("instance_id"),
                "instanceIdentity": r.get("instance_identity"),
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for group in orphan_groups.values()
            for r in group["reservations"]
        ],
        "notes": notes,
        "migrationRecovery": migration_recovery,
    }
    if new_model:
        share_summary = evaluate_http_share_doctor(snapshot, plan)
        from local_webpage_access.config import http_share_port

        try:
            share_port = http_share_port(cfg)
        except Exception:  # noqa: BLE001
            share_port = None
        internal_https = bool(tls_enabled(cfg))
        share_reasons: list[str] = []
        if not internal_https:
            share_reasons.append("工作区未启用内部 HTTPS，不能新开 HTTP 分享")
        if getattr(cfg, "staticGateway", None) != "caddy":
            share_reasons.append("当前后端不是 Caddy，不能新开 HTTP 分享")
        if snapshot["gateway"].get("restricted") or snapshot["gateway"].get("blocked"):
            share_reasons.append("网关受限或阻断，不能新开 HTTP 分享")
        if share_port is None:
            share_reasons.append("未配置 HTTP 分享入口端口")
        snapshot["httpShare"] = {
            "status": share_summary.get("status"),
            "detail": share_summary.get("detail"),
            "hint": share_summary.get("hint"),
            "verified": list(share_summary.get("verified") or []),
            "internalHttpsEnabled": internal_https,
            "sharePort": share_port,
            "available": not share_reasons,
            "reasons": share_reasons,
        }
    if instance_id is not None:
        snapshot["recentOperationsInstanceId"] = instance_id
    return _redact_payload(snapshot, workspace_root)


# ---- text formatting ---------------------------------------------------------


def format_visibility_snapshot_text(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"可见范围模型：{snapshot['model']}")
    migration = snapshot.get("migrationRecovery")
    if isinstance(migration, dict) and migration.get("message"):
        lines.append(f"迁移状态：{migration.get('message')}")
        if migration.get("hint"):
            lines.append(f"下一步：{migration.get('hint')}")
        for command in migration.get("nextCommands") or []:
            lines.append(f"  - {command}")
    gw = snapshot.get("gateway") or {}
    actual_text = gw.get("actualGateway") or "未核实"
    allowed_text = gw.get("allowedGateway")
    lines.append(
        f"网关：期望 {gw.get('expectedGateway')} / 允许 {allowed_text or '已阻断'} / 实际 {actual_text}"
    )
    if gw.get("state"):
        lines.append(f"网关状态：{gw.get('state')}")
    recovery = gw.get("recovery") if isinstance(gw.get("recovery"), dict) else {}
    if recovery.get("failureCategory") or recovery.get("recoveryAttempts"):
        lines.append(
            f"网关恢复：类别={recovery.get('failureCategory') or '无'} "
            f"尝试={recovery.get('recoveryAttempts') or 0} "
            f"下次重试={recovery.get('recoveryNextRetryAt') or '无'} "
            f"停止原因={recovery.get('recoveryStoppedReason') or '无'}"
        )
    if gw.get("blocked"):
        lines.append("启动阻断：" + str(gw.get("blockedReason") or "；".join(gw.get("reasons") or [])))
    if gw.get("running") is False:
        lines.append("网关进程：未运行")
    elif gw.get("running") is True:
        lines.append("网关进程：运行中")
    elif gw.get("actualGateway") is None:
        lines.append("网关进程：未核实（不根据配置推断实际后端）")
    if gw.get("restricted") and gw.get("actualGateway") == "builtin":
        lines.append("受限预览：builtin 仅本机回环运行，别名与远程访问不可用")
    elif gw.get("restricted"):
        lines.append("受限原因：" + "；".join(gw.get("reasons") or gw.get("restrictions") or []))
        for step in gw.get("steps") or []:
            lines.append(f"  补装/切换：{step}")
    elif gw.get("blocked"):
        for step in gw.get("steps") or []:
            lines.append(f"  恢复步骤：{step}")
    runtime = snapshot.get("runtime") or {}
    if runtime:
        lines.append(f"运行配置核实：{runtime.get('status')}")
    share = snapshot.get("httpShare")
    if isinstance(share, dict):
        share_line = f"HTTP 分享：{share.get('status') or 'unknown'}；{share.get('detail') or ''}".rstrip("；")
        if share.get("hint"):
            share_line += f"；下一步：{share.get('hint')}"
        lines.append(share_line)
        if share.get("reasons"):
            lines.append("HTTP 分享不可新开原因：" + "；".join(map(str, share.get("reasons") or [])))
    outlet = snapshot.get("outlet")
    if outlet is not None:
        deps = ", ".join(d["instance_id"] for d in outlet.get("dependencies") or []) or "无"
        lines.append(
            f"公网出口：{'已激活' if outlet.get('enabled') else '未激活'}（公开实例：{deps}）"
        )
        if outlet.get("enabled"):
            lines.append(
                f"公网监听核实：{outlet.get('publicListeningStatus', 'unknown')}"
            )
    for note in snapshot.get("notes") or []:
        lines.append(f"提示：{note}")
    for iid, entry in (snapshot.get("instances") or {}).items():
        lines.append(f"\n实例 {iid}：[{entry.get('statusLabel') or entry.get('status')}]")
        lines.append(f"  原因：{entry.get('reason')}")
        auth = entry.get("authorized") or {}
        if auth:
            public = auth.get("public")
            lines.append(
                f"  授权：私网={','.join(auth.get('private') or []) or '无'} "
                f"HTTP分享={','.join(auth.get('httpShareScopes') or []) or '无'} "
                f"公网={public['mode'] + '@' + str(public.get('listenHost')) + ':' + str(public.get('listenPort')) if public else '无'}"
            )
        if entry.get("possiblyPublic") and entry.get("status") != "effective":
            lines.append("  风险：公网入口可能仍未清理，请核实运行网关配置")
        for warning in entry.get("addressWarnings") or []:
            lines.append(f"  地址提示：{warning}")
        for url in entry.get("recommendedUrls") or []:
            kind = str(url.get("kind") or "")
            if kind.startswith("http-share-"):
                label = f"HTTP 分享 {kind[len('http-share-'):]}（明文，额外入口）"
            elif kind.startswith("private-"):
                secure = str(url.get("url") or "").lower().startswith("https://")
                prefix = "HTTPS 主地址" if secure else "HTTP 主地址（明文）"
                label = f"{prefix} {kind[len('private-'):]}"
            else:
                label = kind
            lines.append(f"  可用地址（{label}）：{url['url']}")
        share_info = entry.get("httpShare")
        if isinstance(share_info, dict) and share_info.get("status"):
            lines.append(f"  HTTP 分享状态：{share_info.get('status')}")
            for item in share_info.get("entries") or []:
                if isinstance(item, dict) and not item.get("verified"):
                    lines.append(
                        f"  HTTP 分享风险（{item.get('scope')}）："
                        f"{item.get('risk') or '未核实'}"
                    )
    recent = snapshot.get("recentOperations")
    if isinstance(recent, list):
        status = snapshot.get("recentOperationsStatus") or {}
        if status.get("status") == "unavailable":
            lines.append(f"\n最近操作：不可用（{status.get('error') or '查询失败'}）")
        elif recent:
            lines.append("\n最近操作：")
            for op in recent:
                lines.append(
                    f"  - {op.get('operationId')} [{op.get('kind')}] "
                    f"{op.get('status')} {op.get('stage') or ''}".rstrip()
                )
    return "\n".join(lines)


# ---- doctor checks -----------------------------------------------------------


def _doctor_instance_status(
    status: str,
    *,
    possibly_public: bool = False,
    block_reuse: bool = False,
    identity_state: str = "active",
) -> str:
    if identity_state == "recovery_required" or block_reuse:
        return "fail"
    if status in ("effective", "not_published", "retracted"):
        return "ok"
    if status in (
        "saved_not_effective",
        "residual_public",
        "retract_failed",
        "retracted_pending",
        "gateway_not_running",
    ):
        return "fail"
    if possibly_public and status != "effective":
        return "fail"
    return "unknown"


def evaluate_http_share_doctor(
    snapshot: dict[str, Any], plan: Any = None
) -> dict[str, Any]:
    """按授权/路由/监听证据评估私网 HTTP 分享诊断结论（不修改任何状态）。"""
    fails: list[str] = []
    warns: list[str] = []
    verified: list[str] = []
    gateway = snapshot.get("gateway") or {}
    gateway_restricted = bool(gateway.get("restricted"))
    runtime_status = str((snapshot.get("runtime") or {}).get("status") or "")
    listeners_info = snapshot.get("listeners") or {}
    for iid, entry in (snapshot.get("instances") or {}).items():
        if not isinstance(entry, dict):
            continue
        share = entry.get("httpShare")
        if not isinstance(share, dict):
            continue
        if share.get("corrupt"):
            warns.append(f"{iid}: 分享记录损坏或越权，待预览应用清理并重新核实")
        for item in share.get("entries") or []:
            if not isinstance(item, dict):
                continue
            scope = str(item.get("scope") or "")
            endpoint = f"{item.get('listenHost') or '-'}:{item.get('listenPort') or '-'}"
            path = str(item.get("pathPrefix") or "/")
            if item.get("actual") and not item.get("expected"):
                fails.append(f"{iid} {scope} 未授权或残留 HTTP 入口：{endpoint}{path}")
            elif item.get("expected") and not item.get("actual"):
                fails.append(f"{iid} {scope} 分享已授权但入口缺失：{endpoint}{path}")
            elif item.get("expected") and item.get("actual") and not item.get("verified"):
                reason = str(item.get("risk") or "入口未核实")
                if (
                    gateway_restricted
                    or runtime_status in ("unknown", "not_configured", "not_running")
                    or listeners_info.get("available") is False
                ):
                    warns.append(f"{iid} {scope} 分享入口待核实：{endpoint}{path}（{reason}）")
                else:
                    fails.append(f"{iid} {scope} 分享入口核实失败：{endpoint}{path}（{reason}）")
            elif item.get("expected") and item.get("verified"):
                verified.append(f"{iid}:{scope}@{endpoint}{path}")
    for route in snapshot.get("orphanRoutes") or []:
        if not isinstance(route, dict):
            continue
        if route.get("scope") == "private" and str(route.get("protocol")) == "http":
            fails.append(
                f"孤儿/残留 HTTP 路由：{route.get('listenHost')}:{route.get('listenPort')}"
                f"{route.get('pathPrefix') or '/'}"
            )
    if plan is not None:
        try:
            for route in getattr(plan, "routes", ()):
                if (
                    getattr(route, "scope", None) == "management"
                    and str(getattr(route, "protocol", "")) == "http"
                    and str(getattr(route, "access_mode", "")) != "local"
                ):
                    fails.append(
                        f"远程管理面明文入口：{route.listen_host}:{route.listen_port}"
                    )
        except Exception:  # noqa: BLE001
            pass
    if fails:
        all_items = fails + warns
        detail = "；".join(all_items[:8])
        if len(all_items) > 8:
            detail += f"；等 {len(all_items)} 项"
        return {
            "status": "fail",
            "detail": detail,
            "hint": "运行 `lwa access show --json` 核实入口与风险；"
            "关闭未授权分享使用 `lwa access set <实例> --http-share none --preview`，"
            "并确认旧 HTTP 监听和路径已关闭",
            "verified": verified,
        }
    if warns:
        return {
            "status": "warn",
            "detail": "；".join(warns[:8]),
            "hint": "补齐运行配置与监听证据后重试 `lwa doctor`；已核实入口仍以快照为准",
            "verified": verified,
        }
    if verified:
        return {
            "status": "ok",
            "detail": f"已核实私网 HTTP 分享 {len(verified)} 个入口：" + ", ".join(verified[:6]),
            "hint": None,
            "verified": verified,
        }
    return {
        "status": "ok",
        "detail": "未开启私网 HTTP 分享；未发现未授权明文入口",
        "hint": None,
        "verified": [],
    }


def visibility_doctor_checks(
    workspace: Any,
    config: Any = None,
    registry: Any = None,
    *,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    docker_checker: Callable[[], Any] | None = None,
    wsl_checker: Callable[[], Any] | None = None,
    host_port_checker: Any = None,
) -> dict[str, Any]:
    """按方式只诊断 LWA 自身资源；缺工具/权限/超时显示 unknown。"""
    cfg = config or load_config(workspace)
    new_model = uses_visibility_model(cfg)
    checks: list[dict[str, Any]] = []
    workspace_root = str(getattr(workspace, "root", workspace) or "") or None

    def add(
        name: str,
        status: str,
        detail: Any,
        hint: str | None = None,
        *,
        advisory: bool = False,
    ) -> None:
        item: dict[str, Any] = {
            "name": name,
            "status": status,
            "detail": _redact_text(detail, workspace_root),
        }
        if hint:
            item["hint"] = _redact_text(hint, workspace_root)
        if advisory:
            item["advisory"] = True
        checks.append(item)

    explicit_all_none = (
        runtime_loader is None
        and listener_checker is None
        and docker_checker is None
        and wsl_checker is None
    )
    probes: dict[str, Any] = {}
    if explicit_all_none and new_model and workspace is not None:
        probes = build_visibility_probes(workspace, cfg, registry)
        runtime_loader = probes.get("runtime_loader")
        listener_checker = probes.get("listener_checker")
        docker_checker = probes.get("docker_checker")
        wsl_checker = probes.get("wsl_checker")
        host_port_checker = probes.get("host_port_checker")
    gateway_running = probes.get("gateway_running", None)
    if explicit_all_none and not new_model:
        docker_checker = None
        wsl_checker = None

    if not new_model:
        add("visibility_model", "unknown", "旧工作区未启用可见范围新模型")
    else:
        add("visibility_model", "ok", "新模型 visibility v1")
        guard_reason: str | None = None
        classification: str | None = None
        classify_error: str | None = None
        try:
            from local_webpage_access.visibility_store import (
                classify_workspace,
                workspace_compile_guard,
            )

            try:
                classification = classify_workspace(workspace.root)
            except Exception as exc:  # noqa: BLE001
                classify_error = f"无法识别工作区模型状态：{exc}"
            if registry is not None:
                guard_reason = workspace_compile_guard(registry, workspace)
        except Exception as exc:  # noqa: BLE001
            guard_reason = f"无法核实工作区恢复/主机绑定状态：{exc}"
        recovery_diag = migration_journal_diagnostics(workspace) if workspace is not None else None
        recovery_hint = (
            recovery_diag.get("hint")
            if isinstance(recovery_diag, dict)
            else None
        ) or (
            "检查 local-web.yml、run/ 与 registry 迁移标记；先运行 "
            "`lwa workspace visibility-migrate-preview --json`，再按提示执行 "
            "`visibility-migrate-apply --confirm-recovery` 或 "
            "`visibility-migrate-restore --confirm-old-ports-reopen`"
        )
        if registry is None:
            add(
                "workspace_recovery",
                "unknown",
                classify_error
                or "registry 不可用，无法核实迁移状态与主机身份"
                + (f"（分类={classification}）" if classification else ""),
                recovery_hint,
            )
        elif guard_reason:
            add(
                "workspace_recovery",
                "fail",
                guard_reason,
                recovery_hint,
            )
        elif classify_error or classification == "recovery_required":
            add(
                "workspace_recovery",
                "fail",
                classify_error
                or "工作区处于 recovery_required 冲突态（配置/旧实例/迁移标记互相冲突），需先恢复",
                recovery_hint,
            )
        elif classification not in ("current", "migrated", "new"):
            add(
                "workspace_recovery",
                "fail",
                f"新模型工作区分类异常：{classification}，需先核对迁移状态",
                recovery_hint,
            )
        else:
            add("workspace_recovery", "ok", "工作区未处于迁移/恢复阻断态")

    snapshot = collect_visibility_snapshot(
        workspace,
        cfg,
        registry,
        runtime_loader=runtime_loader,
        listener_checker=listener_checker,
        host_port_checker=host_port_checker,
        gateway_running=gateway_running,
        docker_checker=docker_checker,
        wsl_checker=wsl_checker,
        auto_detect_gateway=False,
    )
    gw = snapshot.get("gateway") or {}
    gateway_restricted = bool(gw.get("restricted"))
    gateway_blocked = bool(gw.get("blocked"))
    add(
        "gateway",
        "fail" if gateway_blocked else "warn" if gateway_restricted else "ok",
        f"expected={gw.get('expectedGateway')} allowed={gw.get('allowedGateway')} "
        f"actual={gw.get('actualGateway')}"
        + ("" if gw.get("running") is None else f" running={gw.get('running')}"),
        gw.get("blockedReason") or ("；".join(gw.get("steps") or []) if gw.get("steps") else None),
    )
    if new_model:
        tls_req = management_tls_requirements(workspace, cfg)
        if tls_req["requiresHttps"] and not tls_req["ready"]:
            add(
                "management_tls",
                "fail",
                "；".join(tls_req["reasons"]),
                "运行 `lwa ca export` 并按指引信任根证书",
            )
        else:
            add(
                "management_tls",
                "ok" if tls_req["ready"] else "info",
                f"tls={tls_req['tlsMode']} port={tls_req['port']}",
            )
        guide = ca_trust_guide(workspace)
        if guide["present"]:
            add("ca_root", "ok", f"指纹 {guide['fingerprint']}")
        else:
            # 未启用内部 HTTPS 时 CA 尚未生成是正常初始状态，不应把整体锁死为 unknown。
            add(
                "ca_root",
                "unknown",
                "内部 CA 根证书尚未生成",
                guide["exportCommand"],
                advisory=not tls_req["requiresHttps"],
            )
    apply_state = read_apply_state(workspace)
    if apply_state:
        status = apply_state.get("status")
        block_reuse = bool(apply_state.get("block_reuse"))
        check_status = (
            "fail"
            if block_reuse
            else {
                "verified": "ok",
                "rolled_back": "warn",
                "failed": "fail",
                "unknown": "fail",
                "restart_unverified": "warn",
            }.get(str(status), "warn")
        )
        err_text = apply_state.get("error")
        detail = f"status={status} stage={apply_state.get('stage')}"
        if block_reuse:
            detail += " blockReuse=true"
        if err_text:
            detail += f" error={_redact_text(err_text, workspace_root)}"
        add("route_apply", check_status, detail)
    else:
        add("route_apply", "unknown", "尚无路由应用记录", advisory=new_model)
    plan = load_route_manifest(workspace)
    if plan is not None:
        runtime_info = snapshot.get("runtime") or {}
        runtime_status = str(runtime_info.get("status") or "unknown")
        if runtime_status == "matched":
            add("runtime_config", "ok", "运行配置匹配")
        elif runtime_status == "mismatch":
            add("runtime_config", "fail", str(runtime_info.get("detail") or "运行配置不匹配"))
        elif runtime_status == "not_running":
            add("runtime_config", "fail", "网关进程未运行，无法核实运行配置")
        elif runtime_loader is None:
            add("runtime_config", "unknown", "未提供运行配置核实器（不据此判定失败）")
        else:
            add(
                "runtime_config",
                "unknown",
                str(runtime_info.get("detail") or "无法读取运行配置"),
            )
        listener_info = snapshot.get("listeners") or {}
        listener_status = str(listener_info.get("status") or "unknown")
        if listener_status == "missing":
            missing = listener_info.get("missing") or []
            add("listeners", "fail", "缺少监听：" + ", ".join(map(str, missing)))
        elif listener_status == "foreign":
            missing = listener_info.get("missing") or []
            add(
                "listeners",
                "fail",
                "监听端口被非 LWA Caddy 进程占用：" + ", ".join(map(str, missing)),
            )
        elif listener_status == "ok":
            add("listeners", "ok", "实际监听已核实")
        elif listener_checker is None:
            add("listeners", "unknown", "未提供监听核实器（权限/工具限制时保持未知）")
        else:
            detail = str(listener_info.get("error") or "监听核实状态未知")
            add("listeners", "unknown", detail)
    else:
        add("route_plan", "unknown", "尚未生成路由清单", advisory=new_model)
    share_doctor = evaluate_http_share_doctor(snapshot, plan)
    add(
        "http_share",
        share_doctor["status"],
        share_doctor["detail"],
        share_doctor.get("hint"),
    )
    if registry is not None:
        ops_status = snapshot.get("recentOperationsStatus") or {}
        if ops_status.get("status") == "unavailable":
            add(
                "unfinished_operations",
                "unknown",
                f"操作日志不可用：{ops_status.get('error')}",
            )
        else:
            unfinished = snapshot.get("unfinishedOperations") or []
            add(
                "unfinished_operations",
                "warn" if unfinished else "ok",
                f"{len(unfinished)} 个未完成/运行中操作",
            )
        reservations_status = snapshot.get("reservationsStatus") or {}
        if reservations_status.get("status") == "unavailable":
            add(
                "reservations",
                "unknown",
                f"无法读取保留记录：{reservations_status.get('error')}",
            )
        else:
            try:
                reservations = snapshot.get("reservations") or []
                instances_by_identity = {
                    str(entry.get("instanceIdentity")): entry
                    for entry in (snapshot.get("instances") or {}).values()
                    if isinstance(entry, dict) and entry.get("instanceIdentity")
                }
                deleted_aliases = 0
                abnormal_reservations: list[dict[str, Any]] = []
                for reservation in reservations:
                    if not isinstance(reservation, dict):
                        continue
                    purpose = str(reservation.get("purpose") or "")
                    ident = str(reservation.get("instanceIdentity") or "")
                    entry = instances_by_identity.get(ident) if ident else None
                    if (
                        entry and entry.get("deletedAliasOnly") and not entry.get("possiblyPublic")
                        and purpose == "alias" and reservation.get("port") == 0
                    ):
                        deleted_aliases += 1
                        continue
                    healthy = bool(
                        entry
                        and entry.get("managed")
                        and not entry.get("orphan")
                        and str(entry.get("identityState") or "active") == "active"
                    )
                    if healthy and purpose == "public":
                        public = (entry.get("authorized") or {}).get("public") or {}
                        healthy = bool(
                            public
                            and public.get("listenPort") == reservation.get("port")
                            and str(public.get("listenHost") or "")
                            == str(reservation.get("listenHost") or "")
                        )
                    if not healthy:
                        abnormal_reservations.append(reservation)
                if abnormal_reservations:
                    ports = ", ".join(
                        sorted(
                            {
                                str(r.get("port"))
                                for r in abnormal_reservations
                                if r.get("port") is not None
                            }
                        )
                    )
                    add(
                        "reservations",
                        "warn",
                        f"{len(reservations)} 条资源保留，其中 {len(abnormal_reservations)} 条"
                        f"孤儿/撤回未完成/异常保留：{ports}",
                    )
                elif deleted_aliases:
                    add(
                        "reservations", "ok",
                        f"{len(reservations)} 条资源保留，其中 {deleted_aliases} 条仅保留已删实例别名（不占端口）",
                    )
                else:
                    add("reservations", "ok", f"{len(reservations)} 条资源保留均对应有效授权")
            except Exception as exc:  # noqa: BLE001
                add("reservations", "unknown", f"无法读取保留记录：{exc}")
    platform_checks = snapshot.get("platformChecks") or {}
    if docker_checker is not None:
        docker_result = platform_checks.get("docker")
        if docker_result is None:
            try:
                docker_result = _normalize_check_result(docker_checker())
            except Exception as exc:  # noqa: BLE001
                docker_result = {
                    "status": "unknown",
                    "detail": f"Docker 检查不可用：{exc}",
                }
        docker_status = str(docker_result.get("status") or "unknown")
        mapped = {
            "ok": "ok",
            "fail": "fail",
            "warn": "warn",
            "not_applicable": "info",
            "unknown": "unknown",
        }.get(docker_status, "unknown")
        add("docker_publish", mapped, str(docker_result.get("detail") or docker_status))
    if wsl_checker is not None:
        wsl_result = platform_checks.get("wsl")
        if wsl_result is None:
            try:
                wsl_result = _normalize_check_result(wsl_checker())
            except Exception as exc:  # noqa: BLE001
                wsl_result = {
                    "status": "unknown",
                    "detail": f"WSL 检查不可用：{exc}",
                }
        wsl_status = str(wsl_result.get("status") or "unknown")
        mapped = {
            "ok": "ok",
            "fail": "fail",
            "warn": "warn",
            "not_applicable": "info",
            "unknown": "unknown",
        }.get(wsl_status, "unknown")
        add("wsl_publish", mapped, str(wsl_result.get("detail") or wsl_status))
    # 每个实例状态与 CLI/管理页/Agent 使用同一快照结论。
    for iid, entry in (snapshot.get("instances") or {}).items():
        status_value = str(entry.get("status") or "unknown")
        identity_state = str(entry.get("identityState") or "active")
        doctor_status = _doctor_instance_status(
            status_value,
            possibly_public=bool(entry.get("possiblyPublic")),
            block_reuse=bool(apply_state.get("block_reuse")) if apply_state else False,
            identity_state=identity_state,
        )
        add(
            f"visibility_instance:{iid}",
            doctor_status,
            f"{status_value}：{entry.get('reason') or ''}"
            + ("（可能仍公开）" if entry.get("possiblyPublic") and status_value != "effective" else ""),
        )
    add(
        "external_reachability",
        "unknown",
        "LWA 不探测上层代理/外部网络，不能从本机 200 推断公网可达或撤回成功",
        "外部不可达时请按网络路径排查 NAT/防火墙/路由/代理回源；本诊断不修改系统网络",
        advisory=True,
    )
    active_checks = [item for item in checks if not item.get("advisory")]
    if any(item["status"] == "fail" for item in active_checks):
        overall = "fail"
    elif any(item["status"] == "unknown" for item in active_checks):
        overall = "unknown"
    elif any(item["status"] == "warn" for item in active_checks):
        overall = "warn"
    else:
        overall = "ok"
    return {
        "readOnly": True,
        "overall": overall,
        "checks": checks,
        "notes": ["按需诊断只检查 LWA 自身网关/监听/证书/路由；不扫描上层代理，不改系统网络"],
        "recentOperationsStatus": _redact_payload(
            snapshot.get("recentOperationsStatus"), workspace_root
        ),
    }


__all__ = [
    "STATUS_LABELS",
    "evaluate_http_share_doctor",
    "build_visibility_probes",
    "collect_visibility_snapshot",
    "format_visibility_snapshot_text",
    "migration_journal_diagnostics",
    "instance_visibility_snapshot",
    "visibility_doctor_checks",
]