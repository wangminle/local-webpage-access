"""W06：LAN / Tailscale 来源许可、路径证据与漂移处理。

地址选择与来源许可分离：网卡/地址枚举只提供前缀证据，授权只认策略中显式允许
的网段与已核实的私网路径。证据缺失、未验平台或路径不明时拒绝对应入口，保留
本机回环；绝不把全网卡或 IPv6 作为兜底。
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any, Iterable

from local_webpage_access.platform_detect import PLATFORM_LINUX, PLATFORM_MACOS
from local_webpage_access.visibility_policy import (
    VisibilityBlockedError,
    VisibilityPolicyError,
    digest_payload,
    normalize_lan_networks,
)

TAILSCALE_V4 = ipaddress.IPv4Network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
# platform_detect 统一返回 "macos"；保留 "darwin" 兼容旧调用/测试数据。
# WSL 必须是单独平台值（"wsl"），不能被误放行。
SUPPORTED_TAILSCALE_PLATFORMS = frozenset({"darwin", PLATFORM_MACOS, PLATFORM_LINUX})
UNSUPPORTED_TAILSCALE_PATH_KINDS = frozenset({"wsl", "user_space", "container", "unknown"})


class SourceDenied(VisibilityBlockedError):
    """来源路径不允许；带机器可读 code 与诊断。"""

    def __init__(self, message: str, *, code: str, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.diagnostics = diagnostics or {}


@dataclass(frozen=True)
class SourceDecision:
    allowed: bool
    scope: str
    reason: str
    code: str
    evidence_source: str
    conditions: tuple[str, ...] = ()
    invalid_reason: str | None = None
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "scope": self.scope,
            "reason": self.reason,
            "code": self.code,
            "evidenceSource": self.evidence_source,
            "conditions": list(self.conditions),
            "invalidReason": self.invalid_reason,
            "diagnostics": self.diagnostics,
        }


def is_tailscale_ip(value: str | None) -> bool:
    if not value:
        return False
    try:
        address = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return address in TAILSCALE_V4
    return address in TAILSCALE_V6


def lan_candidate_evidence(candidates: Iterable[Any] | None = None) -> list[dict[str, Any]]:
    """规范化网卡证据；缺失掩码保持 trusted=False，不推导 /24。"""
    if candidates is None:
        from local_webpage_access.lan_network import lan_candidates

        candidates = lan_candidates() or ()
    out: list[dict[str, Any]] = []
    for item in candidates:
        if hasattr(item, "evidence"):
            out.append(item.evidence())
        elif isinstance(item, dict):
            out.append(dict(item))
        else:
            out.append(
                {
                    "interface": getattr(item, "interface", ""),
                    "address": getattr(item, "address", ""),
                    "medium": getattr(item, "medium", ""),
                    "prefixlen": getattr(item, "prefixlen", None),
                    "network": getattr(item, "network", None),
                    "source": getattr(item, "source", "unknown"),
                    "trusted": bool(getattr(item, "trusted", False)),
                    "unavailableReason": getattr(item, "unavailable_reason", "缺少前缀证据"),
                }
            )
    return out


def candidate_network(candidate: Any) -> str | None:
    """只返回可信候选网络；缺少掩码时返回 None。"""
    evidence = candidate.evidence() if hasattr(candidate, "evidence") else dict(candidate)
    if not evidence.get("trusted"):
        return None
    network = evidence.get("network")
    if network:
        try:
            parsed = ipaddress.ip_network(str(network), strict=False)
        except ValueError:
            return None
        if isinstance(parsed, ipaddress.IPv4Network):
            return str(parsed)
    prefix = evidence.get("prefixlen")
    address = evidence.get("address")
    if isinstance(prefix, int) and isinstance(address, str):
        try:
            return str(ipaddress.IPv4Network(f"{address}/{prefix}", strict=False))
        except ValueError:
            return None
    return None


def source_interfaces_for_networks(
    networks: Iterable[str], candidates: Iterable[Any] | None = None
) -> dict[str, Any]:
    """把授权网段与本机接口证据对照；地址选择独立于许可判断。"""
    authorized = normalize_lan_networks(list(networks))
    evidence = lan_candidate_evidence(candidates)
    matches: list[dict[str, Any]] = []
    trusted_networks: list[str] = []
    for item in evidence:
        network = candidate_network(item)
        if network:
            trusted_networks.append(network)
            candidate_net = ipaddress.IPv4Network(network)
            # 接口匹配是“选择哪个本机接口承载入站流量”，与来源许可分离：
            # 授权客户端可能是单个 /32，而本机接口是同一 LAN 的 /24；
            # 只要两者网段重叠就说明该接口可承载授权来源，allowed_sources
            # 仍只保留策略显式授权的 CIDR（例如 /32），绝不放宽来源。
            if any(
                candidate_net.overlaps(ipaddress.IPv4Network(auth))
                for auth in authorized
            ):
                matches.append(item)
    return {
        "authorizedNetworks": authorized,
        "trustedInterfaces": trusted_networks,
        "matchingInterfaces": matches,
        "hasTrustedPath": bool(matches),
        "evidence": evidence,
        "unavailableReasons": [
            {
                "interface": item.get("interface"),
                "reason": item.get("unavailableReason") or "缺少可信前缀",
            }
            for item in evidence
            if not item.get("trusted")
        ],
    }


def lan_source_decision(
    networks: Iterable[str],
    client_ip: str,
    *,
    candidates: Iterable[Any] | None = None,
    require_interface_evidence: bool = False,
    require_ipv4_only: bool = True,
) -> SourceDecision:
    """校验 LAN 来源：仅显式授权 IPv4 私网 CIDR，可选要求在机接口证据。"""
    try:
        authorized = normalize_lan_networks(list(networks))
    except ValueError as exc:
        return SourceDecision(
            allowed=False,
            scope="lan",
            reason=f"LAN 网段配置非法：{exc}",
            code="lan_network_invalid",
            evidence_source="policy",
            invalid_reason=str(exc),
        )
    if not authorized:
        return SourceDecision(
            allowed=False,
            scope="lan",
            reason="未配置任何已授权 LAN 网段",
            code="lan_network_missing",
            evidence_source="policy",
        )
    raw = (client_ip or "").strip("[]")
    try:
        address = ipaddress.ip_address(raw)
    except ValueError:
        return SourceDecision(
            allowed=False,
            scope="lan",
            reason=f"客户端地址不可解析：{client_ip!r}",
            code="source_invalid",
            evidence_source="request",
        )
    if isinstance(address, ipaddress.IPv6Address):
        if require_ipv4_only:
            return SourceDecision(
                allowed=False,
                scope="lan",
                reason="LAN 入口仅支持 IPv4，拒绝 IPv6 来源（不自动开放双栈）",
                code="lan_ipv6_denied",
                evidence_source="request",
            )
        mapped = address.ipv4_mapped
        if mapped is None:
            return SourceDecision(
                allowed=False,
                scope="lan",
                reason="IPv6 LAN 不在支持范围",
                code="lan_ipv6_denied",
                evidence_source="request",
            )
        address = mapped
    matched = any(address in ipaddress.IPv4Network(net) for net in authorized)
    if not matched:
        return SourceDecision(
            allowed=False,
            scope="lan",
            reason=f"来源 {address} 不在已授权 LAN 网段内",
            code="source_denied",
            evidence_source="request",
            diagnostics={"authorizedNetworks": authorized},
        )
    if require_interface_evidence:
        info = source_interfaces_for_networks(authorized, candidates)
        if not info["hasTrustedPath"]:
            return SourceDecision(
                allowed=False,
                scope="lan",
                reason="本机接口证据不足以确认授权网段路由（缺少掩码或接口不匹配）",
                code="lan_interface_unverified",
                evidence_source="interface",
                invalid_reason="no_trusted_interface_in_authorized_network",
                diagnostics=info,
            )
        return SourceDecision(
            allowed=True,
            scope="lan",
            reason="来源位于已授权 LAN 网段且本机接口证据匹配",
            code="ok",
            evidence_source="interface+request",
            conditions=tuple(authorized),
            diagnostics=info,
        )
    return SourceDecision(
        allowed=True,
        scope="lan",
        reason="来源位于已授权 LAN 网段",
        code="ok",
        evidence_source="request",
        conditions=tuple(authorized),
    )


def tailscale_path_evidence(
    snapshot: dict[str, Any] | None = None,
    *,
    platform: str | None = None,
    runtime_path: str | None = None,
    wsl: bool = False,
    user_space: bool = False,
) -> SourceDecision:
    """返回 Tailscale 路径判定、证据来源、适用条件与失效原因（fail-closed）。"""
    if platform is not None:
        plat = str(platform).lower()
    else:
        # 不能直接用 sys.platform：真实 WSL2 上它是 "linux"，必须经统一平台探测
        # 才能识别为 wsl 并 fail-closed；探测异常同样按未验证平台处理。
        try:
            from local_webpage_access.platform_detect import detect_platform

            plat = str(detect_platform()).lower()
        except Exception:  # noqa: BLE001
            plat = "unknown"
    conditions = (
        "Tailscale 本机状态 Running 且 Online=true",
        "本机 Tailscale 地址存在且未处于控制面离线/超时未知状态",
        f"运行平台在已验证集合内：{', '.join(sorted(SUPPORTED_TAILSCALE_PLATFORMS))}",
        "非 WSL/user-space/容器等未验证路径",
    )
    if wsl or plat == "wsl" or runtime_path == "wsl":
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="WSL2 NAT/mirrored 的 Tailscale 入站路径尚未验证，拒绝对应入口",
            code="tailscale_path_unverified",
            evidence_source="platform",
            conditions=conditions,
            invalid_reason="wsl_unverified",
        )
    if user_space or runtime_path == "user_space":
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="Tailscale user-space 模式入站路径尚未验证，拒绝对应入口",
            code="tailscale_path_unverified",
            evidence_source="runtime",
            conditions=conditions,
            invalid_reason="user_space_unverified",
        )
    if runtime_path in UNSUPPORTED_TAILSCALE_PATH_KINDS:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"Tailscale 运行路径 {runtime_path!r} 未验证，拒绝对应入口",
            code="tailscale_path_unverified",
            evidence_source="runtime",
            conditions=conditions,
            invalid_reason=f"path_{runtime_path}",
        )
    if plat not in SUPPORTED_TAILSCALE_PLATFORMS:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"当前平台 {plat!r} 的 Tailscale 入站路径未验证",
            code="tailscale_path_unverified",
            evidence_source="platform",
            conditions=conditions,
            invalid_reason="platform_unverified",
        )
    if snapshot is None:
        from local_webpage_access.tailscale_network import cached_tls_snapshot

        snapshot = cached_tls_snapshot()
    from local_webpage_access.tailscale_network import UNCERTAIN_PROBE_REASONS

    if not isinstance(snapshot, dict):
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="缺少 Tailscale 状态证据",
            code="tailscale_evidence_missing",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason="missing_snapshot",
        )
    if snapshot.get("reason") in UNCERTAIN_PROBE_REASONS or snapshot.get("state") == "stale":
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"Tailscale 路径证据失效/未知：{snapshot.get('reason') or snapshot.get('state')}",
            code="tailscale_evidence_invalid",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason=str(snapshot.get("reason") or snapshot.get("state")),
        )
    if not snapshot.get("available"):
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"Tailscale 不可用或离线：{snapshot.get('reason') or snapshot.get('state')}",
            code="tailscale_offline",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason=str(snapshot.get("reason") or snapshot.get("state") or "unavailable"),
            diagnostics={"snapshot": snapshot},
        )
    if not (snapshot.get("ipv4") or snapshot.get("ipv6") or snapshot.get("selectedIp")):
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="Tailscale 未提供可用本机地址",
            code="tailscale_evidence_invalid",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason="no_address",
        )
    return SourceDecision(
        allowed=True,
        scope="tailscale",
        reason="Tailscale 路径证据已核实",
        code="ok",
        evidence_source=f"tailscale.status+{plat}",
        conditions=conditions,
        diagnostics={
            "ipv4": snapshot.get("ipv4"),
            "ipv6": snapshot.get("ipv6"),
            "selectedIp": snapshot.get("selectedIp"),
        },
    )


def tailscale_source_decision(
    client_ip: str,
    *,
    snapshot: dict[str, Any] | None = None,
    platform: str | None = None,
    runtime_path: str | None = None,
    wsl: bool = False,
    user_space: bool = False,
) -> SourceDecision:
    ev = tailscale_path_evidence(
        snapshot,
        platform=platform,
        runtime_path=runtime_path,
        wsl=wsl,
        user_space=user_space,
    )
    if not ev.allowed:
        return ev
    if not is_tailscale_ip(client_ip):
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"来源 {client_ip!r} 不属于 Tailscale 地址段",
            code="source_denied",
            evidence_source=ev.evidence_source,
            conditions=ev.conditions,
            diagnostics=ev.diagnostics,
        )
    return SourceDecision(
        allowed=True,
        scope="tailscale",
        reason="来源位于 Tailscale 网段且路径证据已核实",
        code="ok",
        evidence_source=ev.evidence_source,
        conditions=ev.conditions,
        diagnostics={**ev.diagnostics, "clientIp": client_ip},
    )


def evaluate_private_source(
    scope: str,
    *,
    client_ip: str,
    networks: Iterable[str] = (),
    candidates: Iterable[Any] | None = None,
    require_interface_evidence: bool = False,
    tailscale_snapshot: dict[str, Any] | None = None,
    platform: str | None = None,
    runtime_path: str | None = None,
    wsl: bool = False,
    user_space: bool = False,
) -> SourceDecision:
    if scope == "lan":
        return lan_source_decision(
            networks,
            client_ip,
            candidates=candidates,
            require_interface_evidence=require_interface_evidence,
        )
    if scope == "tailscale":
        return tailscale_source_decision(
            client_ip,
            snapshot=tailscale_snapshot,
            platform=platform,
            runtime_path=runtime_path,
            wsl=wsl,
            user_space=user_space,
        )
    return SourceDecision(
        allowed=False,
        scope=str(scope),
        reason="私网来源只允许 lan / tailscale",
        code="scope_denied",
        evidence_source="policy",
    )


# ---- 漂移与独立撤销 ---------------------------------------------------------


def evidence_fingerprint(
    *,
    lan_candidates: Iterable[Any] | None = None,
    tailscale_snapshot: dict[str, Any] | None = None,
    platform: str | None = None,
    runtime_path: str | None = None,
) -> str:
    lan = sorted(
        (
            item.get("interface"),
            item.get("address"),
            item.get("network"),
            1 if item.get("trusted") else 0,
        )
        for item in lan_candidate_evidence(lan_candidates)
    )
    ts = tailscale_snapshot or {}
    payload = {
        "lan": lan,
        "tailscale": {
            "available": bool(ts.get("available")),
            "ipv4": ts.get("ipv4"),
            "ipv6": ts.get("ipv6"),
            "reason": ts.get("reason"),
            "state": ts.get("state"),
        },
        "platform": platform,
        "runtimePath": runtime_path,
    }
    return digest_payload(payload)


def reconcile_private_routes(
    authorized_scopes: Iterable[str],
    *,
    networks: Iterable[str] = (),
    previous_fingerprint: str | None = None,
    current_fingerprint: str | None = None,
    lan_candidates: Iterable[Any] | None = None,
    tailscale_snapshot: dict[str, Any] | None = None,
    platform: str | None = None,
    runtime_path: str | None = None,
    wsl: bool = False,
    user_space: bool = False,
) -> dict[str, Any]:
    """按当前证据重算受影响入口；一条路径失效不撤销另一条已核实路径。"""
    scopes = list(dict.fromkeys(authorized_scopes))
    active: list[str] = []
    revoked: list[str] = []
    reasons: dict[str, str] = {}
    fp = current_fingerprint or evidence_fingerprint(
        lan_candidates=lan_candidates,
        tailscale_snapshot=tailscale_snapshot,
        platform=platform,
        runtime_path=runtime_path,
    )
    changed = previous_fingerprint is not None and fp != previous_fingerprint
    for scope in scopes:
        if scope == "lan":
            info = source_interfaces_for_networks(networks, lan_candidates)
            if info["hasTrustedPath"]:
                active.append("lan")
            else:
                revoked.append("lan")
                reasons["lan"] = "lan_interface_unverified"
        elif scope == "tailscale":
            ev = tailscale_path_evidence(
                tailscale_snapshot,
                platform=platform,
                runtime_path=runtime_path,
                wsl=wsl,
                user_space=user_space,
            )
            if ev.allowed:
                active.append("tailscale")
            else:
                revoked.append("tailscale")
                reasons["tailscale"] = ev.code
        else:
            revoked.append(scope)
            reasons[scope] = "scope_denied"
    return {
        "fingerprint": fp,
        "changed": bool(changed),
        "activeScopes": sorted(active),
        "revokedScopes": sorted(revoked),
        "invalidReasons": reasons,
        "requiresReapply": bool(changed or revoked),
        "localRecoveryRetained": True,
    }


def root_path_restricted_port(
    allocator: Any,
    instance_id: str,
    *,
    forbidden_ports: Iterable[int] = (),
) -> int:
    """为纯 IP 根路径应用分配独立受限网关端口；无全局资源回退。"""
    forbidden = {int(port) for port in forbidden_ports}
    port = allocator.allocate(instance_id, exclude=forbidden)
    if port in forbidden:
        raise VisibilityPolicyError(f"根路径受限端口 {port} 与禁止用途端口冲突")
    return int(port)


__all__ = [
    "SUPPORTED_TAILSCALE_PLATFORMS",
    "SourceDecision",
    "SourceDenied",
    "candidate_network",
    "evaluate_private_source",
    "evidence_fingerprint",
    "is_tailscale_ip",
    "lan_candidate_evidence",
    "lan_source_decision",
    "reconcile_private_routes",
    "root_path_restricted_port",
    "source_interfaces_for_networks",
    "tailscale_path_evidence",
    "tailscale_source_decision",
]