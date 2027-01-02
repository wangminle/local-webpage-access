"""W05：管理面入口范围、请求来源校验、HTTPS 指引与防失联。

管理 HTML、静态资源、管理 API 与健康端点共享同一来源范围：只有 local / lan /
tailscale，永久拒绝 public。经网关转入管理服务的远程请求不能因为回环 peer 或本机
转发头而获得本机豁免，也不能把远程请求升级成本机 Agent。
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import re
import secrets
import ssl
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlsplit

from local_webpage_access.config import MANAGER_PORT_DEFAULT, MANAGER_TLS_PORT_DEFAULT
from local_webpage_access.visibility_policy import (
    ManagementPolicy,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
    digest_payload,
    workspace_visibility_revision,
)
from local_webpage_access.visibility_service import operation_locked as _operation_locked

TAILSCALE_V4 = ipaddress.IPv4Network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})


def parse_management_policy(value: ManagementPolicy | dict[str, Any]) -> ManagementPolicy:
    if isinstance(value, ManagementPolicy):
        return value
    return ManagementPolicy.model_validate(value)


class ManagementScopeDenied(VisibilityPolicyError):
    """管理入口/来源/Origin 被拒绝。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class ManagerRequestContext:
    client_host: str
    host_header: str = ""
    method: str = "GET"
    origin: str | None = None
    scheme: str = "http"
    path: str = "/"
    forwarded_for: str | None = None
    forwarded_proto: str | None = None
    forwarded_host: str | None = None
    forwarded: str | None = None
    real_ip: str | None = None
    fetch_site: str | None = None
    token_valid: bool = False
    wsl_boundary: bool = False
    entry_mode: str | None = None
    entry_port: int | None = None


@dataclass(frozen=True)
class ManagementAccessDecision:
    allowed: bool
    reason: str
    code: str
    local_session: bool
    via_gateway: bool
    source_ip: str
    source_kind: str
    requires_token: bool
    write_allowed: bool
    local_agent_allowed: bool
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "code": self.code,
            "localSession": self.local_session,
            "viaGateway": self.via_gateway,
            "sourceIp": self.source_ip,
            "sourceKind": self.source_kind,
            "requiresToken": self.requires_token,
            "writeAllowed": self.write_allowed,
            "localAgentAllowed": self.local_agent_allowed,
            "diagnostics": list(self.diagnostics),
        }


def _hostname(host_header: str) -> str:
    raw = (host_header or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("["):
        close = raw.find("]")
        return raw[1:close] if close != -1 else raw.strip("[]")
    if raw.count(":") == 1:
        name, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit():
            return name
    return raw


def _host_port(host_header: str) -> int | None:
    raw = (host_header or "").strip()
    if raw.startswith("["):
        close = raw.find("]")
        rest = raw[close + 1 :] if close != -1 else ""
        if rest.startswith(":") and rest[1:].isdigit():
            return int(rest[1:])
        return None
    if raw.count(":") == 1:
        _, maybe_port = raw.rsplit(":", 1)
        if maybe_port.isdigit():
            return int(maybe_port)
    return None


def _is_loopback(value: str) -> bool:
    try:
        return ipaddress.ip_address(value.strip("[]")).is_loopback
    except ValueError:
        return value.strip().lower() in LOCAL_HOSTNAMES


def _in_tailscale(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address in TAILSCALE_V4
    return address in TAILSCALE_V6


def _in_networks(value: str, networks: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    if not isinstance(address, ipaddress.IPv4Address):
        return False
    for raw in networks:
        try:
            network = ipaddress.IPv4Network(raw, strict=False)
        except ValueError:
            continue
        if address in network:
            return True
    return False


def _clean_source_token(value: str) -> str:
    token = (value or "").strip().strip('"')
    if token.startswith("["):
        close = token.find("]")
        if close != -1:
            return token[1:close].strip()
    if token.count(":") == 1:
        host, maybe_port = token.rsplit(":", 1)
        if maybe_port.isdigit():
            token = host
    return token.strip().strip("[]").strip()


def _forwarded_header_source(value: str) -> str:
    """从 RFC 7239 Forwarded 头取最靠近可信网关（最右）的 for=。"""
    if not value.strip():
        return ""
    element = value.split(",")[-1]
    for part in element.split(";"):
        key, sep, raw = part.partition("=")
        if sep and key.strip().lower() == "for":
            token = _clean_source_token(raw)
            if token.lower() == "unknown" or token.startswith("_"):
                return ""
            return token
    return ""


def _effective_source(ctx: ManagerRequestContext) -> tuple[str, bool, bool]:
    """返回 (source_ip, via_gateway, local_peer)。

    识别所有常见反代头（XFF / X-Real-IP / Forwarded / X-Forwarded-*）。存在任一
    反代头时一律不是本机直连；XFF/Forwarded 取最右侧（可信网关追加的真实来源），
    不信任客户端可伪造的最左跳。
    """
    peer = _clean_source_token(ctx.client_host or "")
    local_peer = _is_loopback(peer)
    forwarded_for = (ctx.forwarded_for or "").strip()
    real_ip = (getattr(ctx, "real_ip", None) or "").strip()
    forwarded = (getattr(ctx, "forwarded", None) or "").strip()
    forwarded_proto = (ctx.forwarded_proto or "").strip()
    forwarded_host = (getattr(ctx, "forwarded_host", None) or "").strip()
    via_gateway = bool(forwarded_for or real_ip or forwarded or forwarded_proto or forwarded_host)
    if via_gateway:
        if forwarded_for:
            hops = [item for item in forwarded_for.split(",") if item.strip()]
            source = _clean_source_token(hops[-1]) if hops else peer
        elif real_ip:
            source = _clean_source_token(real_ip.split(",")[-1])
        elif forwarded:
            source = _forwarded_header_source(forwarded) or peer
        else:
            source = peer
        return source, True, local_peer
    return peer, False, local_peer


def _parse_origin(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit((value or "").strip())
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return None
    if scheme not in ("http", "https") or not host:
        return None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, int(port)


def _host_entry_origin(entry: str, scheme: str, default_port: int) -> tuple[str, str, int]:
    return scheme, _hostname(entry), int(_host_port(entry) or default_port)


def _origin_matches(
    origin: str,
    allowed_hosts: list[str] | tuple[str, ...] | None,
    *,
    scheme: str,
    default_port: int,
    fallback_host_header: str,
    fallback_scheme: str,
) -> bool:
    parsed_origin = _parse_origin(origin)
    if parsed_origin is None:
        return False
    if allowed_hosts:
        expected = {
            _host_entry_origin(str(entry), scheme, default_port)
            for entry in allowed_hosts
            if str(entry).strip()
        }
        return parsed_origin in expected
    # 没有服务端允许列表时，至少按完整 scheme+host+port 严格比对请求入口，
    # 且拒绝使用 Host 自比较作为可信身份来源的情形已由调用方 fail-closed。
    parsed_host = _parse_origin(f"{fallback_scheme}://{fallback_host_header}")
    return parsed_host is not None and parsed_origin == parsed_host


def _probe_path(workspace: Any, authority: str, nonce: str) -> Path:
    key = hashlib.sha256(f"{authority} {nonce}".encode()).hexdigest()
    return workspace.run / f"management-probe-{key}"


@contextlib.contextmanager
def management_probe(workspace: Any, authority: str) -> Iterator[str]:
    """首次启用时清单尚未核实，仅为这次 HTTPS 自检签发短时、单次凭据。"""
    nonce = secrets.token_hex(32)
    path = _probe_path(workspace, authority, nonce)
    path.touch(mode=0o600, exist_ok=False)
    try:
        yield f"LwaProbe {nonce}"
    finally:
        path.unlink(missing_ok=True)


def consume_management_probe(
    workspace: Any, ctx: ManagerRequestContext, authorization: str, tls_port: int
) -> bool:
    """限制在同一接口经 HTTPS 回源的健康检查，不给普通流量或管理 API 提前放行。"""
    if ctx.method != "GET" or ctx.path != "/api/health" or ctx.forwarded_proto != "https":
        return False
    if not re.fullmatch(r"LwaProbe [a-f0-9]{64}", authorization):
        return False
    if _host_port(ctx.host_header) != tls_port or not ctx.forwarded_for:
        return False
    source, _, _ = _effective_source(ctx)
    try:
        if ipaddress.ip_address(source) != ipaddress.ip_address(_hostname(ctx.host_header)):
            return False
        path = _probe_path(workspace, ctx.host_header, authorization.removeprefix("LwaProbe "))
        if not 0 <= time.time() - path.stat().st_mtime <= 5:
            return False
        path.unlink()
        return True
    except (ValueError, OSError):
        return False


def evaluate_manager_request(
    policy: ManagementPolicy | dict[str, Any],
    ctx: ManagerRequestContext,
    *,
    allowed_hosts: list[str] | tuple[str, ...] | None = None,
    manager_port: int = MANAGER_PORT_DEFAULT,
    management_tls_port: int = MANAGER_TLS_PORT_DEFAULT,
    tailscale_evidence_verified: bool | None = None,
    manage_route_ready: bool = True,
) -> ManagementAccessDecision:
    """按管理范围和入口核实来源、Host、Origin 与写入/Agent 权限。"""
    parsed = policy if isinstance(policy, ManagementPolicy) else parse_management_policy(policy)
    if parsed.scope not in ("local", "lan", "tailscale"):
        raise VisibilityPolicyError("管理面只允许 local / lan / tailscale")
    source, via_gateway, local_peer = _effective_source(ctx)
    host_name = _hostname(ctx.host_header)
    port = _host_port(ctx.host_header) or ctx.entry_port
    diagnostics: list[str] = []
    if ctx.wsl_boundary:
        diagnostics.append("wsl_nat_boundary")
    # 同机网关转发同样不是本机直连会话；本机回环恢复入口独立于远程管理
    # 范围、allowed_hosts 与远程路由就绪状态，必须始终可用。
    local_session = (
        local_peer
        and not via_gateway
        and not ctx.wsl_boundary
        and _is_loopback(source)
        and (not host_name or host_name in LOCAL_HOSTNAMES)
    )
    if not local_session and not manage_route_ready:
        return ManagementAccessDecision(
            allowed=False,
            reason="管理入口未就绪",
            code="management_route_not_ready",
            local_session=False,
            via_gateway=via_gateway,
            source_ip=source,
            source_kind="unknown",
            requires_token=True,
            write_allowed=False,
            local_agent_allowed=False,
            diagnostics=tuple(diagnostics),
        )

    if local_session:
        write_allowed = True
        if ctx.method.upper() in {"GET", "HEAD", "OPTIONS"}:
            write_allowed = True
        else:
            origin = (ctx.origin or "").rstrip("/")
            expected = f"{ctx.scheme}://{ctx.host_header}".rstrip("/")
            if origin and origin != expected and not ctx.token_valid:
                # 再做一次规范化检查（默认端口/大小写），避免仅字符串比较漏判。
                if not _origin_matches(
                    origin,
                    None,
                    scheme=ctx.scheme,
                    default_port=manager_port,
                    fallback_host_header=ctx.host_header,
                    fallback_scheme=ctx.scheme,
                ):
                    write_allowed = False
            # W17.3：Sec-Fetch-Site 明确标记为跨站/同站（非同源）的写请求，即使
            # 缺失 Origin 也不能当本机直连放行；显式携带有效 token 时仍允许。
            fetch_site = str(ctx.fetch_site or "").strip().lower()
            if (
                fetch_site
                and fetch_site not in {"same-origin", "none"}
                and not ctx.token_valid
            ):
                write_allowed = False
        allowed = write_allowed
        return ManagementAccessDecision(
            allowed=allowed,
            reason="本机直连管理会话" if allowed else "本机跨源写请求被拒绝",
            code="ok" if allowed else "origin_mismatch",
            local_session=True,
            via_gateway=False,
            source_ip=source,
            source_kind="local",
            requires_token=False,
            write_allowed=write_allowed,
            # 本机直连会话可进入 Agent M1 鉴权（凭据仍由 Agent 端点强制校验，
            # 缺 token 返回 401；远程/经网关会话始终不得升级为本机 owner）。
            local_agent_allowed=bool(host_name in LOCAL_HOSTNAMES),
            diagnostics=tuple(diagnostics),
        )

    # 远程/经网关请求：仅 local 范围直接拒绝；与 allowed_hosts 是否提供无关，
    # 不能因同时提供 allowed_hosts 而漏进后续 tailscale 分支。
    if parsed.scope == "local":
        return ManagementAccessDecision(
            allowed=False,
            reason="管理范围仅本机，拒绝远程或经网关转入的请求",
            code="scope_denied",
            local_session=False,
            via_gateway=via_gateway,
            source_ip=source,
            source_kind="remote",
            requires_token=True,
            write_allowed=False,
            local_agent_allowed=False,
            diagnostics=tuple(diagnostics),
        )
    # 先核对入口 Host/端口，再核对来源范围。
    expected_port = management_tls_port if parsed.scope != "local" else manager_port
    if port is not None:
        expected_ports = {expected_port}
        if allowed_hosts:
            explicit_ports = {
                int(_host_port(str(h)))
                for h in allowed_hosts
                if str(h).strip() and _host_port(str(h)) is not None
            }
            if explicit_ports:
                expected_ports = explicit_ports
        if port not in expected_ports:
            return ManagementAccessDecision(
                allowed=False,
                reason=f"管理入口端口不匹配：{port}",
                code="host_mismatch",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind="remote",
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
    if allowed_hosts:
        allowed_names = {_hostname(h) for h in allowed_hosts}
        if not host_name or host_name not in allowed_names:
            return ManagementAccessDecision(
                allowed=False,
                reason=f"Host 头不属于已授权管理入口：{host_name or '(空)'}",
                code="host_mismatch",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind="remote",
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )

    if parsed.scope == "lan":
        if not _in_networks(source, parsed.networks):
            return ManagementAccessDecision(
                allowed=False,
                reason=f"来源 {source or '(未知)'} 不在已授权 LAN 网段内",
                code="source_denied",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind="lan",
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
        source_kind = "lan"
    else:  # tailscale
        if not _in_tailscale(source):
            return ManagementAccessDecision(
                allowed=False,
                reason=f"来源 {source or '(未知)'} 不属于 Tailscale 地址段",
                code="source_denied",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind="tailscale",
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
        if tailscale_evidence_verified is not True:
            diagnostics.append("tailscale_path_unverified")
            return ManagementAccessDecision(
                allowed=False,
                reason="Tailscale 路径证据缺失或未核实，拒绝远程管理入口",
                code="source_evidence_missing",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind="tailscale",
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
        source_kind = "tailscale"

    # 已授权远程来源仍需令牌；写请求校验 Origin/同源，无 Origin 的 token CLI 放行。
    if (ctx.fetch_site or "").lower() == "cross-site":
        return ManagementAccessDecision(
            allowed=False,
            reason="跨站写请求被拒绝",
            code="origin_mismatch",
            local_session=False,
            via_gateway=via_gateway,
            source_ip=source,
            source_kind=source_kind,
            requires_token=True,
            write_allowed=False,
            local_agent_allowed=False,
            diagnostics=tuple(diagnostics),
        )
    origin = (ctx.origin or "").rstrip("/")
    if origin:
        # 远程 Origin 必须同时匹配 scheme/host/port；缺少服务端允许主机列表时
        # fail-closed，绝不把请求 Host 当作可信身份自比较。
        if not allowed_hosts:
            return ManagementAccessDecision(
                allowed=False,
                reason="Origin 校验缺少已授权管理入口主机列表",
                code="origin_mismatch",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind=source_kind,
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
        expected_scheme = "https" if parsed.scope != "local" else (ctx.scheme or "http")
        if not _origin_matches(
            origin,
            allowed_hosts,
            scheme=expected_scheme,
            default_port=expected_port,
            fallback_host_header=ctx.host_header,
            fallback_scheme=ctx.scheme,
        ):
            return ManagementAccessDecision(
                allowed=False,
                reason="Origin 与管理入口不一致",
                code="origin_mismatch",
                local_session=False,
                via_gateway=via_gateway,
                source_ip=source,
                source_kind=source_kind,
                requires_token=True,
                write_allowed=False,
                local_agent_allowed=False,
                diagnostics=tuple(diagnostics),
            )
    write_allowed = bool(ctx.token_valid)
    allowed = bool(ctx.token_valid)
    return ManagementAccessDecision(
        allowed=allowed,
        reason="ok" if allowed else "缺少或无效管理令牌",
        code="ok" if allowed else "unauthorized",
        local_session=False,
        via_gateway=via_gateway,
        source_ip=source,
        source_kind=source_kind,
        requires_token=True,
        write_allowed=write_allowed,
        # 远程请求绝不能升级为本机 Agent，即便携带有效管理令牌。
        local_agent_allowed=False,
        diagnostics=tuple(diagnostics),
    )


# ---- 管理面变更预览、确认与防失联 -------------------------------------------


def _normalize_entry_host(value: Any) -> str | None:
    if value is None:
        return None
    raw = str(value).strip().lower()
    if not raw:
        return None
    host = _hostname(raw)
    if not host:
        return raw
    try:
        return str(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        return host


def preview_management_change(
    current: ManagementPolicy | dict[str, Any],
    target: ManagementPolicy | dict[str, Any],
    *,
    session_source: str = "127.0.0.1",
    session_kind: str = "local",
    entry_host: str | None = None,
    local_recovery_url: str = "http://127.0.0.1:17800/",
    local_recovery_available: bool = True,
    workspace: Any = None,
    workspace_scope: Any = None,
    config: Any = None,
) -> dict[str, Any]:
    """返回管理范围变更影响、当前会话是否失联、确认摘要与恢复指引。"""
    cur = current if isinstance(current, ManagementPolicy) else parse_management_policy(current)
    tgt = target if isinstance(target, ManagementPolicy) else parse_management_policy(target)
    tgt_data = tgt.model_dump(mode="json")
    cur_data = cur.model_dump(mode="json")
    normalized_entry_host = _normalize_entry_host(entry_host)
    if workspace_scope is None and workspace is not None:
        from local_webpage_access.visibility_store import workspace_identity_scope

        workspace_scope = workspace_identity_scope(workspace)

    def _session_kept(policy: ManagementPolicy) -> bool:
        if session_kind == "local" or _is_loopback(session_source):
            # 本机回环恢复通道始终保留。
            return True
        if policy.scope == "lan":
            if not _in_networks(session_source, policy.networks):
                return False
        elif policy.scope == "tailscale":
            if not _in_tailscale(session_source):
                return False
        else:
            return False
        # 来源 IP 仍被允许还不够：当前浏览器使用的管理入口地址也必须仍被
        # 目标策略覆盖，否则移除当前入口网段会在同一请求后立即 host_mismatch。
        if normalized_entry_host:
            try:
                entry_ip = ipaddress.ip_address(normalized_entry_host)
            except ValueError:
                entry_ip = None
            if entry_ip is not None:
                if policy.scope == "lan":
                    return _in_networks(str(entry_ip), policy.networks)
                if policy.scope == "tailscale":
                    return _in_tailscale(str(entry_ip))
                return False
        return True

    # 会话来源已由守卫核实。/32 客户端授权无需包含服务器接口自身，
    # 不能把当前接口不在来源列表中误判为“本来就没有访问权”。
    current_ok = _session_kept(cur)
    target_ok = _session_kept(tgt)
    loses_access = bool((current_ok or normalized_entry_host) and not target_ok and cur != tgt)
    added_entries: list[str] = []
    removed_entries: list[str] = []
    if cur.scope != tgt.scope:
        if cur.scope != "local":
            removed_entries.append(cur.scope)
        if tgt.scope != "local":
            added_entries.append(tgt.scope)
    if cur.scope == "lan" and tgt.scope == "lan":
        for net in sorted(set(cur.networks) - set(tgt.networks)):
            removed_entries.append(net)
        for net in sorted(set(tgt.networks) - set(cur.networks)):
            added_entries.append(net)
    requirements: dict[str, Any] | None = None
    if workspace is not None:
        cfg = config
        if cfg is None:
            from local_webpage_access.config import load_config

            cfg = load_config(workspace)
        if getattr(cfg, "visibility", None) is not None:
            target_config = cfg.model_copy(
                update={
                    "visibility": cfg.visibility.model_copy(update={"management": tgt})
                }
            )
            requirements = management_tls_requirements(workspace, target_config)
            requirements.pop("rootCertPath", None)
    payload: dict[str, Any] = {
        "current": cur_data,
        "target": tgt_data,
        "sessionSource": session_source,
        "sessionKind": session_kind,
        "entryHost": normalized_entry_host,
        "losesSessionAccess": loses_access,
        "managementTransport": requirements,
    }
    if workspace_scope is not None:
        payload["workspace"] = workspace_scope
    digest = digest_payload(payload)
    recovery_available = bool(local_recovery_available)
    if recovery_available:
        recovery_hint = (
            "变更不影响管理器回环监听；如远程会话失效，请在本机访问 "
            f"{local_recovery_url} 或执行 `lwa manager visibility set local` 恢复。"
        )
    else:
        recovery_hint = (
            "管理服务当前已禁用（managerEnabled=false），本机恢复地址未提供服务；"
            "请先启用管理服务后在本机访问 "
            f"{local_recovery_url}，或执行 `lwa manager visibility set local` 恢复。"
        )
    return {
        "current": cur_data,
        "target": tgt_data,
        "entryHost": normalized_entry_host,
        "changed": cur_data != tgt_data,
        "addedEntries": added_entries,
        "removedEntries": removed_entries,
        "losesSessionAccess": loses_access,
        "requiresConfirmation": cur_data != tgt_data and (loses_access or cur.scope != tgt.scope),
        "confirmationDigest": digest,
        "confirmation_digest": digest,
        "previewDigest": digest,
        "localRecoveryUrl": local_recovery_url,
        "localRecoveryAvailable": recovery_available,
        "localRecoveryHint": recovery_hint,
        "localRecoveryRetained": True,
        "managementTransport": requirements,
        "blocked": bool(requirements is not None and not requirements["ready"]),
        "blockedReasons": list(requirements["reasons"]) if requirements is not None else [],
    }


@contextlib.contextmanager
def _workspace_operation_registry(workspace: Any, registry: Any = None) -> Iterator[Any]:
    if registry is not None:
        yield registry
        return
    from local_webpage_access.registry import Registry

    db_path = getattr(workspace, "db_path", None)
    if db_path is None:
        db_path = Path(getattr(workspace, "root", workspace)) / "registry" / "local-web.db"
    reg = Registry(Path(db_path))
    reg.open()
    try:
        yield reg
    finally:
        reg.close()


def _management_change_confirmed(
    workspace: Any,
    config: Any,
    raw_digest: str | None,
    current: Any,
    target_policy: ManagementPolicy,
    preview: dict[str, Any],
    *,
    recovery_url: str,
    recovery_available: bool,
    verify_entry: Callable[[dict[str, Any]], Any] | None,
    verify_old_entry_cleanup: Callable[[dict[str, Any]], Any] | None,
    gateway: Any,
) -> dict[str, Any]:
    from local_webpage_access.config_edit import save_workspace_visibility

    new_policy = current.model_copy(update={"management": target_policy})
    # raw_digest 来自加载 current 的同一份磁盘快照：期间若被并发改写则 CAS 失败。
    # 管理范围变更不得改变其他策略字段（应用默认/出口保持不变）。
    save_workspace_visibility(
        workspace,
        new_policy,
        expected_digest=raw_digest,
    )

    def _rollback(reason: str) -> None:
        # 先恢复原配置（本机回环恢复通道始终保留），再重放旧路由并核实；回滚失败
        # 必须如实写进错误文案，不能谎报“已回滚”而让磁盘停在目标范围。
        from local_webpage_access.config import load_config

        rollback_errors: list[str] = []
        try:
            save_workspace_visibility(workspace, current)
        except Exception as exc:  # noqa: BLE001
            rollback_errors.append(f"恢复原配置失败：{exc}")
        restored_visible = getattr(current, "visibility", None) or current
        restored_management = getattr(restored_visible, "management", None)
        if rollback_errors:
            restored_management = None
        else:
            try:
                disk_cfg = load_config(workspace)
                disk_vis = getattr(disk_cfg, "visibility", None)
                disk_mgmt = getattr(disk_vis, "management", None)
                if disk_mgmt is None or parse_management_policy(
                    disk_mgmt.model_dump(mode="json")
                ) != parse_management_policy(
                    current.management.model_dump(mode="json")
                ):
                    rollback_errors.append("恢复后的配置文件管理范围与预期不一致")
                    restored_management = None
                else:
                    restored_management = disk_mgmt
            except Exception as exc:  # noqa: BLE001
                rollback_errors.append(f"回读恢复后的配置失败：{exc}")
                restored_management = None
        apply_mgmt = getattr(gateway, "apply_management_route", None) if gateway is not None else None
        if restored_management is not None and callable(apply_mgmt):
            try:
                rollback_result = apply_mgmt(target_policy=restored_management)
                if isinstance(rollback_result, dict):
                    if rollback_result.get("applied", True) is not True:
                        rollback_errors.append("网关未应用旧管理范围")
                    if rollback_result.get("newEntryVerified") is False:
                        rollback_errors.append("网关未能核实旧管理入口")
            except Exception as exc:  # noqa: BLE001
                rollback_errors.append(f"网关重放旧管理范围失败：{exc}")
        elif rollback_errors and callable(apply_mgmt):
            # 配置未能确认恢复时绝不把新范围当作旧范围重放。
            rollback_errors.append("配置未恢复，未尝试重放旧路由")
        elif restored_management is not None and gateway is not None and apply_mgmt is None:
            rollback_errors.append("网关缺少 apply_management_route，无法重放旧路由")
        if rollback_errors:
            rollback_exc = VisibilityPolicyError(
                "新管理入口核实失败，且回滚未完全确认（可能仍停留在新管理范围）："
                f"{reason or 'verification failed'}；回滚问题："
                + "；".join(rollback_errors)
            )
            rollback_exc.code = "management_rollback_unconfirmed"  # type: ignore[attr-defined]
            raise rollback_exc
        raise VisibilityPolicyError(
            f"新管理入口核实失败，已回滚原管理范围：{reason or 'verification failed'}"
        )

    entry: dict[str, Any] = {
        "scope": target_policy.scope,
        "networks": list(target_policy.networks),
        "protocol": "https" if target_policy.scope != "local" else "http",
    }
    verified = False
    verify_detail = ""
    old_cleanup: Any = "not_checked"
    gateway_result: dict[str, Any] | None = None
    if gateway is not None:
        apply_mgmt = getattr(gateway, "apply_management_route", None)
        if not callable(apply_mgmt):
            _rollback("网关缺少 apply_management_route 能力")
        assert callable(apply_mgmt)
        try:
            verdict = apply_mgmt(target_policy=target_policy)
        except Exception as exc:  # noqa: BLE001
            _rollback(str(exc))
        if isinstance(verdict, dict):
            gateway_result = verdict
            verified = verdict.get("newEntryVerified") is True and verdict.get("applied", True) is True
            verify_detail = str(verdict.get("reason") or "")
            old_cleanup = verdict.get("oldEntryCleanup") or "unknown"
            if old_cleanup not in ("verified_removed", "not_required"):
                verified = False
        elif verdict is False:
            _rollback("网关核实返回失败")
        else:
            verified = verdict is True
        if verify_entry is not None:
            try:
                extra = verify_entry(entry)
                if extra is False or isinstance(extra, str):
                    verified = False
                    verify_detail = str(extra or verify_detail)
            except Exception as exc:  # noqa: BLE001
                verified = False
                verify_detail = str(exc)
        if not verified:
            _rollback(verify_detail or "新管理入口未能核实")
    elif verify_entry is not None:
        try:
            verdict = verify_entry(entry)
            verified = verdict is True
            if isinstance(verdict, str):
                verified = False
                verify_detail = verdict
        except Exception as exc:  # noqa: BLE001
            verified = False
            verify_detail = str(exc)
        if not verified:
            _rollback(verify_detail)
        if verify_old_entry_cleanup is not None:
            try:
                old_cleanup = verify_old_entry_cleanup({
                    "scope": current.management.scope,
                    "networks": list(current.management.networks),
                })
            except Exception as exc:  # noqa: BLE001
                old_cleanup = f"unknown: {exc}"
        else:
            old_cleanup = "not_checked"
    else:
        # 低层调用未提供真实网关/核实回调：不谎报已生效，明确标记未核实。
        verified = False
        old_cleanup = "not_checked"

    return {
        "changed": True,
        "policy": target_policy.model_dump(mode="json"),
        "sessionLost": bool(preview["losesSessionAccess"]),
        # 路由/CLI 未实际核实新入口时绝不谎报已验证。
        "newEntryVerified": bool(verified),
        "newEntryVerification": "verified" if verified else ("not_checked" if verify_entry is None and gateway is None else "failed"),
        "oldEntryCleanup": old_cleanup,
        "gatewayApplied": gateway is not None and verified,
        "gateway": gateway_result,
        "localRecoveryAvailable": recovery_available,
        "localRecoveryUrl": recovery_url,
    }


@_operation_locked
def apply_management_change(
    workspace: Any,
    target: ManagementPolicy | dict[str, Any],
    *,
    preview_digest: str,
    confirmed: bool = False,
    session_source: str = "127.0.0.1",
    session_kind: str = "local",
    entry_host: str | None = None,
    verify_entry: Callable[[dict[str, Any]], Any] | None = None,
    verify_old_entry_cleanup: Callable[[dict[str, Any]], Any] | None = None,
    gateway: Any = None,
    operation_id: str | None = None,
    registry: Any = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """确认、保存并实际应用管理范围；失败回滚配置与路由，保留本机回环恢复。"""
    import uuid

    from local_webpage_access.config_edit import load_visibility_config_snapshot
    from local_webpage_access.visibility_store import (
        create_operation,
        get_operation,
        update_operation,
        workspace_identity_scope,
    )

    config, raw_digest = load_visibility_config_snapshot(workspace)
    if config.visibility is None:
        raise VisibilityPolicyError("旧工作区尚未启用可见范围新模型，拒绝修改管理范围")
    current = config.visibility
    target_policy = target if isinstance(target, ManagementPolicy) else parse_management_policy(target)
    recovery_url = f"http://127.0.0.1:{config.managerPort}/"
    recovery_available = bool(getattr(config, "managerEnabled", True))
    with _workspace_operation_registry(workspace, registry) as reg:
        scope = workspace_identity_scope(workspace, reg)
        op_payload = {
            "workspace": scope,
            "target": target_policy.model_dump(mode="json"),
            "preview_digest": preview_digest or None,
            "confirmed": bool(confirmed),
            "expected_revision": expected_revision,
            "session_source": session_source,
            "session_kind": session_kind,
            "entry_host": entry_host,
        }
        request_hash = digest_payload(op_payload)
        op_id = operation_id or f"vis-management-{uuid.uuid4().hex[:12]}"
        existing_op = get_operation(reg, op_id) if operation_id else None
        if existing_op is not None:
            if existing_op["request_hash"] != request_hash:
                raise VisibilityConflictError(f"操作 {op_id} 已存在但请求参数不同")
            if existing_op["status"] == "succeeded":
                result = dict(existing_op.get("result") or {})
                result["operation_id"] = op_id
                result["idempotent"] = True
                return result
            if existing_op["status"] in ("pending", "running"):
                exc = VisibilityBlockedError(f"操作 {op_id} 正在进行中，不能并发重试")
                exc.code = "operation_in_progress"  # type: ignore[attr-defined]
                raise exc
        if expected_revision is not None and workspace_visibility_revision(config) != expected_revision:
            exc = VisibilityConflictError("工作区可见范围已变更，请重新预览后再确认")
            exc.code = "stale_preview"  # type: ignore[attr-defined]
            raise exc
        preview = preview_management_change(
            current.management,
            target_policy,
            session_source=session_source,
            session_kind=session_kind,
            entry_host=entry_host,
            local_recovery_url=recovery_url,
            local_recovery_available=recovery_available,
            workspace=workspace,
            workspace_scope=scope,
            config=config,
        )
        if not preview_digest:
            exc = VisibilityPolicyError("管理范围变更缺少预览确认摘要，请先执行预览")
            exc.code = "missing_confirmation"  # type: ignore[attr-defined]
            raise exc
        if preview["confirmationDigest"] != preview_digest:
            exc = VisibilityPolicyError("管理范围预览已过期，请重新预览后再确认")
            exc.code = "stale_preview"  # type: ignore[attr-defined]
            raise exc
        if preview["requiresConfirmation"] and not confirmed:
            exc = VisibilityPolicyError("该管理范围变更需要确认（可能使当前远程会话失联）")
            exc.code = "confirmation_required"  # type: ignore[attr-defined]
            raise exc
        if not preview["changed"]:
            result = {
                "changed": False,
                "policy": current.management.model_dump(mode="json"),
                "sessionLost": False,
                "oldEntryCleanup": "not_required",
                "newEntryVerified": False,
                "newEntryVerification": "unchanged",
                "localRecoveryAvailable": recovery_available,
                "localRecoveryUrl": recovery_url,
                "operation_id": op_id,
                "idempotent": False,
            }
            if existing_op is None:
                create_operation(
                    reg,
                    operation_id=op_id,
                    kind="visibility.management",
                    payload=op_payload,
                    request_hash=request_hash,
                    workspace_id=scope.get("workspace_id"),
                    stage="no_change",
                    status="pending",
                )
            update_operation(reg, op_id, stage="no_change", status="succeeded", result=result)
            return result
        if target_policy.scope in ("lan", "tailscale"):
            target_config = config.model_copy(
                update={
                    "visibility": current.model_copy(update={"management": target_policy})
                }
            )
            requirements = management_tls_requirements(workspace, target_config)
            if not requirements["ready"]:
                raise VisibilityPolicyError(
                    "远程管理前置条件未满足，未写入配置："
                    + "；".join(requirements["reasons"])
                )
        if existing_op is None:
            create_operation(
                reg,
                operation_id=op_id,
                kind="visibility.management",
                payload=op_payload,
                request_hash=request_hash,
                workspace_id=scope.get("workspace_id"),
                stage="previewed",
                status="pending",
            )
        else:
            update_operation(reg, op_id, stage="previewed", status="pending")
        try:
            result = _management_change_confirmed(
                workspace,
                config,
                raw_digest,
                current,
                target_policy,
                preview,
                recovery_url=recovery_url,
                recovery_available=recovery_available,
                verify_entry=verify_entry,
                verify_old_entry_cleanup=verify_old_entry_cleanup,
                gateway=gateway,
            )
        except VisibilityPolicyError as exc:
            op = get_operation(reg, op_id)
            if op is not None and op["status"] in ("pending", "running"):
                code = getattr(exc, "code", None) or "rejected"
                update_operation(
                    reg,
                    op_id,
                    stage="rejected",
                    status="rejected"
                    if isinstance(exc, (VisibilityConflictError, VisibilityBlockedError))
                    else "failed",
                    error={"code": code, "message": str(exc)},
                )
            raise
        except Exception as exc:  # noqa: BLE001
            op = get_operation(reg, op_id)
            if op is not None and op["status"] in ("pending", "running"):
                update_operation(
                    reg,
                    op_id,
                    stage="failed",
                    status="failed",
                    error={"code": "internal_error", "message": str(exc)},
                )
            raise
        result["operation_id"] = op_id
        result["idempotent"] = False
        update_operation(reg, op_id, stage="verified", status="succeeded", result=result)
        return result


# ---- 管理 HTTPS 证书与 CA 指引 ----------------------------------------------


def _run_openssl(args: list[str]) -> str | None:
    try:
        result = subprocess.run(
            ["openssl", *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def normalize_certificate_name(value: Any) -> str:
    """W17.3：证书 SAN/Host 名称归一化——IPv6 压成规范形式并去方括号。"""
    import ipaddress

    raw = str(value or "").strip().strip("[]").lower()
    if not raw:
        return ""
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        return raw


def inspect_certificate(cert_path: Path) -> dict[str, Any]:
    """读取证书 SAN、有效期、指纹与颁发者；工具缺失返回 unknown。"""
    result: dict[str, Any] = {
        "path": str(cert_path),
        "exists": cert_path.is_file(),
        "status": "unknown",
        "sans": [],
        "notBefore": None,
        "notAfter": None,
        "validity": None,
        "sha256": None,
        "issuer": None,
        "reason": None,
    }
    if not cert_path.is_file():
        result.update({"status": "missing", "reason": "证书文件不存在"})
        return result
    text = _run_openssl(
        ["x509", "-in", str(cert_path), "-noout", "-text", "-fingerprint", "-sha256", "-dates", "-issuer"]
    )
    if text is None:
        result["reason"] = "openssl 不可用或证书无法解析"
        return result
    sans: list[str] = []
    san_match = re.search(
        r"X509v3 Subject Alternative Name:[^\n]*\n\s*(.+)", text, re.IGNORECASE
    )
    if san_match:
        for item in san_match.group(1).split(","):
            item = item.strip()
            if item.startswith("DNS:"):
                sans.append(item[4:].strip())
            elif item.startswith("IP Address:"):
                sans.append(item[len("IP Address:") :].strip())
    fingerprint = re.search(r"SHA256 Fingerprint=([0-9A-Fa-f:]+)", text, re.IGNORECASE)
    not_before = re.search(r"notBefore=(.+)", text)
    not_after = re.search(r"notAfter=(.+)", text)
    issuer = re.search(r"issuer=(.+)", text)
    not_before_text = not_before.group(1).strip() if not_before else None
    not_after_text = not_after.group(1).strip() if not_after else None
    validity: dict[str, Any] = {
        "valid": False,
        "expired": False,
        "notYetValid": False,
        "notBefore": not_before_text,
        "notAfter": not_after_text,
        "reason": None,
    }
    if not_before_text and not_after_text:
        try:
            import time as _time

            now = _time.time()
            start = ssl.cert_time_to_seconds(not_before_text)
            end = ssl.cert_time_to_seconds(not_after_text)
            expired = now > end
            not_yet = now < start
            validity.update(
                {
                    "valid": not expired and not not_yet,
                    "expired": expired,
                    "notYetValid": not_yet,
                    "reason": (
                        "证书已过期"
                        if expired
                        else ("证书尚未生效" if not_yet else None)
                    ),
                }
            )
        except (ValueError, OverflowError):
            validity["reason"] = "证书有效期无法解析"
    else:
        validity["reason"] = "证书有效期缺失"
    result.update(
        {
            "status": "ok",
            "sans": sans,
            "sha256": fingerprint.group(1).replace(":", "").lower() if fingerprint else None,
            "notBefore": not_before_text,
            "notAfter": not_after_text,
            "validity": validity,
            "issuer": issuer.group(1).strip() if issuer else None,
        }
    )
    return result


def validate_management_certificate(
    cert_path: Path,
    key_path: Path,
    hosts: list[str] | tuple[str, ...],
    *,
    root_cert_path: Path | None = None,
) -> dict[str, Any]:
    """校验管理证书覆盖名称、有效期、私钥匹配与工作区根信任。"""
    info = inspect_certificate(cert_path)
    reasons: list[str] = []
    if info["status"] != "ok":
        reasons.append(info.get("reason") or "证书不可用")
    else:
        sans = {normalize_certificate_name(item) for item in info["sans"]}
        missing = [
            host for host in hosts if normalize_certificate_name(host) not in sans
        ]
        if missing:
            reasons.append(f"证书名称未覆盖：{', '.join(missing)}")
        validity = info.get("validity") if isinstance(info.get("validity"), dict) else {}
        if validity.get("expired"):
            reasons.append("证书已过期")
        elif validity.get("notYetValid"):
            reasons.append("证书尚未生效")
        elif not validity.get("valid"):
            reasons.append("证书有效期无法解析或缺失")
    if not key_path.is_file():
        reasons.append("证书私钥不存在")
    else:
        key_pub = _run_openssl(
            ["pkey", "-in", str(key_path), "-pubout", "-passin", "pass:"]
        )
        if key_pub is None or not key_pub.strip():
            reasons.append("证书私钥无法解析或已加密")
        elif info["status"] == "ok":
            cert_pub = _run_openssl(["x509", "-in", str(cert_path), "-noout", "-pubkey"])
            if cert_pub is None or not cert_pub.strip():
                reasons.append("无法读取证书公钥")
            elif cert_pub.strip() != key_pub.strip():
                reasons.append("证书与私钥不匹配")
    if root_cert_path is not None:
        if not root_cert_path.is_file():
            reasons.append("工作区根证书不存在")
        elif info["status"] == "ok":
            chain = _run_openssl(
                ["verify", "-CAfile", str(root_cert_path), str(cert_path)]
            )
            if chain is None:
                reasons.append("证书不在工作区可信根下")
    return {
        "ok": not reasons,
        "reasons": reasons,
        "certificate": info,
        "rootFingerprint": (
            inspect_certificate(root_cert_path)["sha256"] if root_cert_path is not None else None
        ),
    }


def management_tls_requirements(
    workspace: Any,
    config: Any,
    hosts: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """给出管理入口传输要求：远程管理必须内部 HTTPS，拒绝明文降级。"""
    from local_webpage_access.static_gateway import (
        caddy_root_cert_fingerprint,
        caddy_root_cert_path,
    )
    from local_webpage_access.visibility_runtime import uses_visibility_model

    visibility = getattr(config, "visibility", None)
    scope = getattr(getattr(visibility, "management", None), "scope", "local")
    requires_https = scope in ("lan", "tailscale")
    tls_mode = getattr(config, "gatewayTls", "off")
    root_cert = caddy_root_cert_path(workspace)
    root_fp = caddy_root_cert_fingerprint(workspace)
    from local_webpage_access.config import (
        MANAGER_PORT_DEFAULT,
        MANAGER_TLS_PORT_DEFAULT,
    )

    result: dict[str, Any] = {
        "scope": scope,
        "requiresHttps": requires_https,
        "newModel": uses_visibility_model(config),
        "tlsMode": tls_mode,
        "port": int(getattr(config, "managerTlsPort", MANAGER_TLS_PORT_DEFAULT))
        if requires_https
        else int(getattr(config, "managerPort", MANAGER_PORT_DEFAULT)),
        "hosts": list(hosts),
        "rootCertPath": str(root_cert),
        "rootCertPresent": root_cert.is_file(),
        "rootFingerprint": root_fp,
        "exportCommand": "lwa ca export --out lwa-root-ca.crt",
        "plaintextFallback": False,
    }
    reasons: list[str] = []
    if requires_https and tls_mode != "internal":
        reasons.append("远程管理必须启用 gatewayTls=internal 内部 HTTPS，拒绝明文降级")
    if requires_https and not root_cert.is_file():
        reasons.append("工作区内部 CA 根证书尚未生成")
    if requires_https and getattr(config, "staticGateway", "caddy") != "caddy":
        reasons.append("远程管理需要 Caddy 内部 HTTPS 网关")
    result["ready"] = not reasons
    result["reasons"] = reasons
    return result


def ca_trust_guide(workspace: Any, *, expected_fingerprint: str | None = None) -> dict[str, Any]:
    """导出命令、当前根指纹与各平台首次安装指引（不跳过告警）。"""
    from local_webpage_access.cli.ca import _INSTALL_GUIDE
    from local_webpage_access.static_gateway import (
        caddy_root_cert_fingerprint,
        caddy_root_cert_path,
    )

    cert = caddy_root_cert_path(workspace)
    fp = caddy_root_cert_fingerprint(workspace)
    return {
        "rootCertPath": str(cert),
        "present": cert.is_file(),
        "fingerprint": fp,
        "fingerprintMatches": (
            None
            if expected_fingerprint is None
            else expected_fingerprint.replace(":", "").lower() == (fp or "").replace(":", "").lower()
        ),
        "exportCommand": "lwa ca export --out lwa-root-ca.crt",
        "installGuide": _INSTALL_GUIDE,
        "neverBypassWarnings": True,
        "renewalNote": "同一可信根下有效证书续签后复访无需重复确认；根变更需重新核验指纹。",
    }


__all__ = [
    "LOCAL_HOSTNAMES",
    "ManagementAccessDecision",
    "ManagementScopeDenied",
    "ManagerRequestContext",
    "apply_management_change",
    "ca_trust_guide",
    "evaluate_manager_request",
    "inspect_certificate",
    "management_tls_requirements",
    "preview_management_change",
    "validate_management_certificate",
]

# ---- W11.02 应用默认值（仅私有、仅新实例、不追溯） -------------------------


def preview_application_default_change(
    workspace: Any,
    target_private: list[str],
    *,
    config: Any = None,
) -> dict[str, Any]:
    from local_webpage_access.config import load_config
    from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
    from local_webpage_access.visibility_store import workspace_identity_scope

    cfg = config or load_config(workspace)
    if getattr(cfg, "visibility", None) is None:
        raise VisibilityBlockedError("旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换")
    target = ApplicationDefaultPolicy(private=list(target_private))
    current = cfg.visibility.applicationDefault
    payload = {
        "workspace": workspace_identity_scope(workspace),
        "current": current.model_dump(mode="json"),
        "target": target.model_dump(mode="json"),
    }
    digest = digest_payload(payload)
    return {
        "current": current.model_dump(mode="json"),
        "target": target.model_dump(mode="json"),
        "changed": current != target,
        "requiresConfirmation": False,
        "retroactive": False,
        "note": "仅影响之后新导入/新创建实例；已有实例私网/公网授权不变",
        "confirmationDigest": digest,
        "confirmation_digest": digest,
        "previewDigest": digest,
    }


@_operation_locked
def apply_application_default_change(
    workspace: Any,
    target_private: list[str],
    *,
    preview_digest: str,
    config: Any = None,
    operation_id: str | None = None,
    registry: Any = None,
    expected_revision: int | None = None,
    confirmed: bool = False,
) -> dict[str, Any]:
    import uuid

    from local_webpage_access.config_edit import (
        load_visibility_config_snapshot,
        save_workspace_visibility,
    )
    from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
    from local_webpage_access.visibility_store import (
        create_operation,
        get_operation,
        update_operation,
        workspace_identity_scope,
    )

    cfg, raw_digest = load_visibility_config_snapshot(workspace)
    visibility = getattr(cfg, "visibility", None)
    if visibility is None:
        raise VisibilityBlockedError("旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换")
    target = ApplicationDefaultPolicy(private=list(target_private))
    with _workspace_operation_registry(workspace, registry) as reg:
        scope = workspace_identity_scope(workspace, reg)
        op_payload = {
            "workspace": scope,
            "target": target.model_dump(mode="json"),
            "preview_digest": preview_digest or None,
            "expected_revision": expected_revision,
            "confirmed": bool(confirmed),
        }
        request_hash = digest_payload(op_payload)
        op_id = operation_id or f"vis-defaults-{uuid.uuid4().hex[:12]}"
        existing_op = get_operation(reg, op_id) if operation_id else None
        if existing_op is not None:
            if existing_op["request_hash"] != request_hash:
                raise VisibilityConflictError(f"操作 {op_id} 已存在但请求参数不同")
            if existing_op["status"] == "succeeded":
                result = dict(existing_op.get("result") or {})
                result["operation_id"] = op_id
                result["idempotent"] = True
                return result
            if existing_op["status"] in ("pending", "running"):
                exc = VisibilityBlockedError(f"操作 {op_id} 正在进行中，不能并发重试")
                exc.code = "operation_in_progress"  # type: ignore[attr-defined]
                raise exc
        if expected_revision is not None and workspace_visibility_revision(cfg) != expected_revision:
            exc = VisibilityConflictError("工作区可见范围已变更，请重新预览后再确认")
            exc.code = "stale_preview"  # type: ignore[attr-defined]
            raise exc
        preview = preview_application_default_change(workspace, target_private, config=cfg)
        if not preview_digest:
            exc = VisibilityPolicyError("应用默认值缺少预览确认摘要，请先执行预览")
            exc.code = "missing_confirmation"  # type: ignore[attr-defined]
            raise exc
        if preview["confirmationDigest"] != preview_digest:
            exc = VisibilityPolicyError("应用默认值预览已过期，请重新预览")
            exc.code = "stale_preview"  # type: ignore[attr-defined]
            raise exc
        if existing_op is None:
            create_operation(
                reg,
                operation_id=op_id,
                kind="visibility.application_default",
                payload=op_payload,
                request_hash=request_hash,
                workspace_id=scope.get("workspace_id"),
                stage="previewed",
                status="pending",
            )
        else:
            update_operation(reg, op_id, stage="previewed", status="pending")
        if not preview["changed"]:
            result = {
                "changed": False,
                "applicationDefault": preview["target"],
                "retroactive": False,
                "operation_id": op_id,
                "idempotent": False,
            }
            update_operation(reg, op_id, stage="no_change", status="succeeded", result=result)
            return result
        try:
            new_policy = visibility.model_copy(update={"applicationDefault": target})
            save_workspace_visibility(workspace, new_policy, expected_digest=raw_digest)
        except VisibilityPolicyError as exc:
            op = get_operation(reg, op_id)
            if op is not None and op["status"] in ("pending", "running"):
                code = getattr(exc, "code", None) or "rejected"
                update_operation(
                    reg,
                    op_id,
                    stage="rejected",
                    status="rejected"
                    if isinstance(exc, (VisibilityConflictError, VisibilityBlockedError))
                    else "failed",
                    error={"code": code, "message": str(exc)},
                )
            raise
        except Exception as exc:  # noqa: BLE001
            op = get_operation(reg, op_id)
            if op is not None and op["status"] in ("pending", "running"):
                update_operation(
                    reg,
                    op_id,
                    stage="failed",
                    status="failed",
                    error={"code": "internal_error", "message": str(exc)},
                )
            raise
        result = {
            "changed": True,
            "applicationDefault": target.model_dump(mode="json"),
            "retroactive": False,
            "note": "仅之后新实例采用该默认值；已有实例未改变",
            "operation_id": op_id,
            "idempotent": False,
        }
        update_operation(reg, op_id, stage="verified", status="succeeded", result=result)
        return result


__all__.extend(
    [
        "apply_application_default_change",
        "preview_application_default_change",
    ]
)
