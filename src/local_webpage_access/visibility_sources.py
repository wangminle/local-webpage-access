"""W06：LAN / Tailscale 来源许可、路径证据与漂移处理。

地址选择与来源许可分离：网卡/地址枚举只提供前缀证据，授权只认策略中显式允许
的网段与已核实的私网路径。证据缺失、未验平台或路径不明时拒绝对应入口，保留
本机回环；绝不把全网卡或 IPv6 作为兜底。
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any, Iterable

from local_webpage_access.lan_network import is_virtual_interface
from local_webpage_access.platform_detect import PLATFORM_LINUX, PLATFORM_MACOS
from local_webpage_access.visibility_policy import (
    VisibilityBlockedError,
    VisibilityPolicyError,
    digest_payload,
    normalize_lan_networks,
    validate_lan_cidr,
)

TAILSCALE_V4 = ipaddress.IPv4Network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
# platform_detect 统一返回 "macos"；保留 "darwin" 兼容旧调用/测试数据。
# WSL 必须是单独平台值（"wsl"），不能被误放行。
# Linux 不能整族放行：仅 W00.06 已实测的发行版+版本进入开放集合，其它发行版
# 或缺少发行版证据时一律 fail-closed（单一 Ubuntu 24.04 不能代签 Debian/Fedora 等）。
SUPPORTED_TAILSCALE_PLATFORMS = frozenset({"darwin", PLATFORM_MACOS})
VERIFIED_TAILSCALE_LINUX_TARGETS: dict[str, tuple[str, ...]] = {"ubuntu": ("24.04",)}
SUPPORTED_TAILSCALE_LINUX_PLATFORMS = frozenset({PLATFORM_LINUX})
UNSUPPORTED_TAILSCALE_PATH_KINDS = frozenset({"wsl", "user_space", "container", "unknown"})
# M14：本机接口候选不得覆盖整个 RFC1918 私有段（如 10.0.0.0/8、172.16.0.0/12），
# 避免过宽网段通过 overlaps() 误选中窄授权网段；/16 及以上仍可作为合法接口。
MIN_TRUSTED_LAN_CANDIDATE_PREFIX = 16


def _read_os_release() -> dict[str, str]:
    """只读解析 /etc/os-release；缺失/不可读返回空映射（随后按未验拒绝）。"""
    data: dict[str, str] = {}
    try:
        with open("/etc/os-release", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                text = line.strip()
                if not text or text.startswith("#") or "=" not in text:
                    continue
                key, value = text.split("=", 1)
                data[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return {}
    return data


def _verified_linux_target(
    distro_id: str | None = None,
    distro_version: str | None = None,
) -> tuple[bool, str]:
    """判断 Linux 发行版是否落在 W00.06 已实测集合内；无证据时拒绝。"""
    if distro_id is None or distro_version is None:
        info = _read_os_release()
        if distro_id is None:
            raw_id = info.get("ID")
            # 不采信 ID_LIKE：衍生发行版不能继承 Ubuntu 等已验目标的入站路径资格。
            distro_id = raw_id if raw_id else None
        if distro_version is None:
            distro_version = info.get("VERSION_ID")
    ident = str(distro_id or "").strip().lower()
    version = str(distro_version or "").strip()
    if not ident or not version:
        return False, "缺少可核实的 Linux 发行版/版本证据"
    for allowed_version in VERIFIED_TAILSCALE_LINUX_TARGETS.get(ident, ()):
        if version == allowed_version or version.startswith(allowed_version + "."):
            return True, f"{ident} {version}"
    return False, f"Linux 发行版 {ident} {version} 未取得 Tailscale 入站路径实测"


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
                    "kind": getattr(item, "kind", ""),
                    "virtual": bool(getattr(item, "virtual", False)),
                }
            )
    return out


def candidate_network(candidate: Any) -> str | None:
    """只返回可信候选网络；缺少掩码/掩码非法/网段越界时返回 None。

    M14：候选证据与策略授权分别走同一私有 LAN CIDR 校验，拒绝全网/公网
    等过宽候选；同时校验候选 ``network`` 与 ``address``/``prefixlen`` 的
    自洽性，防止伪造网段把授权来源选中到不一致的接口。
    """
    evidence = candidate.evidence() if hasattr(candidate, "evidence") else dict(candidate)
    if not evidence.get("trusted"):
        return None
    # 即使旧证据/外部调用伪造 trusted=True，虚拟接口也不得成为可信 LAN 路径。
    if evidence.get("virtual") is True or is_virtual_interface(
        evidence.get("interface"), evidence.get("kind")
    ):
        return None
    prefix = evidence.get("prefixlen")
    if prefix is not None and (
        isinstance(prefix, bool)
        or not isinstance(prefix, int)
        or not MIN_TRUSTED_LAN_CANDIDATE_PREFIX <= prefix <= 32
    ):
        return None
    raw_address = evidence.get("address")
    address: ipaddress.IPv4Address | None = None
    if raw_address not in (None, ""):
        try:
            parsed_address = ipaddress.ip_address(str(raw_address).strip().strip("[]"))
        except ValueError:
            return None
        if not isinstance(parsed_address, ipaddress.IPv4Address):
            return None
        address = parsed_address
    computed: ipaddress.IPv4Network | None = None
    if address is not None and prefix is not None:
        computed = ipaddress.IPv4Network(f"{address}/{prefix}", strict=False)
    network = evidence.get("network")
    chosen: ipaddress.IPv4Network | None = None
    if network:
        try:
            parsed = ipaddress.ip_network(str(network), strict=False)
        except ValueError:
            return None
        if not isinstance(parsed, ipaddress.IPv4Network):
            return None
        if computed is not None and parsed != computed:
            return None
        if address is not None and address not in parsed:
            return None
        chosen = parsed
    elif computed is not None:
        chosen = computed
    if chosen is None:
        return None
    try:
        validated = validate_lan_cidr(str(chosen))
    except ValueError:
        return None
    if ipaddress.IPv4Network(validated).prefixlen < MIN_TRUSTED_LAN_CANDIDATE_PREFIX:
        return None
    return validated


def source_interfaces_for_networks(
    networks: Iterable[str], candidates: Iterable[Any] | None = None
) -> dict[str, Any]:
    """把授权网段与本机接口证据对照；地址选择独立于许可判断。"""
    authorized = normalize_lan_networks(list(networks))
    evidence = lan_candidate_evidence(candidates)
    matches: list[dict[str, Any]] = []
    trusted_networks: list[str] = []
    covered_authorized: list[str] = []
    authorized_interfaces: dict[str, list[str]] = {auth: [] for auth in authorized}
    address_checks: list[dict[str, Any]] = []
    for item in evidence:
        network = candidate_network(item)
        matched_authorized: list[str] = []
        if network:
            trusted_networks.append(network)
            candidate_net = ipaddress.IPv4Network(network)
            # 接口匹配是“选择哪个本机接口承载入站流量”，与来源许可分离：
            # 授权客户端可能是单个 /32，而本机接口是同一 LAN 的 /24；
            # 只要两者网段重叠就说明该接口可承载授权来源，allowed_sources
            # 仍只保留策略显式授权的 CIDR（例如 /32），绝不放宽来源。
            matched_authorized = [
                auth
                for auth in authorized
                if candidate_net.overlaps(ipaddress.IPv4Network(auth))
            ]
            if matched_authorized:
                matches.append(item)
                for auth in matched_authorized:
                    if auth not in covered_authorized:
                        covered_authorized.append(auth)
                    iface = str(item.get("interface") or "")
                    if iface and iface not in authorized_interfaces.setdefault(auth, []):
                        authorized_interfaces[auth].append(iface)
        address_checks.append(
            {
                "interface": item.get("interface"),
                "address": item.get("address"),
                "network": network,
                "verified": bool(network),
                "matchedAuthorizedNetworks": matched_authorized,
                "reason": (
                    ""
                    if matched_authorized
                    else (
                        "candidate_network_invalid"
                        if not network
                        else "authorized_network_no_overlap"
                    )
                ),
            }
        )
    uncovered = [auth for auth in authorized if auth not in covered_authorized]
    availability = (
        "available"
        if matches and not uncovered
        else ("partial" if matches else "unavailable")
    )
    network_checks = [
        {
            "network": auth,
            "availability": "available" if auth in covered_authorized else "uncovered",
            "available": auth in covered_authorized,
            "interfaces": sorted(authorized_interfaces.get(auth) or []),
            "reason": (
                ""
                if auth in covered_authorized
                else "authorized_network_no_trusted_interface_match"
            ),
        }
        for auth in authorized
    ]
    return {
        "authorizedNetworks": authorized,
        "coveredAuthorizedNetworks": covered_authorized,
        "uncoveredAuthorizedNetworks": uncovered,
        "networkChecks": network_checks,
        "availability": availability,
        "partiallyAvailable": availability == "partial",
        "allAuthorizedNetworksMatched": bool(matches) and not uncovered,
        "trustedNetworks": sorted(set(trusted_networks)),
        "trustedInterfaces": trusted_networks,
        "matchingInterfaces": matches,
        "addressChecks": address_checks,
        # B07：只有全部授权网段均有可信接口证据时才视为可用；partial 由下游
        # 明确按未覆盖网段阻断，不得借 hasTrustedPath=True 放行。
        "hasTrustedPath": availability == "available",
        "evidence": evidence,
        "unavailableReasons": [
            {
                "interface": item.get("interface"),
                "reason": item.get("unavailableReason") or "缺少可信前缀",
            }
            for item in evidence
            if not item.get("trusted") or candidate_network(item) is None
        ],
    }


def trusted_lan_networks(candidates: Iterable[Any] | None = None) -> list[str]:
    """返回本机物理接口上可信的 IPv4 私有网段（供应用 LAN 授权独立于管理面）。

    结果按字典序稳定排序，不推导缺失掩码，不包含虚拟接口或非 RFC1918 网段。
    """
    out: set[str] = set()
    for item in lan_candidate_evidence(candidates):
        network = candidate_network(item)
        if not network:
            continue
        try:
            out.add(validate_lan_cidr(network))
        except ValueError:
            continue
    return sorted(out)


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
        client_networks = [
            net for net in authorized if address in ipaddress.IPv4Network(net)
        ]
        covered = set(info.get("coveredAuthorizedNetworks") or [])
        availability = str(info.get("availability") or "unavailable")
        uncovered = list(info.get("uncoveredAuthorizedNetworks") or [])
        if (
            availability != "available"
            or info.get("hasTrustedPath") is not True
            or not any(net in covered for net in client_networks)
        ):
            if availability == "partial":
                reason_text = (
                    "本机接口仅部分覆盖授权 LAN 网段，未覆盖："
                    + ", ".join(uncovered)
                )
                invalid_reason = "authorized_network_partially_uncovered"
                code = "lan_interface_partial"
            else:
                reason_text = "本机接口证据不足以确认授权网段路由（缺少掩码或接口不匹配）"
                invalid_reason = "no_trusted_interface_in_authorized_network"
                code = "lan_interface_unverified"
            return SourceDecision(
                allowed=False,
                scope="lan",
                reason=reason_text,
                code=code,
                evidence_source="interface",
                invalid_reason=invalid_reason,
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
    distro_id: str | None = None,
    distro_version: str | None = None,
    os_version: str | None = None,
) -> SourceDecision:
    """返回 Tailscale 路径判定、证据来源、适用条件与失效原因（fail-closed）。

    快照自身采集到的用户态/容器标记（``userSpace``/``container``/``runtimePath``）
    与显式参数共同生效；任一未验证路径一律拒绝，不因调用方遗漏参数而放行。
    """
    if snapshot is None:
        from local_webpage_access.tailscale_network import cached_tls_snapshot

        snapshot = cached_tls_snapshot()
    if isinstance(snapshot, dict):
        if snapshot.get("userSpace") is True:
            user_space = True
        if snapshot.get("container") is True:
            runtime_path = runtime_path or "container"
        elif runtime_path is None and snapshot.get("runtimePath"):
            runtime_path = str(snapshot.get("runtimePath"))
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
        "运行平台在已验证集合内：macOS；Linux 仅 Ubuntu 24.04.x（其它发行版未验）",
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
    if plat in SUPPORTED_TAILSCALE_LINUX_PLATFORMS:
        verified, target_detail = _verified_linux_target(distro_id, distro_version)
        if not verified:
            return SourceDecision(
                allowed=False,
                scope="tailscale",
                reason=f"当前 {target_detail}，Tailscale 入站路径未验证，拒绝对应入口",
                code="tailscale_path_unverified",
                evidence_source="platform",
                conditions=conditions,
                invalid_reason="platform_unverified",
                diagnostics={"distro": target_detail},
            )
    elif plat in SUPPORTED_TAILSCALE_PLATFORMS:
        if plat in {"darwin", PLATFORM_MACOS} and os_version:
            try:
                major = int(str(os_version).split(".")[0])
            except ValueError:
                major = 0
            if major and major < 14:
                return SourceDecision(
                    allowed=False,
                    scope="tailscale",
                    reason=f"macOS {os_version} 低于支持范围（macOS 14+），Tailscale 入站路径未验证",
                    code="tailscale_path_unverified",
                    evidence_source="platform",
                    conditions=conditions,
                    invalid_reason="platform_unverified",
                    diagnostics={"osVersion": str(os_version)},
                )
    else:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=f"当前平台 {plat!r} 的 Tailscale 入站路径未验证",
            code="tailscale_path_unverified",
            evidence_source="platform",
            conditions=conditions,
            invalid_reason="platform_unverified",
        )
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
    addresses = []
    invalid_address = False
    for key in ("ipv4", "ipv6", "selectedIp"):
        raw = snapshot.get(key)
        if raw is None:
            continue
        try:
            parsed = ipaddress.ip_address(str(raw).strip().strip("[]"))
        except ValueError:
            continue
        if isinstance(parsed, ipaddress.IPv4Address):
            in_tailnet = parsed in ipaddress.IPv4Network("100.64.0.0/10")
        else:
            in_tailnet = parsed in ipaddress.IPv6Network("fd7a:115c:a1e0::/48")
        if not in_tailnet:
            invalid_address = True
            continue
        if str(parsed) not in addresses:
            addresses.append(str(parsed))
    if invalid_address:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="Tailscale 快照包含非 Tailscale 网段地址，拒绝作为本机入口",
            code="tailscale_evidence_invalid",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason="tailscale_address_invalid",
        )
    if not addresses:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="Tailscale 未提供可用本机地址",
            code="tailscale_evidence_invalid",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason="no_address",
        )
    if any(not is_tailscale_ip(address) for address in addresses):
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason="快照包含不属于 Tailscale 网段的本机地址，拒绝作为入口证据",
            code="tailscale_evidence_invalid",
            evidence_source="probe",
            conditions=conditions,
            invalid_reason="tailscale_address_invalid",
        )
    # W06-B03：必须核实地址确实归属本机 Tailscale 接口（Linux tailscale0 / macOS utun*），
    # 而不是只信任 tailscale status 输出的自报地址；probe 快照携带内核接口证据。
    ownership = _tailscale_interface_ownership(snapshot, addresses, plat)
    if not ownership["owned"]:
        return SourceDecision(
            allowed=False,
            scope="tailscale",
            reason=(
                "无法核实 Tailscale 地址归属本机 Tailscale 接口（"
                + (ownership.get("reason") or "interface_unverified")
                + "），拒绝对应入口"
            ),
            code="tailscale_path_unverified",
            evidence_source="interface",
            conditions=conditions,
            invalid_reason=ownership.get("reason") or "interface_unverified",
            diagnostics={
                "ipv4": snapshot.get("ipv4"),
                "ipv6": snapshot.get("ipv6"),
                "selectedIp": snapshot.get("selectedIp"),
                "verifiedAddresses": ownership["owned"],
                "interfaceChecks": ownership.get("checks") or {},
                "interfaceName": ownership.get("interfaceName"),
            },
        )
    conditions = (*conditions, "Tailscale 地址实际归属本机 Tailscale 网络接口")
    return SourceDecision(
        allowed=True,
        scope="tailscale",
        reason="Tailscale 路径与接口证据已核实",
        code="ok",
        evidence_source=f"tailscale.status+{plat}+interface",
        conditions=conditions,
        diagnostics={
            "ipv4": snapshot.get("ipv4"),
            "ipv6": snapshot.get("ipv6"),
            "selectedIp": snapshot.get("selectedIp"),
            "verifiedAddresses": ownership["owned"],
            "interfaceChecks": ownership.get("checks") or {},
            "interfaceName": ownership.get("interfaceName"),
            "interfaceNames": ownership.get("interfaceNames") or [],
        },
    )


def _tailscale_interface_ownership(
    snapshot: dict[str, Any], addresses: list[str], platform: str
) -> dict[str, Any]:
    """从快照的接口核实字段计算每个地址是否确属本机 Tailscale 接口。

    支持 probe 生成的结构化字段（interfaceVerified/allAddressesOwned/
    verifiedAddresses/interfaceChecks/interfaceAddresses），也接受测试中
    显式给出的 interfaceVerified=False 以 fail-closed。

    M14：所有分支统一输出同一结构，并保留逐地址核实结果；汇总字段为否时
    顶层 owned 为空（fail-closed），但 addressChecks/verifiedAddresses 仍保留
    逐地址诊断，不再因早退丢失。
    """
    checks: dict[str, Any] = {}
    raw_checks = snapshot.get("interfaceChecks")
    if isinstance(raw_checks, dict):
        for family in ("ipv4", "ipv6"):
            item = raw_checks.get(family)
            if isinstance(item, dict):
                checks[family] = dict(item)

    def _addresses_from_checks() -> tuple[list[str], list[str]]:
        owned: list[str] = []
        names: list[str] = []
        for addr in addresses:
            for family in ("ipv4", "ipv6"):
                item = checks.get(family)
                if not isinstance(item, dict):
                    continue
                if (
                    str(item.get("address") or "").strip("[]") == addr
                    and item.get("owned") is True
                ):
                    if addr not in owned:
                        owned.append(addr)
                    name = str(item.get("interface") or snapshot.get("interfaceName") or "")
                    if name and name not in names:
                        names.append(name)
        return owned, names

    def _addresses_from_verified_list() -> tuple[list[str], list[str]]:
        verified = snapshot.get("verifiedAddresses")
        if not isinstance(verified, list):
            return [], []
        verified_set = {str(item).strip("[]") for item in verified if str(item).strip()}
        owned = [addr for addr in addresses if addr in verified_set]
        name = snapshot.get("interfaceName")
        names = [str(name)] if name else []
        return owned, names

    def _addresses_from_interface_addresses() -> tuple[list[str], list[str]]:
        owned: list[str] = []
        names: list[str] = []
        mapping = snapshot.get("interfaceAddresses")
        if not isinstance(mapping, dict) or not mapping:
            return [], []
        for iface, values in mapping.items():
            if not isinstance(values, list):
                continue
            if not _tailscale_interface_name(str(iface), platform):
                continue
            for value in values:
                raw = str(value).strip().strip("[]")
                if raw in addresses and raw not in owned:
                    owned.append(raw)
                    if str(iface) not in names:
                        names.append(str(iface))
        return owned, names

    def _payload(
        *,
        owned: list[str],
        verified: list[str],
        names: list[str],
        reason: str,
        accepted: bool,
    ) -> dict[str, Any]:
        verified_unique = list(dict.fromkeys(verified))
        owned_unique = list(dict.fromkeys(owned)) if accepted else []
        interface_names = list(dict.fromkeys(names)) if (accepted or verified_unique) else []
        address_checks: dict[str, Any] = {}
        for addr in addresses:
            is_verified = addr in verified_unique
            address_checks[addr] = {
                "owned": is_verified,
                "accepted": bool(accepted and addr in owned_unique),
                "reason": "" if is_verified else (reason or "interface_address_not_owned"),
            }
        return {
            "owned": owned_unique,
            "verifiedAddresses": verified_unique,
            "unverifiedAddresses": [a for a in addresses if a not in verified_unique],
            "partialAvailable": bool(verified_unique) and len(verified_unique) < len(addresses),
            "addressChecks": address_checks,
            "checks": checks,
            "interfaceName": interface_names[0] if interface_names else None,
            "interfaceNames": interface_names,
            "reason": reason,
        }

    # 1) 先按逐地址证据算出候选归属，供汇总否定时保留诊断。
    if checks:
        candidate_owned, candidate_names = _addresses_from_checks()
    else:
        candidate_owned, candidate_names = _addresses_from_verified_list()
        if not candidate_owned:
            candidate_owned, candidate_names = _addresses_from_interface_addresses()
        if not candidate_owned and snapshot.get("interfaceVerified") is True:
            candidate_owned = list(addresses)
            name = snapshot.get("interfaceName")
            candidate_names = [str(name)] if name else []

    # 2) 汇总字段显式为否时 fail-closed，但保留逐地址结果。
    if snapshot.get("interfaceVerified") is False:
        reason = str(snapshot.get("interfaceReason") or "interface_unverified")
        return _payload(
            owned=[],
            verified=candidate_owned,
            names=candidate_names,
            reason=reason,
            accepted=False,
        )
    if snapshot.get("allAddressesOwned") is False:
        reason = str(snapshot.get("interfaceReason") or "interface_address_not_owned")
        return _payload(
            owned=[],
            verified=candidate_owned,
            names=candidate_names,
            reason=reason,
            accepted=False,
        )
    if candidate_owned and len(candidate_owned) == len(addresses):
        return _payload(
            owned=candidate_owned,
            verified=candidate_owned,
            names=candidate_names,
            reason="",
            accepted=True,
        )
    if not candidate_owned:
        reason = str(snapshot.get("interfaceReason") or "interface_evidence_missing")
        if checks:
            reason = str(snapshot.get("interfaceReason") or "interface_address_not_owned")
        elif snapshot.get("verifiedAddresses") is not None or snapshot.get("interfaceAddresses"):
            reason = str(snapshot.get("interfaceReason") or "interface_address_not_owned")
        return _payload(
            owned=[],
            verified=[],
            names=[],
            reason=reason,
            accepted=False,
        )
    reason = str(snapshot.get("interfaceReason") or "interface_address_not_owned")
    return _payload(
        owned=[],
        verified=candidate_owned,
        names=candidate_names,
        reason=reason,
        accepted=False,
    )


def _tailscale_interface_name(name: str, platform: str) -> bool:
    value = name.strip()
    if not value:
        return False
    plat = str(platform).lower()
    if plat in {"linux", "wsl"}:
        return value == "tailscale0" or value.startswith("tailscale")
    if plat in {"darwin", "macos"}:
        return value.startswith("utun")
    return False


def tailscale_source_decision(
    client_ip: str,
    *,
    snapshot: dict[str, Any] | None = None,
    platform: str | None = None,
    runtime_path: str | None = None,
    wsl: bool = False,
    user_space: bool = False,
    distro_id: str | None = None,
    distro_version: str | None = None,
    os_version: str | None = None,
) -> SourceDecision:
    ev = tailscale_path_evidence(
        snapshot,
        platform=platform,
        runtime_path=runtime_path,
        wsl=wsl,
        user_space=user_space,
        distro_id=distro_id,
        distro_version=distro_version,
        os_version=os_version,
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
    distro_id: str | None = None,
    distro_version: str | None = None,
    os_version: str | None = None,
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
            distro_id=distro_id,
            distro_version=distro_version,
            os_version=os_version,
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
            item.get("kind") or "",
            1 if item.get("virtual") else 0,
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
    distro_id: str | None = None,
    distro_version: str | None = None,
    os_version: str | None = None,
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
            availability = str(info.get("availability") or "unavailable")
            if availability == "available" and info.get("hasTrustedPath") is True:
                active.append("lan")
            else:
                revoked.append("lan")
                reasons["lan"] = (
                    "lan_interface_partial"
                    if availability == "partial"
                    else "lan_interface_unverified"
                )
        elif scope == "tailscale":
            ev = tailscale_path_evidence(
                tailscale_snapshot,
                platform=platform,
                runtime_path=runtime_path,
                wsl=wsl,
                user_space=user_space,
                distro_id=distro_id,
                distro_version=distro_version,
                os_version=os_version,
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
    "SUPPORTED_TAILSCALE_LINUX_PLATFORMS",
    "VERIFIED_TAILSCALE_LINUX_TARGETS",
    "SourceDecision",
    "SourceDenied",
    "candidate_network",
    "evaluate_private_source",
    "evidence_fingerprint",
    "trusted_lan_networks",
    "is_tailscale_ip",
    "lan_candidate_evidence",
    "lan_source_decision",
    "reconcile_private_routes",
    "root_path_restricted_port",
    "source_interfaces_for_networks",
    "tailscale_path_evidence",
    "tailscale_source_decision",
]