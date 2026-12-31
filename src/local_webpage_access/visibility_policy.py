"""可见范围策略模型与端口用途校验（WBS W01）。

本模块只做纯数据校验，不读写文件或数据库。旧工作区缺少 ``visibility`` 配置段时
不启用新模型；任何非法/未知/旧字段均 fail-closed，绝不自动变成宽松策略。
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

VISIBILITY_VERSION = 1
PrivateNetwork = Literal["lan", "tailscale"]
ManagementScope = Literal["local", "lan", "tailscale"]
PublicMode = Literal["direct", "loopback"]
PUBLIC_MODES: tuple[str, ...] = ("direct", "loopback")
PRIVATE_NETWORKS: tuple[str, ...] = ("lan", "tailscale")
MANAGEMENT_SCOPES: tuple[str, ...] = ("local", "lan", "tailscale")

# `本子网` / 三个 RFC1918 私有段。只允许 IPv4；IPv6 / 公网 / 链路本地 / 回环一律拒绝。
LAN_PRIVATE_RANGES: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)

# 公网与私网专用入口都禁止使用 80/443。
ALWAYS_FORBIDDEN_PORTS: frozenset[int] = frozenset({80, 443})
ADMIN_DEFAULT_PORT = 2019
# 默认值（实际以传入 Config/注册表为准）。
DEFAULT_RESERVED_PORTS: dict[str, int] = {
    "manager": 17800,
    "manager_https": 9443,
    "static_gateway": 8080,
    "gateway_https": 8443,
}


class VisibilityPolicyError(ValueError):
    """可见范围策略校验/使用错误。"""


class VisibilityConflictError(VisibilityPolicyError):
    """修订号、操作 ID 或入口绑定冲突。"""


class VisibilityBlockedError(VisibilityPolicyError):
    """前置条件未满足，操作被拒绝。"""


class VisibilityNotFoundError(VisibilityBlockedError):
    """目标实例不存在；CLI、管理 API 与 Agent 共用 ``not_found`` 分类。"""

    code = "not_found"


def canonical_json(payload: Any) -> str:
    """确定性 JSON（供操作请求哈希/摘要使用）。"""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest_payload(payload: Any) -> str:
    return hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()


def visibility_authorization_snapshot(config: Any) -> dict[str, Any]:
    """返回影响路由授权的配置快照（用于预览摘要与锁内复核）。

    管理范围/网段、可见范围策略、网关 TLS/端口及 LAN 地址策略都会改变可发布
    路由；这些字段变化后旧预览必须失效并要求重新预览。
    """
    if config is None:
        return {}
    visibility = getattr(config, "visibility", None)
    if hasattr(visibility, "model_dump"):
        visibility_snapshot: Any = visibility.model_dump(mode="json")
    elif isinstance(visibility, dict):
        visibility_snapshot = visibility
    else:
        visibility_snapshot = None
    management = getattr(visibility, "management", None) if visibility is not None else None
    if hasattr(management, "model_dump"):
        management_snapshot: Any = management.model_dump(mode="json")
    elif isinstance(management, dict):
        management_snapshot = management
    else:
        management_snapshot = None
    return {
        "visibility": visibility_snapshot,
        "management": management_snapshot,
        "gatewayTls": getattr(config, "gatewayTls", None),
        "staticGateway": getattr(config, "staticGateway", None),
        "staticGatewayPort": getattr(config, "staticGatewayPort", None),
        "gatewayPlainPort": getattr(config, "gatewayPlainPort", None),
        "gatewayTlsPort": getattr(config, "gatewayTlsPort", None),
        "managerPort": getattr(config, "managerPort", None),
        "managerTlsPort": getattr(config, "managerTlsPort", None),
        "lanIpStrategy": getattr(config, "lanIpStrategy", None),
        "manualLanIp": getattr(config, "manualLanIp", None),
        "instanceBindHost": getattr(config, "instanceBindHost", None),
    }


def visibility_authorization_digest(config: Any) -> str:
    return digest_payload(visibility_authorization_snapshot(config))


def _validate_unique_list(values: list[str], *, field_name: str) -> list[str]:
    if not isinstance(values, list):
        raise ValueError(f"{field_name} 必须是列表")
    seen: set[str] = set()
    out: list[str] = []
    for item in values:
        if not isinstance(item, str):
            raise ValueError(f"{field_name} 元素必须是字符串")
        if item in seen:
            raise ValueError(f"{field_name} 存在重复项：{item!r}")
        seen.add(item)
        out.append(item)
    return out


def validate_lan_cidr(value: str) -> str:
    """校验单个 LAN CIDR：仅 IPv4、位于 RFC1918 私有段内，返回规范网络字符串。"""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("LAN 网段必须是非空 IPv4 CIDR")
    raw = value.strip()
    if "/" not in raw:
        raise ValueError(f"LAN 网段必须带掩码：{value!r}")
    try:
        relaxed = ipaddress.ip_network(raw, strict=False)
    except ValueError as exc:
        raise ValueError(f"非法 LAN 网段：{value!r}") from exc
    if isinstance(relaxed, ipaddress.IPv6Network):
        raise ValueError(f"LAN 入口仅支持 IPv4 网段，拒绝 IPv6：{value!r}")
    try:
        network = ipaddress.ip_network(raw, strict=True)
    except ValueError as exc:
        raise ValueError(
            f"LAN 网段主机位越界：{value!r}，请使用规范化网段 {relaxed}"
        ) from exc
    assert isinstance(network, ipaddress.IPv4Network)
    if network.prefixlen == 0:
        raise ValueError("LAN 网段不得为全网 0.0.0.0/0")
    if not any(network.subnet_of(allowed) for allowed in LAN_PRIVATE_RANGES):
        raise ValueError(f"LAN 网段须位于 IPv4 私有段（10/8、172.16/12、192.168/16）：{value!r}")
    return str(network)


def normalize_lan_networks(values: list[str]) -> list[str]:
    """校验并返回规范化 LAN 网段列表（拒绝重复，保证顺序确定）。"""
    raw = _validate_unique_list(list(values), field_name="management.networks")
    normalized: list[str] = []
    for item in raw:
        cidr = validate_lan_cidr(item)
        if cidr in normalized:
            raise ValueError(f"LAN 网段规范化后重复：{item!r} -> {cidr}")
        normalized.append(cidr)
    return normalized


def validate_public_mode(value: Any) -> str:
    if value is None or value == "":
        raise ValueError("公网接入必须显式选择 direct 或 loopback，不能省略")
    if value not in PUBLIC_MODES:
        raise ValueError(f"未知公网接入方式：{value!r}（仅支持 direct / loopback）")
    return value


def validate_private_set(values: list[str]) -> list[str]:
    raw = _validate_unique_list(list(values), field_name="private")
    out: list[str] = []
    for item in raw:
        if item == "local":
            raise ValueError("local 不能与远程范围并列；本机回环始终保留，空集合即 local")
        if item == "public":
            raise ValueError("private 不得包含 public；公网须单独显式授权")
        if item not in PRIVATE_NETWORKS:
            raise ValueError(f"未知私网范围：{item!r}（仅支持 lan / tailscale）")
        out.append(item)
    return [name for name in PRIVATE_NETWORKS if name in out]


def resolve_http_share_scopes(
    private_scopes: list[str] | tuple[str, ...],
    *,
    current: list[str] | tuple[str, ...] = (),
    requested: Any = None,
    requested_provided: bool = False,
) -> list[str]:
    """合并请求中的私网 HTTP 分享集合（P04 唯一写入契约）。

    * 省略：原分享集合与变更后私网授权的交集；
    * 显式空数组：关闭全部私网 HTTP；
    * 显式非空数组：完整替换，仅允许已授权私网范围；
    * null / 非列表 / 重复项 / 未知值 / 越权范围：拒绝。
    """
    target_private = validate_private_set(list(private_scopes))
    if not requested_provided:
        raw_current: list[str] = []
        if isinstance(current, (list, tuple)):
            raw_current = [str(item) for item in current if isinstance(item, str)]
        return [
            scope
            for scope in PRIVATE_NETWORKS
            if scope in raw_current and scope in target_private
        ]
    if requested is None:
        raise ValueError("httpShareScopes 不能为 null；关闭全部 HTTP 分享请使用空数组 []")
    if not isinstance(requested, list):
        raise ValueError("httpShareScopes 必须是列表")
    resolved = validate_private_set(list(requested))
    unknown = [scope for scope in resolved if scope not in target_private]
    if unknown:
        raise ValueError(
            "httpShareScopes 只能包含已授权私网范围；未授权："
            + ", ".join(unknown)
        )
    return resolved


def _canonical_host(value: str) -> str:
    text = value.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    return text


def validate_listen_target(
    mode: str,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
) -> tuple[str, str, int]:
    """校验 direct/loopback 监听元组；返回 ``(address_family, host, port)``。"""
    validate_public_mode(mode)
    if not isinstance(listen_port, int) or isinstance(listen_port, bool):
        raise ValueError("专用监听端口必须是整数")
    if not 1 <= listen_port <= 65535:
        raise ValueError(f"专用监听端口越界：{listen_port}")
    host = _canonical_host(str(listen_host))
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(f"专用监听地址不是合法 IP：{listen_host!r}") from exc
    if address.is_unspecified or address.is_multicast or address.is_link_local:
        raise ValueError(f"专用监听地址不得为通配/组播/链路本地：{listen_host!r}")
    if mode == "loopback":
        if not address.is_loopback:
            raise ValueError(f"loopback 模式只允许回环地址，得到 {host!r}")
    else:
        if address.is_loopback:
            raise ValueError("direct 模式必须指定非回环单播地址，不能使用回环地址")
    derived = "ipv4" if isinstance(address, ipaddress.IPv4Address) else "ipv6"
    if address_family is not None and address_family != derived:
        raise ValueError(f"地址族 {address_family!r} 与监听地址 {host!r}（{derived}）不匹配")
    return derived, str(address), listen_port


class PublicGrant(BaseModel):
    """单个实例的公网授权（同一实例一次仅一种方式）。"""

    model_config = ConfigDict(extra="forbid")

    mode: PublicMode
    protocol: Literal["http"] = "http"
    addressFamily: Literal["ipv4", "ipv6"] | None = None
    listenHost: str | None = None
    listenPort: int | None = Field(default=None, strict=True)

    @field_validator("mode", mode="before")
    @classmethod
    def _check_mode(cls, value: Any) -> str:
        return validate_public_mode(value)

    @field_validator("protocol", mode="before")
    @classmethod
    def _check_protocol(cls, value: Any) -> str:
        if value is None:
            return "http"
        if value != "http":
            raise ValueError("专用公网入口仅支持 http；HTTPS 请使用 loopback 交由运维终止 TLS")
        return value

    @field_validator("listenPort")
    @classmethod
    def _check_port(cls, value: int | None) -> int | None:
        if value is not None and not 1 <= value <= 65535:
            raise ValueError(f"监听端口越界：{value}")
        return value

    @model_validator(mode="after")
    def _check_listen_tuple(self) -> PublicGrant:
        fields = (self.addressFamily, self.listenHost, self.listenPort)
        if any(item is not None for item in fields) and not all(
            item is not None for item in fields
        ):
            raise ValueError("addressFamily/listenHost/listenPort 必须同时给出或同时留空")
        if self.listenHost is not None and self.listenPort is not None:
            family, host, _port = validate_listen_target(
                self.mode, self.listenHost, self.listenPort, self.addressFamily
            )
            object.__setattr__(self, "addressFamily", family)
            object.__setattr__(self, "listenHost", host)
        return self

    def binding(self) -> dict[str, Any] | None:
        if self.listenHost is None:
            return None
        return {
            "address_family": self.addressFamily,
            "listen_host": self.listenHost,
            "listen_port": self.listenPort,
        }


class InstanceVisibilityPolicy(BaseModel):
    """单实例策略：``private=[]`` 即 local；公网必须显式方式。

    ``httpShareScopes`` 默认空，只能包含 ``private`` 已授权的范围；开启 HTTP
    分享不会撤销对应的 HTTPS 主入口。请求层用 :func:`resolve_http_share_scopes`
    区分字段省略（与现有私网取交集）与显式空数组（关闭全部私网 HTTP）。
    """

    model_config = ConfigDict(extra="forbid")

    version: int = VISIBILITY_VERSION
    private: list[PrivateNetwork] = Field(default_factory=list)
    httpShareScopes: list[PrivateNetwork] = Field(default_factory=list)
    public: PublicGrant | None = None
    lanNetworks: list[str] | None = None

    @field_validator("lanNetworks", mode="before")
    @classmethod
    def _check_instance_lan_networks(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, list):
            raise ValueError("lanNetworks 必须是列表")
        return normalize_lan_networks(value)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != VISIBILITY_VERSION:
            raise VisibilityPolicyError(f"不支持的可见范围版本：{value!r}")
        return value

    @field_validator("private", mode="before")
    @classmethod
    def _check_private(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("private 必须是列表")
        return validate_private_set(value)

    @field_validator("httpShareScopes", mode="before")
    @classmethod
    def _check_http_share_scopes(cls, value: Any) -> list[str]:
        if value is None:
            raise ValueError("httpShareScopes 必须为列表；关闭全部 HTTP 分享请使用空数组 []")
        if not isinstance(value, list):
            raise ValueError("httpShareScopes 必须是列表")
        return validate_private_set(value)

    @model_validator(mode="after")
    def _check_lan_network_scope(self) -> InstanceVisibilityPolicy:
        if self.lanNetworks is not None and "lan" not in self.private:
            raise ValueError("lanNetworks 仅在 private 包含 lan 时可用；private=tailscale/local 不得携带 LAN 网段")
        unknown = [scope for scope in self.httpShareScopes if scope not in self.private]
        if unknown:
            raise ValueError(
                "httpShareScopes 只能包含已授权私网范围；未授权："
                + ", ".join(unknown)
            )
        return self

    @property
    def preset(self) -> str:
        if self.public is not None:
            return "public"
        if not self.private:
            return "local"
        return "+".join(self.private)

    @property
    def is_local(self) -> bool:
        return not self.private and self.public is None

    @classmethod
    def from_preset(cls, preset: str) -> InstanceVisibilityPolicy:
        """仅接受四种预设或 lan+tailscale；public 必须另给 mode。"""
        if preset == "local":
            return cls(private=[])
        if preset == "lan":
            return cls(private=["lan"])
        if preset == "tailscale":
            return cls(private=["tailscale"])
        if preset in {"lan+tailscale", "tailscale+lan"}:
            return cls(private=["lan", "tailscale"])
        if preset == "public":
            raise VisibilityPolicyError("public 预设必须显式选择 direct 或 loopback 方式")
        raise VisibilityPolicyError(f"未知可见范围预设：{preset!r}")


class ManagementPolicy(BaseModel):
    """管理面独立单选；禁止 public；local 不得与远程字段并列。"""

    model_config = ConfigDict(extra="forbid")

    scope: ManagementScope = "local"
    networks: list[str] = Field(default_factory=list)

    @field_validator("scope", mode="before")
    @classmethod
    def _check_scope(cls, value: Any) -> str:
        if value == "public":
            raise ValueError("管理面禁止 public 范围")
        if value not in MANAGEMENT_SCOPES:
            raise ValueError(
                f"未知管理范围：{value!r}（仅支持 local / lan / tailscale，区分大小写）"
            )
        return value

    @field_validator("networks", mode="before")
    @classmethod
    def _check_networks(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("management.networks 必须是列表")
        return normalize_lan_networks(value)

    @model_validator(mode="after")
    def _check_scope_networks(self) -> ManagementPolicy:
        if self.scope == "lan":
            if not self.networks:
                raise ValueError("管理范围 scope=lan 时必须至少提供一个 LAN 网段")
        elif self.networks:
            raise ValueError(f"管理范围 scope={self.scope} 时不得同时设置 LAN 网段")
        return self


class ApplicationDefaultPolicy(BaseModel):
    """新应用私有默认范围；仅私有，不追溯已有实例。"""

    model_config = ConfigDict(extra="forbid")

    private: list[PrivateNetwork] = Field(default_factory=list)

    @field_validator("private", mode="before")
    @classmethod
    def _check_private(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("applicationDefault.private 必须是列表")
        return validate_private_set(value)

    @property
    def preset(self) -> str:
        if not self.private:
            return "local"
        return "+".join(self.private)


class OutletPolicy(BaseModel):
    """每工作区一个逻辑公网出口；默认关闭。"""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False

    @field_validator("enabled", mode="before")
    @classmethod
    def _check_bool(cls, value: Any) -> bool:
        if not isinstance(value, bool):
            raise ValueError("outlet.enabled 必须是布尔值")
        return value


class WorkspaceVisibilityPolicy(BaseModel):
    """``local-web.yml`` 的 ``visibility`` 段。

    ``lanNetworks`` 是工作区级应用 LAN 授权网段，独立于管理面范围；管理面保持
    ``local``/``tailscale`` 时也能为应用授权 LAN。旧配置若只在
    ``management.networks``（scope=lan）中给出网段，继续兼容作为应用 LAN 网段。
    """

    model_config = ConfigDict(extra="forbid")

    version: int = VISIBILITY_VERSION
    management: ManagementPolicy = Field(default_factory=ManagementPolicy)
    applicationDefault: ApplicationDefaultPolicy = Field(default_factory=ApplicationDefaultPolicy)
    outlet: OutletPolicy = Field(default_factory=OutletPolicy)
    lanNetworks: list[str] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def _check_version(cls, value: int) -> int:
        if value != VISIBILITY_VERSION:
            raise VisibilityPolicyError(f"不支持的可见范围版本：{value!r}")
        return value

    @field_validator("lanNetworks", mode="before")
    @classmethod
    def _check_lan_networks(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("lanNetworks 必须是列表")
        return normalize_lan_networks(value)

    @model_validator(mode="before")
    @classmethod
    def _lift_application_lan_networks(cls, value: Any) -> Any:
        """接受旧/替代写法：顶层 applicationNetworks/appNetworks 或
        applicationDefault.networks；统一提升到独立字段，避免管理面 scope 限制。"""
        if not isinstance(value, dict):
            return value
        data = dict(value)
        lifted: Any = None
        for alias in (
            "applicationNetworks",
            "appNetworks",
            "applicationLanNetworks",
            "appLanNetworks",
        ):
            if alias in data:
                if lifted is not None:
                    raise ValueError("应用 LAN 网段字段重复")
                lifted = data.pop(alias)
        app_default = data.get("applicationDefault")
        if isinstance(app_default, dict) and "networks" in app_default:
            nested = dict(app_default)
            nested_networks = nested.pop("networks")
            data["applicationDefault"] = nested
            if lifted is not None:
                raise ValueError("应用 LAN 网段字段重复")
            lifted = nested_networks
        if lifted is not None:
            if "lanNetworks" in data:
                raise ValueError("应用 LAN 网段字段重复")
            data["lanNetworks"] = lifted
        return data

    def application_lan_networks(self) -> list[str]:
        """应用私网 LAN 的显式授权网段；管理面 scope=lan 的旧配置保持兼容。"""
        if self.lanNetworks:
            return list(self.lanNetworks)
        if self.management.scope == "lan" and self.management.networks:
            return list(self.management.networks)
        return []


def default_workspace_visibility() -> WorkspaceVisibilityPolicy:
    """新建模型的默认策略：管理 local、应用默认 local、公网出口关闭。"""
    return WorkspaceVisibilityPolicy()


def parse_instance_visibility(value: Any) -> InstanceVisibilityPolicy:
    """解析实例策略；旧字段/未知字段一律拒绝。"""
    if isinstance(value, InstanceVisibilityPolicy):
        return value
    if isinstance(value, str):
        return InstanceVisibilityPolicy.from_preset(value)
    if not isinstance(value, dict):
        raise VisibilityPolicyError("实例可见范围必须是对象或预设字符串")
    # `visibility: public` 这类旧/误用写法没有显式方式，必须拒绝而不是自动直开。
    if "mode" in value and "public" not in value:
        raise VisibilityPolicyError("公网方式必须写在 public.mode 内")
    return InstanceVisibilityPolicy.model_validate(value)


def parse_workspace_visibility(value: Any) -> WorkspaceVisibilityPolicy:
    if isinstance(value, WorkspaceVisibilityPolicy):
        return value
    if not isinstance(value, dict):
        raise VisibilityPolicyError("visibility 段必须是对象")
    return WorkspaceVisibilityPolicy.model_validate(value)


def visibility_from_config_dict(data: dict[str, Any]) -> WorkspaceVisibilityPolicy | None:
    """从配置字典取出策略段；缺失返回 None（旧工作区），显式 null 同样视为未启用。"""
    if "visibility" not in data or data.get("visibility") is None:
        return None
    return parse_workspace_visibility(data["visibility"])


# ---- 端口用途校验（W01.06）--------------------------------------------------


def _config_port_map(config: Any) -> dict[int, str]:
    """返回当前配置下所有按用途禁止作为专用目标的端口。"""
    occupied: dict[int, str] = {port: f"固定保留端口 {port}" for port in ALWAYS_FORBIDDEN_PORTS}
    mapping = {
        "managerPort": "管理服务后端",
        "managerTlsPort": "内部 HTTPS 管理入口",
        "staticGatewayPort": "普通别名入口",
        "gatewayTlsPort": "内部 HTTPS 别名入口",
        "gatewayPlainPort": "明文备用入口",
    }
    for attr, label in mapping.items():
        port = getattr(config, attr, None)
        if isinstance(port, int) and not isinstance(port, bool):
            occupied.setdefault(port, label)
    pool = getattr(config, "portPool", None)
    if pool is not None:
        for port in range(int(pool.start), int(pool.end) + 1):
            occupied.setdefault(port, "实例运行端口池")
    return occupied


def forbidden_port_reason(
    port: int,
    *,
    config: Any,
    purpose: str = "public",
    admin_port: int | None = None,
    existing_instance_ports: Any = (),
    reserved_ports: Any = (),
) -> str | None:
    """返回端口被禁止的原因；None 表示可用（仍需检查 OS 占用与网关归属）。"""
    if purpose not in {"public", "private_dedicated"}:
        raise ValueError(f"未知端口用途：{purpose!r}")
    if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
        return f"端口越界：{port!r}"
    occupied = _config_port_map(config)
    if port in occupied:
        return f"端口 {port} 属于{occupied[port]}，禁止作为专用入口"
    if admin_port is not None and port == admin_port:
        return f"端口 {port} 属于网关管理接口"
    if port == ADMIN_DEFAULT_PORT:
        return f"端口 {port} 属于默认网关管理接口"
    if port in {int(p) for p in existing_instance_ports}:
        return f"端口 {port} 已被实例后端占用"
    if port in {int(p) for p in reserved_ports}:
        return f"端口 {port} 仍在资源保留记录中"
    return None


def assert_port_usable(
    port: int,
    *,
    config: Any,
    purpose: str = "public",
    admin_port: int | None = None,
    existing_instance_ports: Any = (),
    reserved_ports: Any = (),
) -> None:
    reason = forbidden_port_reason(
        port,
        config=config,
        purpose=purpose,
        admin_port=admin_port,
        existing_instance_ports=existing_instance_ports,
        reserved_ports=reserved_ports,
    )
    if reason:
        raise VisibilityPolicyError(reason)



def workspace_visibility_revision(config: Any) -> int:
    """稳定的工作区可见范围修订号（乐观并发用；基于策略 JSON 摘要）。

    旧工作区没有 ``visibility`` 段时返回 1，保证快照/前端始终有可比较的基线。
    """
    vis = getattr(config, "visibility", None)
    if vis is None:
        return 1
    try:
        if hasattr(vis, "model_dump"):
            payload = vis.model_dump(mode="json")
        elif isinstance(vis, dict):
            payload = vis
        else:
            payload = str(vis)
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001
        raw = repr(vis)
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return (int.from_bytes(digest[:4], "big") % 2147483646) + 1


__all__ = [
    "ADMIN_DEFAULT_PORT",
    "ALWAYS_FORBIDDEN_PORTS",
    "ApplicationDefaultPolicy",
    "DEFAULT_RESERVED_PORTS",
    "InstanceVisibilityPolicy",
    "LAN_PRIVATE_RANGES",
    "MANAGEMENT_SCOPES",
    "ManagementPolicy",
    "OutletPolicy",
    "PRIVATE_NETWORKS",
    "PUBLIC_MODES",
    "PublicGrant",
    "VisibilityBlockedError",
    "VisibilityConflictError",
    "VisibilityPolicyError",
    "VISIBILITY_VERSION",
    "WorkspaceVisibilityPolicy",
    "assert_port_usable",
    "canonical_json",
    "default_workspace_visibility",
    "digest_payload",
    "forbidden_port_reason",
    "normalize_lan_networks",
    "parse_instance_visibility",
    "resolve_http_share_scopes",
    "parse_workspace_visibility",
    "validate_lan_cidr",
    "validate_listen_target",
    "validate_public_mode",
    "visibility_from_config_dict",
    "workspace_visibility_revision",
]
