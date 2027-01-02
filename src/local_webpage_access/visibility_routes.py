"""W04：确定性网关路由清单与分面渲染（本地 / 管理 / 私网 / 公网）。

路由清单是纯数据：给定工作区、入口、接入方式、监听地址/端口、地址族、实例身份
和策略版本，重复编译得到完全相同的清单与摘要。渲染器不再 glob 导入磁盘 `conf`
目录，残留片段不会形成路由；各入口只渲染属于该入口的实例路由。

工作区编译会持久化私网端口映射与保留记录，不直接触碰 Caddy 进程；应用与核实见
:mod:`local_webpage_access.visibility_apply`。
"""

from __future__ import annotations

import contextlib
import hashlib
import ipaddress
import json
import logging
import re
import sqlite3
import subprocess
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterable, Literal

from local_webpage_access.caddy_logging import (
    render_access_log_block,
    render_global_log_options,
)
from local_webpage_access.errors import RegistryError
from local_webpage_access.static_precompress import render_file_server_directives
from local_webpage_access.paths import validate_path_alias
from local_webpage_access.ports import format_http_host, is_port_in_use
from local_webpage_access.visibility_policy import (
    ADMIN_DEFAULT_PORT,
    VisibilityPolicyError,
    digest_payload,
    normalize_lan_networks,
    validate_listen_target,
)

log = logging.getLogger(__name__)

_RATE_LIMIT_AVAILABLE: bool | None = None
_RATE_LIMIT_PROBE_LOCK = threading.Lock()

_SECURITY_HEADER_LINES = (
    "\t\tX-Content-Type-Options nosniff",
    "\t\tX-Frame-Options SAMEORIGIN",
    "\t\tReferrer-Policy strict-origin-when-cross-origin",
)
_REQUEST_BODY_LIMIT = "10MB"

RouteScope = Literal["local", "management", "private", "public"]
RouteProtocol = Literal["http", "https"]
SCOPES: tuple[str, ...] = ("local", "management", "private", "public")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

# 区分“未指定 override（保留现有授权）”与“显式清空公网授权（None）”。
_KEEP = object()


class RouteConflictError(VisibilityPolicyError):
    """路由清单冲突或未命中的路由引用。"""


class ShareCandidateChanged(RouteConflictError):
    """已确认的分享入口在实际编译前发生漂移，尚未向网关提交。"""


def route_response_marker(route: "RouteEntry") -> str:
    """路由级响应标识（供连通性探针确认命中真实路由而非无关服务）。

    W17.3：标识覆盖整条规范化路由（上游、hosts、TLS、来源许可、静态根、
    path_prefix、serve、local_alias_prefixes、版本等），不再漏计只改上游/
    路径/来源的字段；仍只输出 16 位摘要，不泄露配置内容。
    """
    return digest_payload(route.canonical())[:16]


def route_probe_identity(route: "RouteEntry") -> str:
    """兼容别名：与 route_response_marker 返回相同稳定路由标识。"""
    return route_response_marker(route)


@dataclass(frozen=True)
class RouteEntry:
    """单条确定性路由；一条记录对应一个入口上的一个实例/别名或管理入口。"""

    entry_id: str
    workspace_id: str
    scope: RouteScope
    access_mode: str
    address_family: str
    listen_host: str
    listen_port: int
    protocol: RouteProtocol = "http"
    upstream_host: str = "127.0.0.1"
    upstream_port: int | None = None
    instance_id: str | None = None
    instance_identity: str | None = None
    policy_revision: int | str = 0
    route_version: int | str = 0
    aliases: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()
    tls: str = "off"
    tls_names: tuple[str, ...] = ()
    source: str = "workspace"
    path_prefix: str = "/"
    # 来源许可 CIDR（LAN 授权网段 / Tailscale 地址段）；空表示不额外限制。
    allowed_sources: tuple[str, ...] = ()
    # proxy = 反代到上游实例；static = 本地静态文件服务（统一清单渲染）。
    serve: str = "proxy"
    root: str | None = None
    spa_fallback: bool = False
    # 静态构建产物启用 Caddy file_server precompressed（默认关闭）。
    precompressed: bool = False
    # 本机静态端口直达兼容：按路径别名构建的 SPA（VITE_BASE=/<alias>/）在
    # 127.0.0.1:<port> 访问时会请求 /<alias>/assets/...，通过 uri strip_prefix
    # 剥离该前缀避免白屏，同时不影响经由网关反代已剥离前缀的根路径请求。
    local_alias_prefixes: tuple[str, ...] = ()

    def excludes_self(self) -> bool:
        address = ipaddress.ip_address(self.listen_host.strip("[]"))
        return bool(self.allowed_sources) and not any(
            address in ipaddress.ip_network(cidr, strict=False) for cidr in self.allowed_sources
        )

    def canonical(self) -> dict[str, Any]:
        data = asdict(self)
        data["aliases"] = list(self.aliases)
        data["hosts"] = list(self.hosts)
        data["tls_names"] = list(self.tls_names)
        data["allowed_sources"] = list(self.allowed_sources)
        if self.local_alias_prefixes:
            data["local_alias_prefixes"] = list(self.local_alias_prefixes)
        else:
            data.pop("local_alias_prefixes", None)
        return data

    def listen_key(self) -> tuple[str, str, int, str]:
        return (self.access_mode, self.address_family, self.listen_host, int(self.listen_port))

    def route_key(self) -> tuple[Any, ...]:
        return (
            self.scope,
            self.access_mode,
            self.address_family,
            self.listen_host,
            int(self.listen_port),
            self.protocol,
            self.tls,
            tuple(self.aliases),
            tuple(self.hosts),
            self.instance_identity or "",
            self.instance_id or "",
            str(self.policy_revision),
            str(self.route_version),
            self.entry_id,
        )


@dataclass(frozen=True)
class RoutePlan:
    """工作区路由清单；摘要写入运行配置注释以便核实实际加载版本。"""

    workspace_id: str
    routes: tuple[RouteEntry, ...]
    policy_revision: int = 0
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def digest(self) -> str:
        return digest_payload(
            {
                "workspace_id": self.workspace_id,
                "policy_revision": self.policy_revision,
                "routes": [
                    route.canonical() for route in sorted(self.routes, key=RouteEntry.route_key)
                ],
            }
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "policy_revision": self.policy_revision,
            "digest": self.digest(),
            "warnings": list(self.warnings),
            "routes": [
                route.canonical() for route in sorted(self.routes, key=RouteEntry.route_key)
            ],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> RoutePlan:
        routes = []
        for raw in payload.get("routes", []):
            data = dict(raw)
            data["aliases"] = tuple(data.get("aliases") or ())
            data["hosts"] = tuple(data.get("hosts") or ())
            data["tls_names"] = tuple(data.get("tls_names") or ())
            data["allowed_sources"] = tuple(data.get("allowed_sources") or ())
            data["local_alias_prefixes"] = tuple(data.get("local_alias_prefixes") or ())
            allowed_fields = set(RouteEntry.__dataclass_fields__)
            routes.append(RouteEntry(**{k: v for k, v in data.items() if k in allowed_fields}))
        return cls(
            workspace_id=str(payload.get("workspace_id") or ""),
            routes=tuple(routes),
            policy_revision=int(payload.get("policy_revision") or 0),
            warnings=tuple(payload.get("warnings") or ()),
        )

    def by_scope(self, scope: RouteScope) -> list[RouteEntry]:
        return [route for route in self.routes if route.scope == scope]

    def digest_marker(self) -> str:
        return f"visibility-plan:{self.digest()}"


def _normalize_alias(value: str) -> str:
    validate_path_alias(value)
    return value


def _is_loopback_host(host: str) -> bool:
    raw = (host or "").strip().strip("[]")
    if raw.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(raw).is_loopback
    except ValueError:
        return False


def _normalize_sources(sources: Iterable[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    for item in sources:
        raw = str(item or "").strip()
        if not raw:
            # B05：空白来源不得被静默丢弃而渲染成无 remote_ip 限制的入口。
            raise RouteConflictError("来源许可不得包含空白项")
        try:
            network = ipaddress.ip_network(raw, strict=False)
        except ValueError as exc:
            raise RouteConflictError(f"来源许可不是合法网段/IP：{raw!r}") from exc
        if network.prefixlen == 0:
            raise RouteConflictError("来源许可禁止使用通配网段 0.0.0.0/0 或 ::/0")
        normalized.append(str(network))
    return tuple(sorted(set(normalized)))


def _is_host_or_ip(value: str) -> bool:
    import re

    raw = str(value or "")
    if not raw or raw != raw.strip() or "/" in raw or len(raw) > 255:
        return False
    if any(ch.isspace() or ch in "{}\"'`#;\\" for ch in raw):
        return False
    candidate = raw[1:-1] if raw.startswith("[") and raw.endswith("]") else raw
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        # 仅允许普通 DNS 主机名（标签字母数字连字符，不以连字符开头结尾）。
        if ".." in candidate or candidate.startswith(".") or candidate.endswith("."):
            return False
        return re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*", candidate) is not None


def _validate_upstream(host: Any, port: Any, *, entry_id: str = "") -> None:
    """严格校验反代上游地址与端口，防止绕过上层编译传入不完整/注入片段。"""
    if not isinstance(host, str) or not host or host != host.strip():
        raise RouteConflictError(f"路由 {entry_id or '<unknown>'} 上游地址非法：{host!r}")
    if not _is_host_or_ip(host):
        raise RouteConflictError(f"路由 {entry_id or '<unknown>'} 上游地址非法：{host!r}")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise RouteConflictError(f"路由 {entry_id or '<unknown>'} 上游端口非法：{port!r}")


def _validate_entry(entry: RouteEntry) -> None:
    if entry.scope not in SCOPES:
        raise RouteConflictError(f"未知路由作用域：{entry.scope!r}")
    if entry.protocol not in ("http", "https"):
        raise RouteConflictError(f"未知协议：{entry.protocol!r}")
    if entry.protocol == "https" and entry.tls == "off":
        raise RouteConflictError("https 路由必须启用并计算证书配置")
    if entry.serve not in ("proxy", "static"):
        raise RouteConflictError(f"未知入口类型：{entry.serve!r}")
    if not entry.entry_id:
        raise RouteConflictError("路由缺少 entry_id")
    if entry.workspace_id == "":
        raise RouteConflictError("路由缺少 workspace_id")
    if entry.listen_host in ("0.0.0.0", "::", "[::]"):
        raise RouteConflictError(
            f"路由 {entry.entry_id} 使用通配监听地址 {entry.listen_host}；必须明确地址/范围"
        )
    try:
        address = ipaddress.ip_address(entry.listen_host.strip("[]"))
    except ValueError as exc:
        raise RouteConflictError(f"监听地址不是合法 IP：{entry.listen_host!r}") from exc
    derived_family = "ipv4" if isinstance(address, ipaddress.IPv4Address) else "ipv6"
    if entry.address_family != derived_family:
        raise RouteConflictError(
            f"地址族 {entry.address_family!r} 与监听地址 {entry.listen_host!r} 不匹配"
        )
    if not 1 <= int(entry.listen_port) <= 65535:
        raise RouteConflictError(f"监听端口越界：{entry.listen_port}")
    if entry.scope == "public" and not entry.listen_host:
        raise RouteConflictError("公网路由缺少监听地址")
    if isinstance(entry.upstream_port, bool) or (
        entry.upstream_port is not None
        and (not isinstance(entry.upstream_port, int) or not 1 <= entry.upstream_port <= 65535)
    ):
        raise RouteConflictError(f"上游端口非法：{entry.upstream_port!r}")
    if entry.serve == "proxy":
        if entry.upstream_port is None:
            raise RouteConflictError(f"反向代理路由 {entry.entry_id} 缺少上游端口")
        _validate_upstream(entry.upstream_host, entry.upstream_port, entry_id=entry.entry_id)
    if entry.serve == "static":
        if entry.scope != "local":
            raise RouteConflictError("静态文件服务只能属于本机回环 local 作用域")
        if not entry.root:
            raise RouteConflictError("静态文件路由缺少站点根目录")
        if entry.aliases:
            raise RouteConflictError("静态文件路由不支持路径别名")
    if entry.scope == "local":
        if not _is_loopback_host(entry.listen_host):
            raise RouteConflictError("local 作用域必须仅监听回环地址")
        if entry.aliases:
            raise RouteConflictError("local 作用域不得挂载应用别名")
    for host in entry.hosts:
        if not _is_host_or_ip(host):
            raise RouteConflictError(f"路由 Host/SAN 非法或不得为 CIDR 网段：{host!r}")
    for tls_name in entry.tls_names:
        if not _is_host_or_ip(tls_name):
            raise RouteConflictError(f"路由 TLS 名称非法：{tls_name!r}")
    if entry.scope in ("private", "public") and entry.aliases:
        if len(entry.aliases) != len(set(entry.aliases)):
            raise RouteConflictError(f"路由 {entry.entry_id} 存在重复别名")
        for alias in entry.aliases:
            _normalize_alias(alias)
    if entry.scope == "management" and entry.aliases:
        raise RouteConflictError("管理路由不得挂载应用别名")
    if entry.scope == "management" and entry.instance_id:
        raise RouteConflictError("发布应用不得产生管理路由")
    if entry.scope == "public" and not entry.instance_identity:
        raise RouteConflictError("公网路由缺少实例身份，拒绝未授权入口")
    if entry.scope == "public" and not entry.instance_id:
        raise RouteConflictError("公网路由缺少实例 ID")
    if entry.scope == "private" and not entry.allowed_sources:
        raise RouteConflictError(f"私网路由 {entry.entry_id} 缺少授权来源网段")
    normalized_sources = _normalize_sources(entry.allowed_sources) if entry.allowed_sources else ()
    if entry.scope == "private" and not normalized_sources:
        raise RouteConflictError(f"私网路由 {entry.entry_id} 缺少授权来源网段")
    if entry.scope == "management" and entry.access_mode != "local" and not normalized_sources:
        raise RouteConflictError("远程管理路由缺少来源许可网段")


def validate_route_plan(plan: RoutePlan) -> None:
    """校验清单冲突：重复路由、监听冲突、别名跨入口/跨实例冲突。"""
    seen_ids: set[str] = set()
    seen_routes: set[tuple[Any, ...]] = set()
    alias_owner: dict[tuple[Any, ...], tuple[str, str]] = {}
    # 预收集全部私网别名（不依赖路由排序，保证公网路由在前时也能挡住复用）。
    private_alias_texts: set[str] = {
        alias
        for item in plan.routes
        if item.scope == "private"
        for alias in item.aliases
    }
    # 同一实际监听地址:端口只能有一个 Caddy site block：同 scope/access_mode/protocol/tls
    # 的多别名条目允许合并在同一块，其它组合（lan vs tailscale、私网别名 vs 公网、
    # 管理 vs 应用、local 静态 vs 代理）一律拒绝，避免 caddy adapt ambiguous site。
    listener_owner: dict[tuple[str, str, int], tuple[str, str, str, str, str]] = {}
    # 私网同一监听地址端口只允许“多个带别名条目”共享；无别名条目独占且不得混排，
    # 避免根路径反代遮蔽别名或串站。
    private_listener_shapes: dict[tuple[str, str, int], tuple[bool, str]] = {}

    def _claim_listener(entry: RouteEntry, *, allow_group: bool) -> None:
        key = (entry.address_family, entry.listen_host, int(entry.listen_port))
        group = (entry.scope, entry.access_mode, entry.protocol, entry.tls)
        prior = listener_owner.get(key)
        if prior is not None:
            prior_id, prior_scope, prior_mode, prior_proto, prior_tls = prior
            if not allow_group or (prior_scope, prior_mode, prior_proto, prior_tls) != group:
                raise RouteConflictError(
                    f"监听冲突：{entry.entry_id} 与 {prior_id} 共享地址端口 "
                    f"{entry.listen_host}:{entry.listen_port}（作用域/接入方式或协议不同）"
                )
        else:
            listener_owner[key] = (entry.entry_id, *group)

    for entry in plan.routes:
        _validate_entry(entry)
        if entry.entry_id in seen_ids:
            raise RouteConflictError(f"重复的 entry_id：{entry.entry_id}")
        seen_ids.add(entry.entry_id)
        route_key = entry.route_key()
        if route_key in seen_routes:
            raise RouteConflictError(f"重复路由：{entry.entry_id}")
        seen_routes.add(route_key)
        if entry.scope == "management":
            _claim_listener(entry, allow_group=False)
        elif entry.scope in ("private", "local"):
            _claim_listener(entry, allow_group=True)
            if entry.scope == "private":
                shape_key = (entry.address_family, entry.listen_host, int(entry.listen_port))
                has_alias = bool(entry.aliases)
                prior_shape = private_listener_shapes.get(shape_key)
                if prior_shape is None:
                    private_listener_shapes[shape_key] = (has_alias, entry.entry_id)
                else:
                    prior_has_alias, prior_entry = prior_shape
                    if not has_alias or not prior_has_alias:
                        raise RouteConflictError(
                            f"私网监听冲突：{entry.entry_id} 与 {prior_entry} 共享地址端口 "
                            f"{entry.listen_host}:{entry.listen_port}；无别名根路径条目必须独占，"
                            "不得与另一无别名条目或有别名条目混排"
                        )
            listener_key = (
                entry.scope,
                entry.access_mode,
                entry.listen_host,
                int(entry.listen_port),
            )
            for alias in entry.aliases:
                key = (*listener_key, alias)
                prior = alias_owner.get(key)
                if prior is not None:
                    raise RouteConflictError(
                        f"别名 /{alias}/ 冲突：{prior[0]} 与 {entry.scope}:{entry.entry_id}"
                    )
                alias_owner[key] = (
                    f"{entry.scope}:{entry.entry_id}",
                    entry.instance_identity or "",
                )
                # private_alias_texts 已预先由全部私网条目填充
        else:
            for alias in entry.aliases:
                if alias in private_alias_texts:
                    raise RouteConflictError(f"公网路由不得复用别名 /{alias}/")
                key = ("public", "", alias)
                prior = alias_owner.get(key)
                if prior is not None:
                    raise RouteConflictError(f"公网路由不得复用别名 /{alias}/（已属于 {prior[0]}）")
                alias_owner[key] = (f"public:{entry.entry_id}", entry.instance_identity or "")
            _claim_listener(entry, allow_group=False)

    # 管理端口不能与任何实例共享端口（含不同地址族/地址），避免发布应用产生管理路由。
    management_ports = {entry.listen_port for entry in plan.routes if entry.scope == "management"}
    for entry in plan.routes:
        if entry.scope != "management" and entry.listen_port in management_ports:
            raise RouteConflictError(
                f"实例路由 {entry.entry_id} 不得使用管理端口 {entry.listen_port}"
            )
    # 监听地址与上游地址完全相同（同为回环且同端口）即自反代死循环，拒绝。
    for entry in plan.routes:
        if entry.serve != "proxy" or entry.upstream_port is None:
            continue
        if (
            int(entry.listen_port) == int(entry.upstream_port)
            and entry.upstream_host == entry.listen_host
        ):
            raise RouteConflictError(
                f"路由 {entry.entry_id} 监听地址与上游地址相同（{entry.listen_host}:{entry.listen_port}），拒绝自反代"
            )
        if entry.scope == "management" and int(entry.listen_port) == int(entry.upstream_port):
            raise RouteConflictError(
                f"管理入口监听端口与上游端口相同（{entry.listen_port}），拒绝自反代"
            )
        if (
            int(entry.listen_port) == int(entry.upstream_port)
            and _is_loopback_host(entry.listen_host)
            and _is_loopback_host(entry.upstream_host)
        ):
            raise RouteConflictError(
                f"路由 {entry.entry_id} 回环监听与上游端口相同（{entry.listen_port}），拒绝自反代"
            )
    # 同一实际入口内的别名不得前缀相似造成串站。
    grouped_aliases: dict[tuple[Any, ...], list[str]] = {}
    for key, (owner, _identity) in alias_owner.items():
        if key[0] == "public":
            group_key: tuple[Any, ...] = ("public",)
            alias = str(key[2])
        else:
            # (scope, access_mode, listen_host, listen_port, alias)
            group_key = tuple(key[:4])
            alias = str(key[4])
        grouped_aliases.setdefault(group_key, []).append(alias)
        _ = owner
    for aliases in grouped_aliases.values():
        for a in aliases:
            for b in aliases:
                if a != b and (a.startswith(b + "-") or b.startswith(a + "-")):
                    raise RouteConflictError(f"别名 /{a}/ 与 /{b}/ 前缀相似，禁止同时发布")


def compile_route_plan(
    workspace_id: str, entries: Iterable[RouteEntry | dict[str, Any]]
) -> RoutePlan:
    """规范化条目并返回确定性清单；输入顺序不影响结果。"""
    canonical_entries: list[RouteEntry] = []
    for item in entries:
        if isinstance(item, RouteEntry):
            entry = item
            if entry.workspace_id and entry.workspace_id != workspace_id:
                raise RouteConflictError(
                    f"路由 {entry.entry_id} 的 workspace_id={entry.workspace_id!r} 不属于 {workspace_id!r}"
                )
        else:
            data = dict(item)
            if not data.get("workspace_id"):
                data["workspace_id"] = workspace_id
            elif data["workspace_id"] != workspace_id:
                raise RouteConflictError(
                    f"路由 {data.get('entry_id')} 的 workspace_id={data['workspace_id']!r} 不属于 {workspace_id!r}"
                )
            for key in ("aliases", "hosts", "tls_names", "allowed_sources", "local_alias_prefixes"):
                if key in data and data[key] is not None:
                    data[key] = tuple(sorted(set(data[key])))
            allowed_fields = set(RouteEntry.__dataclass_fields__)
            entry = RouteEntry(**{k: v for k, v in data.items() if k in allowed_fields})
        canonical_entries.append(
            RouteEntry(
                entry_id=entry.entry_id,
                workspace_id=entry.workspace_id or workspace_id,
                scope=entry.scope,
                access_mode=entry.access_mode,
                address_family=entry.address_family,
                listen_host=entry.listen_host,
                listen_port=int(entry.listen_port),
                protocol=entry.protocol,
                upstream_host=entry.upstream_host,
                upstream_port=int(entry.upstream_port) if entry.upstream_port is not None else None,
                instance_id=entry.instance_id,
                instance_identity=entry.instance_identity,
                policy_revision=entry.policy_revision,
                route_version=entry.route_version,
                aliases=tuple(sorted(set(entry.aliases))),
                hosts=tuple(sorted(set(entry.hosts))),
                tls=entry.tls,
                tls_names=tuple(sorted(set(entry.tls_names))),
                source=entry.source,
                path_prefix=entry.path_prefix,
                allowed_sources=tuple(sorted(set(entry.allowed_sources))),
                serve=entry.serve,
                root=entry.root,
                spa_fallback=bool(entry.spa_fallback),
                precompressed=bool(entry.precompressed),
                # W17.3：重建条目时保留本机静态端口别名前缀，避免辅助编译
                # 把 SPA 的 VITE_BASE 剥离规则静默丢弃。
                local_alias_prefixes=tuple(sorted(set(entry.local_alias_prefixes))),
            )
        )
    plan = RoutePlan(
        workspace_id=workspace_id,
        routes=tuple(sorted(canonical_entries, key=RouteEntry.route_key)),
    )
    validate_route_plan(plan)
    return plan


def _management_entries(
    workspace_id: str,
    management: Any,
    warnings: list[str],
) -> list[RouteEntry]:
    raw_items = management if isinstance(management, list) else ([management] if management else [])
    entries: list[RouteEntry] = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        scope = str(raw.get("scope", "local"))
        if scope == "public":
            raise RouteConflictError("管理面禁止 public 路由")
        if scope == "local":
            # 本地管理保留管理后端回环直连，不生成管理网关反代路由（避免自反代）。
            continue
        listen_host = str(raw.get("listenHost") or "")
        if not listen_host:
            raise RouteConflictError("远程管理路由缺少真实本机监听地址")
        if "/" in listen_host:
            raise RouteConflictError(f"管理监听地址不得为网段：{listen_host!r}")
        address_family = raw.get("addressFamily") or (
            "ipv6" if ":" in str(listen_host) else "ipv4"
        )
        port = int(raw.get("listenPort", raw.get("manager_port", 17800)))
        protocol = raw.get("protocol", "http")
        tls = raw.get("tls", "off")
        hosts = tuple(raw.get("hosts") or ())
        tls_names = tuple(raw.get("tls_names") or hosts)
        allowed_sources = tuple(raw.get("allowed_sources") or ())
        entry_id = str(
            raw.get("entry_id")
            or ("management" if len(raw_items) == 1 and raw.get("single") else "")
            or f"management:{scope}:{listen_host}"
        )
        entries.append(
            RouteEntry(
                entry_id=entry_id,
                workspace_id=workspace_id,
                scope="management",
                access_mode=scope,
                address_family=address_family,
                listen_host=listen_host,
                listen_port=port,
                protocol=protocol,
                upstream_host="127.0.0.1",
                upstream_port=int(raw.get("upstreamPort", raw.get("manager_port", 17800))),
                hosts=hosts,
                tls=tls,
                tls_names=tls_names,
                allowed_sources=allowed_sources,
                source="workspace.management",
            )
        )
    _ = warnings
    return entries


def compile_workspace_plan(
    workspace_id: str,
    *,
    apps: Iterable[dict[str, Any]],
    management: Any = None,
    policy_revision: int = 0,
    warnings: Iterable[str] = (),
) -> RoutePlan:
    """由应用授权数据编译工作区清单。

    ``apps`` 每项字段：``instance_id``、``instance_identity``、``policy_revision``、
    ``route_version``、``host_port``、可选 ``alias``、``private``（lan/tailscale）、
    ``private_routes``（逐入口绑定，含 listenHost/listenPort/protocol/tls/tls_names/
    allowed_sources/tls_names）、可选 ``private_bind``（兼容旧调用）、
    ``local_static``（统一清单的本机静态文件服务）、``public``。
    """
    plan_warnings = list(warnings)
    entries: list[RouteEntry] = _management_entries(workspace_id, management, plan_warnings)
    for app in sorted(apps, key=lambda item: str(item.get("instance_id", ""))):
        instance_id = str(app.get("instance_id") or "")
        if not instance_id:
            continue
        host_port = int(app.get("host_port") or 0)
        revision = app.get("policy_revision", 0)
        version = app.get("route_version", 0)
        local_static = app.get("local_static")
        if local_static and host_port > 0:
            root = str(local_static.get("root") or "")
            if root:
                raw_local_alias = str(app.get("alias") or "").strip().strip("/")
                local_prefixes: tuple[str, ...] = ()
                if raw_local_alias:
                    try:
                        local_prefixes = (_normalize_alias(raw_local_alias),)
                    except Exception:  # noqa: BLE001 — 非法别名不写入 strip_prefix
                        local_prefixes = ()
                entries.append(
                    RouteEntry(
                        entry_id=f"local:{instance_id}",
                        workspace_id=workspace_id,
                        scope="local",
                        access_mode="local",
                        address_family=str(local_static.get("addressFamily") or "ipv4"),
                        listen_host=str(local_static.get("listenHost") or "127.0.0.1"),
                        listen_port=int(local_static.get("listenPort") or host_port),
                        protocol=str(local_static.get("protocol") or "http"),
                        upstream_port=None,
                        instance_id=instance_id,
                        instance_identity=app.get("instance_identity"),
                        policy_revision=revision,
                        route_version=version,
                        hosts=tuple(local_static.get("hosts") or ()),
                        tls=str(local_static.get("tls") or "off"),
                        tls_names=tuple(local_static.get("tls_names") or ()),
                        source="instance.local.static",
                        serve="static",
                        root=root,
                        spa_fallback=bool(local_static.get("spa_fallback", False)),
                        precompressed=bool(local_static.get("precompressed", False)),
                        local_alias_prefixes=local_prefixes,
                    )
                )
        identity = app.get("instance_identity")
        if not instance_id or not identity:
            continue
        if host_port <= 0:
            continue
        alias = app.get("alias")
        private_routes = app.get("private_routes")
        if private_routes is None:
            private = [item for item in (app.get("private") or []) if item in ("lan", "tailscale")]
            gateway_bind = app.get("private_bind") or {}
            private_routes = [{**gateway_bind, "scope": scope} for scope in private]
        for binding in private_routes or []:
            scope = str(binding.get("scope") or "")
            if scope not in ("lan", "tailscale"):
                continue
            listen_host = str(binding.get("listenHost") or "")
            listen_port = int(binding.get("listenPort") or 0)
            if not listen_host or listen_port <= 0:
                raise RouteConflictError(f"私网 {scope} 入口缺少监听地址/端口")
            family = binding.get("addressFamily") or (
                "ipv6" if ":" in listen_host else "ipv4"
            )
            allowed_sources = tuple(binding.get("allowed_sources") or ())
            route_alias = binding.get("alias", alias)
            aliases = (str(route_alias),) if route_alias else ()
            entries.append(
                RouteEntry(
                    entry_id=(
                        "private:"
                        f"{scope}:{instance_id}:{family}:{listen_host}:{listen_port}:"
                        f"{route_alias if route_alias else 'entry'}"
                    ),
                    workspace_id=workspace_id,
                    scope="private",
                    access_mode=scope,
                    address_family=str(family),
                    listen_host=listen_host,
                    listen_port=listen_port,
                    protocol=str(binding.get("protocol") or "http"),
                    upstream_host=str(binding.get("upstreamHost") or "127.0.0.1"),
                    upstream_port=host_port,
                    instance_id=instance_id,
                    instance_identity=str(identity),
                    policy_revision=revision,
                    route_version=version,
                    aliases=aliases,
                    hosts=tuple(binding.get("hosts") or ()),
                    tls=str(binding.get("tls") or "off"),
                    tls_names=tuple(binding.get("tls_names") or ()),
                    allowed_sources=allowed_sources,
                    source=f"instance.private.{scope}",
                )
            )
        public = app.get("public")
        if public:
            mode = public.get("mode")
            family, listen_host, listen_port = validate_listen_target(
                str(mode),
                str(public.get("listenHost") or public.get("listen_host") or ""),
                public.get("listenPort", public.get("listen_port", 0)),
                public.get("addressFamily") or public.get("address_family"),
            )
            entries.append(
                RouteEntry(
                    entry_id=f"public:{instance_id}",
                    workspace_id=workspace_id,
                    scope="public",
                    access_mode=str(mode),
                    address_family=family,
                    listen_host=listen_host,
                    listen_port=listen_port,
                    protocol=str(public.get("protocol") or "http"),
                    upstream_host=str(public.get("upstreamHost") or "127.0.0.1"),
                    upstream_port=host_port,
                    instance_id=instance_id,
                    instance_identity=str(identity),
                    policy_revision=revision,
                    route_version=version,
                    aliases=tuple(public.get("aliases") or ()),
                    hosts=tuple(public.get("hosts") or ()),
                    source="instance.public",
                )
            )
    plan = RoutePlan(
        workspace_id=workspace_id,
        routes=tuple(sorted(entries, key=RouteEntry.route_key)),
        policy_revision=policy_revision,
        warnings=tuple(plan_warnings),
    )
    validate_route_plan(plan)
    return plan


# ---- 渲染 -------------------------------------------------------------------


def _quote(value: str) -> str:
    return "`" + value.replace("`", "") + "`"


def render_alias_rules(
    alias: str,
    upstream_port: int,
    upstream_host: str = "127.0.0.1",
    *,
    instance_id: str | None = None,
    instance_identity: str | None = None,
    route_identity: str | None = None,
) -> str:
    """复用前缀语义渲染单别名的 Caddy 规则（不引入全局 assets/SPA 兜底）。"""
    validate_path_alias(alias)
    _validate_upstream(upstream_host, upstream_port, entry_id=alias)
    identity_lines = _render_identity_directives(
        instance_id=instance_id, instance_identity=instance_identity
    )
    if route_identity:
        identity_lines.append(f"header >X-LWA-Route-Marker {route_identity}")
    identity = "".join(f"\t{line}\n" for line in identity_lines)
    return (
        f"handle_path /{alias}/* {{\n"
        f"{identity}"
        f"\treverse_proxy {upstream_host}:{upstream_port} {{\n"
        f"\t\theader_up X-Real-IP {{remote_host}}\n"
        f"\t}}\n"
        f"}}\n"
        f"handle /{alias} {{\n"
        f"\tredir * /{alias}/ permanent\n"
        f"}}\n"
    )


def _render_identity_directives(
    *, instance_id: str | None, instance_identity: str | None
) -> list[str]:
    lines: list[str] = []
    if instance_id:
        lines.append(f"vars lwa_instance_id {_quote(str(instance_id))}")
    if instance_identity:
        lines.append(f"vars lwa_instance_identity {_quote(str(instance_identity))}")
    return lines


def _entry_addresses(
    entry: RouteEntry, *, shared_subjects: Iterable[str] = ()
) -> list[str]:
    port = int(entry.listen_port)
    host = format_http_host(entry.listen_host)
    hostless = f"{entry.protocol}://:{port}"

    def _add(target: list[str], address: str) -> None:
        if address not in target:
            target.append(address)

    def _host_address(value: str) -> str:
        raw = str(value or "").strip().strip("[]")
        return f"{entry.protocol}://{format_http_host(raw)}:{port}"

    def _add_https_subjects(
        target: list[str], candidates: Iterable[str]
    ) -> None:
        for candidate in candidates:
            raw = str(candidate or "").strip().strip("[]")
            if raw and _is_host_or_ip(raw):
                _add(target, _host_address(raw))

    # management 始终使用无主机名站点并在站点内限制 Host/来源；local/private/public
    # 无显式 Host 时也接收任意 Host（由 bind 收敛监听地址）。public 即使配置了
    # 显式 hosts 也保留无主机名站点，由站点内 Host 匹配器兜底返回 404，避免未匹配
    # Host 落到 Caddy 空 200。
    hostless_block = (
        entry.scope == "management"
        or (
            entry.scope in ("local", "private", "public")
            and (not entry.hosts or entry.scope == "public")
        )
    )
    if hostless_block:
        addresses: list[str] = []
        if entry.protocol == "https":
            # 同一端口/多地址的无主机名 HTTPS 站点若各自只写自己的地址，caddy adapt
            # 会只保留最后一个站点的 internal subjects，导致前面 IP 走公网 ACME。
            # 每个无主机名 HTTPS 站点都显式包含全清单 HTTPS 主体，确保 TLS 策略完整。
            _add_https_subjects(
                addresses,
                (entry.listen_host, *entry.hosts, *entry.tls_names, *shared_subjects),
            )
        _add(addresses, hostless)
        return addresses

    addresses = [f"{entry.protocol}://{host}:{port}"]
    for name in entry.hosts:
        if not _is_host_or_ip(name):
            continue
        _add(addresses, _host_address(str(name)))
    return addresses


def _plan_https_subjects(plan: RoutePlan) -> tuple[str, ...]:
    """清单中所有 HTTPS 路由需要内部证书覆盖的监听地址/Host/TLS 名称。"""
    subjects: list[str] = []
    seen: set[str] = set()

    def _add(value: Any) -> None:
        raw = str(value or "").strip().strip("[]")
        if not raw or not _is_host_or_ip(raw):
            return
        key = raw.lower()
        if key in seen:
            return
        seen.add(key)
        subjects.append(raw)

    for route in plan.routes:
        if route.protocol != "https":
            continue
        _add(route.listen_host)
        for name in route.hosts:
            _add(name)
        for name in route.tls_names:
            _add(name)
    return tuple(subjects)


def _indent_lines(lines: Iterable[str], level: int = 1) -> list[str]:
    prefix = "\t" * level
    out: list[str] = []
    for line in lines:
        out.append(prefix + line if line else line)
    return out


def _split_caddy_blocks(text: str) -> list[list[str]]:
    """按顶层空行/块括号切分 Caddy 片段块，便于嵌套缩进。"""
    blocks: list[list[str]] = []
    current: list[str] = []
    depth = 0
    for raw in text.splitlines():
        current.append(raw)
        depth += raw.count("{") - raw.count("}")
        if depth <= 0 and raw.strip() == "}":
            blocks.append(current)
            current = []
            depth = 0
    if current:
        blocks.append(current)
    return blocks


def _rate_limit_settings(config: Any) -> tuple[bool, int, int]:
    rl = getattr(config, "staticRateLimit", None)
    if rl is None:
        return False, 3, 6
    if isinstance(rl, dict):
        enabled = bool(rl.get("enabled"))
        rps = rl.get("rps", 3)
        burst = rl.get("burst", 6)
    else:
        enabled = bool(getattr(rl, "enabled", False))
        rps = getattr(rl, "rps", 3)
        burst = getattr(rl, "burst", 6)
    try:
        rps_i = max(1, int(rps))
    except (TypeError, ValueError):
        rps_i = 3
    try:
        burst_i = max(1, int(burst))
    except (TypeError, ValueError):
        burst_i = 6
    return enabled, rps_i, burst_i


def _caddy_rate_limit_available() -> bool:
    global _RATE_LIMIT_AVAILABLE
    if _RATE_LIMIT_AVAILABLE is not None:
        return _RATE_LIMIT_AVAILABLE
    with _RATE_LIMIT_PROBE_LOCK:
        if _RATE_LIMIT_AVAILABLE is not None:
            return _RATE_LIMIT_AVAILABLE
        try:
            result = subprocess.run(
                ["caddy", "list-modules"],
                capture_output=True,
                timeout=10,
            )
            available = result.returncode == 0 and "http.handlers.rate_limit" in (
                result.stdout.decode("utf-8", "replace")
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            available = False
        _RATE_LIMIT_AVAILABLE = available
        return available


def _rate_limit_lines(
    config: Any,
    site_key: str,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    enabled, rps, burst = _rate_limit_settings(config)
    if not enabled:
        return []
    if str(getattr(config, "staticGateway", "caddy")) != "caddy":
        return []
    supported = (
        bool(rate_limit_supported)
        if rate_limit_supported is not None
        else _caddy_rate_limit_available()
    )
    if not supported:
        log.warning(
            "staticRateLimit 已启用，但 Caddy 不含 http.handlers.rate_limit "
            "模块；可见范围路由保持可访问，限流未生效"
        )
        return []
    zone = "lwa_" + re.sub(r"[^A-Za-z0-9_]", "_", site_key)
    window_s = burst / rps
    if window_s >= 1 and abs(window_s - round(window_s)) < 1e-9:
        window_str = f"{round(window_s)}s"
    else:
        window_str = f"{max(1, round(window_s * 1000))}ms"
    return [
        "\trate_limit {",
        f"\t\tzone {zone} {{",
        "\t\t\tkey {remote_host}",
        f"\t\t\tevents {burst}",
        f"\t\t\twindow {window_str}",
        "\t\t}",
        "\t}",
    ]


def _polish_directives() -> list[str]:
    """公网/私网等代理路由的请求体上限与基础安全响应头。"""
    lines = [
        "\trequest_body {",
        f"\t\tmax_size {_REQUEST_BODY_LIMIT}",
        "\t}",
        "\theader {",
    ]
    lines.extend(_SECURITY_HEADER_LINES)
    lines.append("\t}")
    return lines


def _render_static_directives(
    entry: RouteEntry,
    *,
    rate_limit_block: Iterable[str] = (),
) -> list[str]:
    lines = [f"\troot * {_quote(str(entry.root or ''))}"]
    lines.extend(
        f"\t{line}"
        for line in _render_identity_directives(
            instance_id=entry.instance_id, instance_identity=entry.instance_identity
        )
    )
    for index, prefix in enumerate(entry.local_alias_prefixes):
        clean = str(prefix).strip().strip("/")
        if not clean:
            continue
        # BUG-1647：仅在按路径段匹配 /<alias>/* 且原路径没有真实文件时才剥离，
        # 避免 /app.js 被 /app 误剥，以及经网关 handle_path 反代后二次剥离。
        digest = hashlib.sha1(
            f"{entry.entry_id}:{entry.instance_id}:{index}".encode("utf-8")
        ).hexdigest()[:10]
        matcher = f"@lwa_alias_strip_{digest}"
        lines.extend(
            [
                f"\t{matcher} {{",
                # BUG-1653：仅匹配精确 /<alias> 或 /<alias>/*，不误伤 /<alias>-other。
                f"\t\tpath /{clean} /{clean}/*",
                "\t\tnot file {path}",
                "\t}",
                f"\turi {matcher} strip_prefix /{clean}",
            ]
        )
    if entry.spa_fallback:
        lines.append("\ttry_files {path} /index.html")
    lines.extend(
        render_file_server_directives(precompressed=entry.precompressed).splitlines()
    )
    lines.append("\tencode gzip")
    lines.extend(rate_limit_block)
    header_lines = list(_SECURITY_HEADER_LINES)
    if entry.entry_id:
        header_lines.append(f"\t\t>X-LWA-Route-Marker {route_probe_identity(entry)}")
    lines.append("\theader {")
    lines.extend(header_lines)
    lines.append("\t}")
    return lines


def _render_group(
    entries: list[RouteEntry],
    access_log: Path | str | None,
    *,
    shared_subjects: Iterable[str] = (),
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    first = entries[0]
    lines: list[str] = []
    address_list: list[str] = []
    for entry in entries:
        for address in _entry_addresses(entry, shared_subjects=shared_subjects):
            if address not in address_list:
                address_list.append(address)
    addresses = ", ".join(address_list)
    lines.append(f"{addresses} {{")
    lines.append(f"\tbind {first.listen_host}")
    if first.protocol == "https":
        if first.tls == "internal":
            lines.append("\ttls internal")
        elif first.tls_names:
            lines.append("\ttls internal")
        else:
            raise RouteConflictError(f"HTTPS 路由 {first.entry_id} 缺少证书/信任链配置")
    if access_log is not None:
        lines.extend(render_access_log_block(_quote(str(access_log))).splitlines())
    if first.scope == "management":
        # M9：管理路由同步声明请求体上限，与 manager 应用层 JSON 预算一致。
        from local_webpage_access.request_limits import MANAGEMENT_CADDY_REQUEST_BODY_LIMIT

        lines.extend(
            [
                "\trequest_body {",
                f"\t\tmax_size {MANAGEMENT_CADDY_REQUEST_BODY_LIMIT}",
                "\t}",
            ]
        )

    static_entries = [entry for entry in entries if entry.serve == "static"]
    if static_entries:
        if len(entries) != 1:
            raise RouteConflictError("静态文件入口不得与代理入口共享监听")
        static_entry = static_entries[0]
        lines.extend(
            _render_static_directives(
                static_entry,
                rate_limit_block=_rate_limit_lines(
                    config,
                    f"{static_entry.instance_id}_{first.listen_port}",
                    rate_limit_supported,
                ),
            )
        )
        lines.append("}")
        return lines

    if first.scope != "management":
        lines.extend(_polish_directives())
        lines.extend(
            _rate_limit_lines(
                config,
                f"{first.instance_id}_{first.listen_port}",
                rate_limit_supported,
            )
        )

    # 统一来源许可：同一监听的私网/管理入口必须只在已授权来源网段内可达。
    allowed_sources: list[str] = []
    for entry in entries:
        entry_sources = _normalize_sources(entry.allowed_sources) if entry.allowed_sources else ()
        if entry.scope == "private" and not entry_sources:
            raise RouteConflictError(f"私网路由 {entry.entry_id} 缺少授权来源网段")
        if entry.scope == "management" and entry.access_mode != "local" and not entry_sources:
            raise RouteConflictError(f"远程管理路由 {entry.entry_id} 缺少来源许可网段")
        for network in entry_sources:
            if network not in allowed_sources:
                allowed_sources.append(network)
    distinct_source_sets = {tuple(entry.allowed_sources) for entry in entries}
    per_entry_sources = len(entries) > 1 and len(distinct_source_sets) > 1
    inner: list[list[str]] = []
    entry_blocks: list[tuple[RouteEntry, list[list[str]]]] = []

    if first.scope == "management":
        upstream_port = first.upstream_port
        if upstream_port is None:
            raise RouteConflictError(f"管理路由 {first.entry_id} 缺少上游端口")
        _validate_upstream("127.0.0.1", upstream_port, entry_id=first.entry_id)
        inner.append(
            [
                "handle {",
                f"\theader >X-LWA-Route-Marker {route_probe_identity(first)}",
                f"\treverse_proxy 127.0.0.1:{upstream_port}",
                "}",
            ]
        )
    else:
        alias_entries = sorted(
            [entry for entry in entries if entry.aliases],
            key=lambda item: (item.aliases, item.entry_id),
        )
        plain_entries = sorted(
            [entry for entry in entries if not entry.aliases],
            key=lambda item: item.entry_id,
        )
        for entry in alias_entries:
            if entry.upstream_port is None:
                raise RouteConflictError(f"路由 {entry.entry_id} 缺少上游端口")
            entry_rule_blocks: list[list[str]] = []
            for alias in entry.aliases:
                entry_rule_blocks.extend(
                    _split_caddy_blocks(
                        render_alias_rules(
                            alias,
                            entry.upstream_port,
                            entry.upstream_host,
                            instance_id=entry.instance_id,
                            instance_identity=entry.instance_identity,
                            route_identity=route_probe_identity(entry),
                        )
                    )
                )
            entry_blocks.append((entry, entry_rule_blocks))
            inner.extend(entry_rule_blocks)
        for entry in plain_entries:
            if entry.upstream_port is None:
                raise RouteConflictError(f"路由 {entry.entry_id} 缺少上游端口")
            proxy_block = ["handle {"]
            proxy_block.extend(
                f"\t{line}"
                for line in _render_identity_directives(
                    instance_id=entry.instance_id,
                    instance_identity=entry.instance_identity,
                )
            )
            proxy_block.extend(
                [
                    f"\theader >X-LWA-Route-Marker {route_probe_identity(entry)}",
                    f"\treverse_proxy {entry.upstream_host}:{entry.upstream_port}",
                    "}",
                ]
            )
            entry_blocks.append((entry, [proxy_block]))
            inner.append(proxy_block)
        # 未命中别名/兜底显式 404（有 no-alias handle 时其优先但保留安全默认）。
        inner.append(["handle {", "\trespond 404", "}"])

    management_hosts: list[str] = []
    if first.scope == "management":
        for entry in entries:
            raw_hosts = entry.hosts or entry.tls_names or (entry.listen_host,)
            for value in raw_hosts:
                raw = str(value or "").strip().strip("[]")
                if raw and _is_host_or_ip(raw):
                    if raw not in management_hosts:
                        management_hosts.append(raw)
        if not management_hosts:
            raw = str(first.listen_host or "").strip().strip("[]")
            if raw and _is_host_or_ip(raw):
                management_hosts.append(raw)

    public_hosts: list[str] = []
    if first.scope == "public":
        for entry in entries:
            for value in entry.hosts:
                raw = str(value or "").strip().strip("[]")
                if raw and _is_host_or_ip(raw):
                    if raw not in public_hosts:
                        public_hosts.append(raw)
    if public_hosts and not allowed_sources:
        # 显式 Host 的公网入口仍以无主机名站点兜底：仅匹配声明的 Host，其余显式 404。
        lines.append(f"\t@lwa_public_host host {' '.join(public_hosts)}")
        lines.append("\thandle @lwa_public_host {")
        for block in inner:
            lines.extend(_indent_lines(block, 2))
        lines.append("\t}")
        lines.append("\thandle {")
        lines.append("\t\trespond 404")
        lines.append("\t}")
        lines.append("}")
        return lines

    if allowed_sources and per_entry_sources and first.scope != "management":
        # 同一监听上不同实例的来源许可不同：按条目分别渲染来源+路径匹配器，
        # 不得把来源限制合并成并集而放宽单个实例的访问范围。
        for index, (entry, blocks) in enumerate(entry_blocks):
            conditions: list[tuple[str, str]] = []
            if entry.allowed_sources:
                conditions.append(("remote_ip", " ".join(entry.allowed_sources)))
            if entry.aliases:
                paths: list[str] = []
                for alias in entry.aliases:
                    paths.extend([f"/{alias}", f"/{alias}/*"])
                conditions.append(("path", " ".join(paths)))
            if not conditions:
                for block in blocks:
                    lines.extend(_indent_lines(block, 1))
                continue
            matcher = f"@lwa_src_{index}"
            lines.append(f"\t{matcher} {{")
            for key, value in conditions:
                lines.append(f"\t\t{key} {value}")
            lines.append("\t}")
            lines.append(f"\thandle {matcher} {{")
            for block in blocks:
                lines.extend(_indent_lines(block, 2))
            lines.append("\t}")
        lines.append("\thandle {")
        lines.append("\t\trespond 403")
        lines.append("\t}")
        lines.append("}")
        return lines

    if allowed_sources:
        if first.scope == "management" and first.excludes_self():
            # 单客户端 /32 等策略可能排除服务端自身。仅透传带单次凭据的
            # 本机健康请求，管理后端另行校验凭据；普通来源列表保持不变。
            lines.extend([
                "\t@lwa_self_health {",
                f"\t\tremote_ip {first.listen_host}",
                "\t\tmethod GET",
                "\t\tpath /api/health",
                '\t\theader Authorization "LwaProbe *"',
                "\t}",
                "\thandle @lwa_self_health {",
                f"\t\theader >X-LWA-Route-Marker {route_probe_identity(first)}",
                f"\t\treverse_proxy 127.0.0.1:{first.upstream_port}",
                "\t}",
            ])
        if management_hosts:
            # 同时限制 Host 与来源网段：任一不满足都落到下方显式 403，
            # 避免无主机名站点把未授权 Host 透传给管理后端。
            lines.append("\t@lwa_allowed {")
            lines.append(f"\t\thost {' '.join(management_hosts)}")
            lines.append(f"\t\tremote_ip {' '.join(allowed_sources)}")
            lines.append("\t}")
        else:
            lines.append(f"\t@lwa_allowed remote_ip {' '.join(allowed_sources)}")
        lines.append("\thandle @lwa_allowed {")
        for block in inner:
            # 嵌套 handle 需要缩进两级
            lines.extend(_indent_lines(block, 2))
        lines.append("\t}")
        lines.append("\thandle {")
        lines.append("\t\trespond 403")
        lines.append("\t}")
    elif management_hosts:
        lines.append(f"\t@lwa_host host {' '.join(management_hosts)}")
        lines.append("\thandle @lwa_host {")
        for block in inner:
            lines.extend(_indent_lines(block, 2))
        lines.append("\t}")
        lines.append("\thandle {")
        lines.append("\t\trespond 403")
        lines.append("\t}")
    else:
        for block in inner:
            lines.extend(_indent_lines(block, 1))
    lines.append("}")
    return lines


def render_scope_routes(
    plan: RoutePlan,
    scope: RouteScope,
    *,
    access_log: Path | str | None = None,
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    """只渲染指定作用域：本地/管理/私网/公网彼此隔离，不加载其他作用域条目。"""
    validate_route_plan(plan)
    if scope not in SCOPES:
        raise RouteConflictError(f"未知渲染作用域：{scope!r}")
    selected = plan.by_scope(scope)
    if scope == "management":
        if any(entry.aliases for entry in selected):
            raise RouteConflictError("管理入口不得包含应用别名")
    elif scope == "private":
        if any(entry.scope == "management" for entry in selected):
            raise RouteConflictError("私网入口不得包含管理路由")
    elif scope == "public":
        for entry in selected:
            if entry.scope == "management":
                raise RouteConflictError("公网入口不得包含管理路由")
            private_aliases = {alias for item in plan.by_scope("private") for alias in item.aliases}
            if private_aliases.intersection(entry.aliases):
                raise RouteConflictError("私有别名不得混入公开入口")
    shared_subjects = _plan_https_subjects(plan)
    groups: dict[tuple[Any, ...], list[RouteEntry]] = {}
    for entry in selected:
        # 同一实际地址/端口的条目必须合并为一个 site block（access_mode 不参与分组，
        # 否则 lan/tailscale 同地址会渲染成两个重复 site 触发 ambiguous site）。
        key = (
            entry.address_family,
            entry.listen_host,
            int(entry.listen_port),
            entry.protocol,
            entry.tls,
        )
        groups.setdefault(key, []).append(entry)
    lines: list[str] = []
    for key in sorted(groups, key=lambda item: str(item)):
        group = sorted(groups[key], key=lambda item: (item.aliases, item.entry_id))
        lines.extend(
            _render_group(
                group,
                access_log,
                shared_subjects=shared_subjects,
                config=config,
                rate_limit_supported=rate_limit_supported,
            )
        )
        lines.append("")
    return lines


def render_local_routes(
    plan: RoutePlan,
    *,
    access_log: Path | str | None = None,
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    return render_scope_routes(
        plan,
        "local",
        access_log=access_log,
        config=config,
        rate_limit_supported=rate_limit_supported,
    )


def render_management_routes(
    plan: RoutePlan,
    *,
    access_log: Path | str | None = None,
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    return render_scope_routes(
        plan,
        "management",
        access_log=access_log,
        config=config,
        rate_limit_supported=rate_limit_supported,
    )


def render_private_routes(
    plan: RoutePlan,
    *,
    access_log: Path | str | None = None,
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    return render_scope_routes(
        plan,
        "private",
        access_log=access_log,
        config=config,
        rate_limit_supported=rate_limit_supported,
    )


def render_public_routes(
    plan: RoutePlan,
    *,
    access_log: Path | str | None = None,
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> list[str]:
    return render_scope_routes(
        plan,
        "public",
        access_log=access_log,
        config=config,
        rate_limit_supported=rate_limit_supported,
    )


def render_plan_config(
    plan: RoutePlan,
    *,
    admin_port: int | None = None,
    access_log: Path | str | None = None,
    global_options: Iterable[str] = (),
    config: Any | None = None,
    rate_limit_supported: bool | None = None,
) -> str:
    """按清单渲染完整 Caddyfile；包含摘要注释供运行配置核实。"""
    validate_route_plan(plan)
    lines: list[str] = []
    options = list(dict.fromkeys(str(option).strip() for option in global_options if str(option).strip()))
    if any(route.protocol == "https" for route in plan.routes):
        for option in ("auto_https disable_redirects", "skip_install_trust"):
            if option not in options:
                options.append(option)
    if not any("log default" in option for option in options):
        options.append(render_global_log_options(indent=""))
    lines.append("{")
    if admin_port is not None:
        lines.append(f"\tadmin 127.0.0.1:{int(admin_port)}")
    for option in options:
        lines.extend(f"\t{option_line}" for option_line in option.splitlines())
    lines.append("}")
    lines.append("")
    lines.append(f"# {plan.digest_marker()}")
    for scope in SCOPES:
        scope_lines = render_scope_routes(
            plan,
            scope,
            access_log=access_log,
            config=config,
            rate_limit_supported=rate_limit_supported,
        )
        if scope_lines:
            lines.append(f"# ---- visibility scope: {scope} ----")
            lines.extend(scope_lines)
    return "\n".join(lines).rstrip() + "\n"


def write_route_manifest(workspace: Any, plan: RoutePlan) -> Path:
    """把确定性清单落盘到工作区（原子写）；仅供核对/取证，不作为运行编译真源。"""
    root = getattr(workspace, "root", workspace)
    path = Path(root) / "static-gateway" / "visibility-routes.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(plan.to_dict(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    tmp.replace(path)
    return path


def load_route_manifest(workspace: Any) -> RoutePlan | None:
    root = getattr(workspace, "root", workspace)
    path = Path(root) / "static-gateway" / "visibility-routes.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    plan = RoutePlan.from_dict(payload)
    validate_route_plan(plan)
    return plan


def _lan_route_addresses(
    networks: list[str],
    lan_evidence: Iterable[Any] | None,
    *,
    selected_address: str | None = None,
) -> list[str]:
    from local_webpage_access import visibility_sources

    if lan_evidence is None:
        from local_webpage_access.lan_network import lan_candidates

        candidates = lan_candidates() or []
    else:
        candidates = list(lan_evidence)
    info = visibility_sources.source_interfaces_for_networks(networks, candidates)
    availability = str(info.get("availability") or "unavailable")
    if availability == "partial":
        uncovered = list(info.get("uncoveredAuthorizedNetworks") or [])
        raise RouteConflictError(
            "LAN 授权网段仅部分取得本机接口证据，未覆盖："
            + ", ".join(uncovered)
        )
    addresses: list[str] = []
    for item in sorted(
        info.get("matchingInterfaces") or [],
        key=lambda entry: (str(entry.get("interface", "")), str(entry.get("address", ""))),
    ):
        addr = str(item.get("address") or "")
        if not addr:
            continue
        try:
            ipaddress.ip_address(addr)
        except ValueError:
            continue
        if addr not in addresses:
            addresses.append(addr)
    if selected_address:
        selected = str(selected_address).strip().strip("[]")
        addresses = [addr for addr in addresses if addr == selected]
    if len(addresses) > 1:
        raise RouteConflictError(
            "多个网卡/地址同时匹配已授权 LAN；请设置 lanIpStrategy=manual 和 manualLanIp 明确选择"
        )
    return addresses


def _tailscale_route_state(
    tailscale_snapshot: dict[str, Any] | None,
) -> tuple[bool, list[str], str | None]:
    from local_webpage_access import tailscale_network, visibility_sources

    snapshot = (
        tailscale_snapshot
        if tailscale_snapshot is not None
        else tailscale_network.cached_tls_snapshot()
    )
    decision = visibility_sources.tailscale_path_evidence(
        snapshot,
        runtime_path=(snapshot or {}).get("runtimePath"),
        user_space=bool((snapshot or {}).get("userSpace")),
    )
    if not decision.allowed:
        return False, [], decision.reason
    addresses: list[str] = []
    for candidate in (
        (snapshot or {}).get("selectedIp"),
        (snapshot or {}).get("ipv4"),
        (snapshot or {}).get("ipv6"),
    ):
        if not candidate:
            continue
        raw = str(candidate).strip().strip("[]")
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            continue
        if raw not in addresses:
            addresses.append(raw)
    if not addresses:
        return False, [], "Tailscale 已核实路径缺少本机地址"
    return True, addresses, None


_PRIVATE_PORT_META_KEY = "visibility_private_gateway_ports"
# 私网专口用途：主入口（内部 HTTPS 或存量 TLS off 原生明文主入口）与
# 额外 HTTP 分享专口。专口键、写入去重、旧键搜索和释放都必须按用途隔离，
# 新增 HTTP 分享不得覆盖/释放旧主入口映射（P02.02、A10）。
PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS = "primary_https"
PRIVATE_PORT_PURPOSE_PRIMARY_HTTP = "primary_http"
PRIVATE_PORT_PURPOSE_SHARE_HTTP = "share_http"
_PRIVATE_PORT_PRIMARY_PURPOSES = frozenset(
    {PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS, PRIVATE_PORT_PURPOSE_PRIMARY_HTTP}
)
_PRIVATE_PORT_PURPOSES = frozenset(
    {*_PRIVATE_PORT_PRIMARY_PURPOSES, PRIVATE_PORT_PURPOSE_SHARE_HTTP}
)


def _private_port_family(listen_host: str) -> str:
    raw = str(listen_host or "").strip().strip("[]")
    return "ipv6" if ":" in raw else "ipv4"


def _private_mapping_family(item: dict[str, Any]) -> str:
    family = str(item.get("address_family") or "").strip().lower()
    if family in ("ipv4", "ipv6"):
        return family
    return _private_port_family(str(item.get("listen_host") or ""))


def _private_port_key(
    instance_id: str,
    scope: str,
    listen_host: str,
    purpose: str = PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
) -> str:
    # 端口绑定实例身份、接入范围、地址族与用途，DHCP/换网不得改变端口；
    # 双栈 IPv4/IPv6 分别持久映射；主入口与额外 HTTP 分享专口互不覆盖。
    if purpose not in _PRIVATE_PORT_PURPOSES:
        raise RouteConflictError(f"未知私网专口用途：{purpose!r}")
    return f"{instance_id}:{scope}:{_private_port_family(listen_host)}:{purpose}"


def _private_entry_purpose(key: str, item: dict[str, Any]) -> str:
    """读取映射项用途；无用途旧键返回空串（只能由已核实的原主入口认领）。"""
    raw = str(item.get("purpose") or "").strip()
    if raw in _PRIVATE_PORT_PURPOSES:
        return raw
    tail = str(key).rsplit(":", 1)[-1]
    if tail in _PRIVATE_PORT_PURPOSES and str(key).count(":") >= 3:
        return tail
    return ""


def _load_private_gateway_ports(registry: Any) -> dict[str, dict[str, Any]]:
    row = registry._fetchone(
        "SELECT value FROM workspace_meta WHERE key = ?", (_PRIVATE_PORT_META_KEY,)
    )
    if row is None:
        return {}
    try:
        raw = json.loads(row["value"] if not isinstance(row, dict) else row.get("value") or "{}")
    except (ValueError, TypeError, KeyError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for key, value in raw.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            item: dict[str, Any] | None = {"port": value}
        elif isinstance(value, dict):
            item = dict(value)
        else:
            item = None
        if item is None:
            continue
        port = item.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            continue
        out[key] = item
    return out


def _save_private_gateway_ports(registry: Any, mapping: dict[str, dict[str, Any]]) -> None:
    with registry.txn() as tx:
        saved = tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            (_PRIVATE_PORT_META_KEY, json.dumps(mapping, ensure_ascii=False, sort_keys=True)),
        )
        if saved.rowcount != 1:
            raise RegistryError("私网端口映射未写入，已中止端口分配")


def _store_private_gateway_port(
    registry: Any,
    mapping: dict[str, dict[str, Any]],
    key: str,
    entry: dict[str, Any],
) -> None:
    entry_family = str(entry.get("address_family") or _private_mapping_family(entry))
    entry_purpose = str(entry.get("purpose") or "").strip()
    if entry_purpose not in _PRIVATE_PORT_PURPOSES:
        entry_purpose = _private_entry_purpose(key, entry)
    for old_key in list(mapping):
        item = mapping[old_key]
        old_purpose = _private_entry_purpose(old_key, item)
        if (
            old_key != key
            and str(item.get("instance_id") or "") == str(entry.get("instance_id") or "")
            and str(item.get("scope") or "") == str(entry.get("scope") or "")
            and _private_mapping_family(item) == entry_family
            and (
                old_purpose == entry_purpose
                # 无用途旧键只允许主入口在收敛到带用途新键时替换；
                # 额外 HTTP 分享永不认领/删除无用途旧键。
                or (old_purpose == "" and entry_purpose in _PRIVATE_PORT_PRIMARY_PURPOSES)
            )
        ):
            mapping.pop(old_key)
    mapping[key] = entry
    _save_private_gateway_ports(registry, mapping)


def _reserve_private_gateway_port(
    registry: Any,
    host_tx: sqlite3.Connection,
    *,
    instance_id: str,
    instance_identity: str,
    scope: str,
    listen_host: str,
    port: int,
) -> None:
    """为私网专用端口写入持久资源保留（绑定稳定实例身份；释放仍需显式核实）。"""
    from local_webpage_access.visibility_store import get_instance_state, reserve_resource

    state = get_instance_state(registry, instance_id)
    workspace_id = (state or {}).get("workspace_id")
    family = "ipv6" if ":" in listen_host else "ipv4"
    canonical_host = str(listen_host).strip().strip("[]")
    if workspace_id:
        # 同一活跃私网资源换网只是重定向监听地址，不新增/释放端口保留。
        with registry.txn() as tx:
            tx.execute(
                "UPDATE visibility_reservations SET address_family = ?, listen_host = ? "
                "WHERE port = ? AND instance_id = ? AND instance_identity = ? "
                "AND purpose = 'private_dedicated' AND state = 'reserved'",
                (family, canonical_host, int(port), instance_id, instance_identity),
            )
        host_tx.execute(
            "UPDATE host_visibility_reservations SET address_family = ?, listen_host = ? "
            "WHERE port = ? AND workspace_id = ? AND instance_id = ? "
            "AND instance_identity = ? AND purpose = 'private_dedicated' AND state = 'reserved'",
            (
                family,
                canonical_host,
                int(port),
                workspace_id,
                instance_id,
                instance_identity,
            ),
        )
    reserve_resource(
        registry,
        port=int(port),
        address_family=family,
        listen_host=canonical_host,
        instance_id=instance_id,
        instance_identity=instance_identity,
        purpose="private_dedicated",
        reason=f"active private {scope} dedicated gateway port ({instance_identity[:12]})",
        workspace_id=workspace_id,
        _host_tx=host_tx,
    )


def _private_gateway_port_in_use(port: int, listen_host: str) -> bool:
    if ":" not in listen_host:
        return is_port_in_use(port)
    try:
        return is_port_in_use(port, host=listen_host)
    except TypeError:
        # 兼容旧的单参数测试替身；IPv6 生产实现仍按目标地址探测。
        return is_port_in_use(port)


def _allocate_private_gateway_port(
    registry: Any,
    config: Any,
    instance_id: str,
    scope: str,
    *,
    listen_host: str,
    forbidden: set[int],
    instance_identity: str = "",
    purpose: str | None = None,
    persist: bool = True,
    confirmed_port: int | None = None,
) -> int:
    """为无别名私网根路径入口分配持久、稳定且不与实例端口池冲突的独立端口。

    * workspace_meta 持久记录端口、用途及其所属实例身份；实例删除/重建（身份
      变化）或网卡变化不会把旧端口静默转给新身份；
    * 主入口与额外 HTTP 分享专口按用途使用不同键与保留记录，写入/释放互不覆盖；
    * 无用途旧键只供已核实的原主入口（含存量 TLS off 原生主入口）复用，新增
      HTTP 分享永不认领；
    * workspace ``ports`` 与 ``visibility_reservations``/主机账本同时保留，
      使 PortAllocator、公网发布与其他工作区都不会复用；
    * 新选端口检查 OS 占用（独占 bind 语义，含只 bind 未 listen 的占用）。
    """
    from local_webpage_access.config import tls_enabled

    if purpose is None:
        purpose = (
            PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS
            if tls_enabled(config)
            else PRIVATE_PORT_PURPOSE_PRIMARY_HTTP
        )
    if purpose not in _PRIVATE_PORT_PURPOSES:
        raise RouteConflictError(f"未知私网专口用途：{purpose!r}")
    raw_host = str(listen_host or "").strip().strip("[]")
    if raw_host in ("", "*", "0.0.0.0", "::"):
        raise RouteConflictError(f"私网专口绑定地址不得为通配或空：{listen_host!r}")
    pool = getattr(config, "portPool", None)
    start = int(getattr(pool, "start", 22000))
    end = int(getattr(pool, "end", 22050))
    if end < start:
        raise RouteConflictError("端口池范围非法，无法分配私网受限端口")
    from local_webpage_access.visibility_policy import VisibilityConflictError
    from local_webpage_access.visibility_store import _host_connect, reserved_ports

    busy = forbidden.union(registry.allocated_ports(), reserved_ports(registry))
    mapping = _load_private_gateway_ports(registry)
    key = _private_port_key(instance_id, scope, listen_host, purpose)
    family = _private_port_family(listen_host)
    existing_entry = mapping.get(key)
    if existing_entry is None and purpose in _PRIVATE_PORT_PRIMARY_PURPOSES:
        # 兼容无用途旧 key（instance:scope 或 instance:scope:listen_host）：
        # 仅匹配同一实例身份、范围与地址族的记录；新增 HTTP 分享永不认领。
        legacy = [
            (old_key, item)
            for old_key, item in mapping.items()
            if _private_entry_purpose(old_key, item) == ""
            and str(item.get("instance_id") or "") == instance_id
            and str(item.get("scope") or "") == scope
            and _private_mapping_family(item) == family
            and (
                not instance_identity
                or not item.get("instance_identity")
                or str(item.get("instance_identity")) == instance_identity
            )
        ]
        legacy.sort(key=lambda pair: pair[0])
        if legacy:
            existing_entry = legacy[0][1]
    existing: int | None = None
    if isinstance(existing_entry, dict):
        port_val = existing_entry.get("port")
        if isinstance(port_val, int) and not isinstance(port_val, bool):
            existing = port_val
        stored_instance = str(existing_entry.get("instance_id") or "")
        stored_identity = str(existing_entry.get("instance_identity") or "")
        if stored_instance and stored_instance != instance_id:
            existing = None
        if stored_identity and instance_identity and stored_identity != instance_identity:
            # 同 ID 重建产生新身份：拒绝复用旧身份端口，重新分配并保留旧端口。
            existing = None

    def claim(port: int) -> bool:
        # Registry 的嵌套事务共享连接。先把 ports 与映射写入同一事务，再登记
        # 主机保留；映射写入失败不会触及主机账本，也不能被当成端口占用重试。
        with contextlib.ExitStack() as host_stack, registry.txn():
            if not registry.allocate_port(instance_id, port):
                return False
            current = _load_private_gateway_ports(registry)
            if current.get(key) != mapping.get(key):
                raise RouteConflictError("私网端口映射已发生变化，请重新编译路由")
            _store_private_gateway_port(
                registry,
                current,
                key,
                {
                    "port": port,
                    "instance_id": instance_id,
                    "instance_identity": instance_identity or None,
                    "scope": scope,
                    "address_family": family,
                    "listen_host": str(listen_host).strip("[]"),
                    "purpose": purpose,
                },
            )
            # 按工作区、主机的固定顺序加锁，主机事务最后提交。工作区提交
            # 失败时两边均回滚；主机提交失败时重试沿用已持久化的本地端口。
            host_tx = host_stack.enter_context(contextlib.closing(_host_connect()))
            host_stack.enter_context(host_tx)
            host_tx.execute("BEGIN IMMEDIATE")
            _reserve_private_gateway_port(
                registry,
                host_tx,
                instance_id=instance_id,
                instance_identity=instance_identity,
                scope=scope,
                listen_host=listen_host,
                port=port,
            )
        return True

    existing_reusable = (
        existing is not None
        and start <= existing <= end
        and existing not in forbidden
        and registry.port_owner(existing) in (None, instance_id)
    )

    if confirmed_port is not None:
        # 提交只能认领已确认号码。有效已有映射允许网关自身占用；
        # 若旧映射不存在或已失效（越界/禁口/被其他实例占用），允许认领预览改选的新专口。
        reusable = existing_reusable and existing == confirmed_port
        if (
            start <= confirmed_port <= end
            and confirmed_port not in forbidden
            and (
                reusable
                or (
                    not existing_reusable
                    and confirmed_port not in busy
                    and not _private_gateway_port_in_use(confirmed_port, listen_host)
                )
            )
        ):
            try:
                if not persist or claim(confirmed_port):
                    return confirmed_port
            except VisibilityConflictError as exc:
                raise ShareCandidateChanged("HTTP 分享专口被占用，请重新预览") from exc
        raise ShareCandidateChanged("HTTP 分享专口已变化，请重新预览")

    if existing_reusable:
        assert existing is not None
        if not persist:
            return existing
        if claim(existing):
            return existing

    digest = hashlib.sha256(key.encode("utf-8")).digest()
    size = end - start + 1
    offset = int.from_bytes(digest[:4], "big") % size
    for step in range(size):
        port = start + ((offset + step) % size)
        if port in busy or _private_gateway_port_in_use(port, listen_host):
            continue
        if not persist:
            return port
        try:
            if claim(port):
                return port
        except VisibilityConflictError:
            # 新候选与主机其他工作区冲突时，本地占用与映射已一起回滚。
            continue
    raise RouteConflictError("端口池已耗尽，无法为无别名私网入口分配受限网关端口")


def release_private_gateway_port(
    registry: Any,
    *,
    instance_id: str,
    instance_identity: str,
    scope: str,
    listen_host: str,
    purpose: str,
    verified_clear: bool,
    confirmed_by: str | None,
    release_reason: str,
    listener_check: Any = None,
) -> dict[str, Any]:
    """按用途核实并释放单个私网专口（映射 + 两级保留 + 实例端口登记）。

    只删除实例身份、范围、地址族与用途全部匹配的记录；关闭 HTTP 分享专口
    不会释放 HTTPS 主入口、其他范围/地址族或其他工作区保留。无法证明对应
    监听已关闭时保留占用并抛出错误。
    """
    if purpose not in _PRIVATE_PORT_PURPOSES:
        raise RouteConflictError(f"未知私网专口用途：{purpose!r}")
    if not verified_clear:
        raise RouteConflictError("旧监听尚未核实清除，不能释放私网专口")
    if not confirmed_by or not str(confirmed_by).strip():
        raise RouteConflictError("释放私网专口必须记录确认人")
    if not release_reason or not str(release_reason).strip():
        raise RouteConflictError("释放私网专口必须记录原因")
    family = _private_port_family(listen_host)
    canonical_host = str(listen_host).strip().strip("[]")
    key = _private_port_key(instance_id, scope, canonical_host, purpose)
    mapping = _load_private_gateway_ports(registry)
    entry = mapping.get(key)
    if entry is None:
        raise RouteConflictError("私网专口映射不存在或用途不匹配")
    if (
        str(entry.get("instance_id") or "") != instance_id
        or str(entry.get("scope") or "") != scope
        or _private_mapping_family(entry) != family
        or _private_entry_purpose(key, entry) != purpose
    ):
        raise RouteConflictError("私网专口映射归属不匹配")
    stored_identity = str(entry.get("instance_identity") or "")
    if stored_identity and instance_identity and stored_identity != instance_identity:
        raise RouteConflictError("私网专口属于旧实例身份，拒绝释放")
    port = int(entry.get("port") or 0)
    if port <= 0:
        raise RouteConflictError("私网专口映射端口无效")
    # 实际绑定地址以映射内持久化的 listen_host 为准（映射键只含地址族，调用方
    # 传入同族另一 IP 时不得据此判定监听已关闭或清理保留）。
    stored_host = str(entry.get("listen_host") or "").strip().strip("[]")
    bound_host = stored_host or canonical_host
    probe_hosts = [bound_host]
    if canonical_host != bound_host:
        probe_hosts.append(canonical_host)
    if callable(listener_check):
        check_fn = listener_check
    else:
        from local_webpage_access.visibility_apply import listener_socket_state

        check_fn = listener_socket_state
    for probe_host in probe_hosts:
        socket_state = str(check_fn(probe_host, port))
        if socket_state != "closed":
            raise RouteConflictError(
                f"端口 {probe_host}:{port} 仍未核实关闭（探测结果：{socket_state}），保留占用"
            )
    canonical_host = bound_host

    from local_webpage_access.visibility_store import get_instance_state

    state = get_instance_state(registry, instance_id) or {}
    _drop_private_port_mapping(
        registry,
        key,
        entry,
        port=port,
        family=family,
        listen_host=canonical_host,
        instance_id=instance_id,
        workspace_id=str(state.get("workspace_id") or "") or None,
        confirmed_by=str(confirmed_by),
        release_reason=release_reason,
    )
    return {
        "released": True,
        "port": port,
        "purpose": purpose,
        "scope": scope,
        "instance_id": instance_id,
        "address_family": family,
        "listen_host": canonical_host,
    }


def _drop_private_port_mapping(
    registry: Any,
    key: str,
    entry: dict[str, Any],
    *,
    port: int,
    family: str,
    listen_host: str,
    instance_id: str,
    workspace_id: str | None,
    confirmed_by: str,
    release_reason: str,
) -> None:
    """删除一条已核实关闭的专口映射及其两级保留与端口登记。"""
    from local_webpage_access.visibility_store import _host_connect, now_iso

    identity = str(entry.get("instance_identity") or "") or None
    now = now_iso()
    # 固定加锁顺序：先工作区注册表、后主机保留账本，与分配路径一致，避免跨
    # 工作区并发申请/释放时形成环路。
    with registry.txn() as tx:
        current = _load_private_gateway_ports(registry)
        if current.get(key) != entry:
            raise RouteConflictError("私网专口映射已发生变化，请重新核实")
        del current[key]
        _save_private_gateway_ports(registry, current)
        tx.execute(
            "UPDATE visibility_reservations SET state = 'released', released_at = ?, "
            "release_confirmed_by = ?, release_reason = ? "
            "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = '' "
            "AND instance_id = ? AND instance_identity IS ? AND purpose = 'private_dedicated' "
            "AND state = 'reserved'",
            (now, confirmed_by, release_reason, port, family, listen_host, instance_id, identity),
        )
        tx.execute(
            "DELETE FROM ports WHERE port = ? AND instance_id = ?",
            (port, instance_id),
        )
        with contextlib.closing(_host_connect()) as hconn, hconn:
            hconn.execute("BEGIN IMMEDIATE")
            if workspace_id:
                hconn.execute(
                    "UPDATE host_visibility_reservations SET state = 'released', released_at = ?, "
                    "release_confirmed_by = ?, release_reason = ? "
                    "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = '' "
                    "AND workspace_id = ? AND instance_id = ? AND instance_identity IS ? "
                    "AND purpose = 'private_dedicated' AND state = 'reserved'",
                    (
                        now,
                        confirmed_by,
                        release_reason,
                        port,
                        family,
                        listen_host,
                        workspace_id,
                        instance_id,
                        identity,
                    ),
                )


def release_orphan_private_gateway_ports(
    registry: Any,
    *,
    port: int,
    confirmed_by: str | None,
    release_reason: str,
    listener_check: Any = None,
) -> list[dict[str, Any]]:
    """清理指定端口上属于已删除实例的残留专口映射。

    仅处理实例已不在 Registry 的映射；监听未核实关闭时保留占用并抛出错误。
    """
    if not confirmed_by or not str(confirmed_by).strip():
        raise RouteConflictError("释放私网专口必须记录确认人")
    if not release_reason or not str(release_reason).strip():
        raise RouteConflictError("释放私网专口必须记录原因")
    known = {str(row.get("id") or "") for row in registry.list_instances()}
    orphans = [
        (key, entry)
        for key, entry in _load_private_gateway_ports(registry).items()
        if int(entry.get("port") or 0) == port
        and str(entry.get("instance_id") or "")
        and str(entry.get("instance_id")) not in known
    ]
    if not orphans:
        raise RouteConflictError(f"端口 {port} 上没有已删除实例的残留专口映射")
    if callable(listener_check):
        check_fn = listener_check
    else:
        from local_webpage_access.visibility_apply import listener_socket_state

        check_fn = listener_socket_state
    hosts = [
        str(entry.get("listen_host") or "").strip().strip("[]") or "127.0.0.1"
        for _key, entry in orphans
    ]
    for host in hosts:
        socket_state = str(check_fn(host, port))
        if socket_state != "closed":
            raise RouteConflictError(
                f"端口 {host}:{port} 仍未核实关闭（探测结果：{socket_state}），保留占用"
            )
    workspace_id = str(registry.get_or_create_workspace_id() or "") or None
    released: list[dict[str, Any]] = []
    for (key, entry), host in zip(orphans, hosts):
        family = _private_mapping_family(entry)
        instance_id = str(entry.get("instance_id"))
        _drop_private_port_mapping(
            registry,
            key,
            entry,
            port=port,
            family=family,
            listen_host=host,
            instance_id=instance_id,
            workspace_id=workspace_id,
            confirmed_by=str(confirmed_by),
            release_reason=release_reason,
        )
        released.append(
            {"port": port, "instance_id": instance_id, "listen_host": host, "address_family": family}
        )
    return released


def _effective_outlet_enabled(workspace: Any, config: Any) -> bool:
    """以磁盘最新配置为准判定公网出口是否有效（兼容长驻适配器旧 config）。

    出口激活/停用都会写盘；长驻适配器可能仍持有旧的 config 对象（关闭时不能
    短路跳过磁盘读取，否则出口后来激活仍被静默忽略）。磁盘配置存在但损坏时
    fail-closed（视为关闭），避免旧授权复活。
    """
    visibility = getattr(config, "visibility", None)
    passed = bool(getattr(getattr(visibility, "outlet", None), "enabled", False))
    config_path = getattr(workspace, "config_path", None)
    try:
        exists = config_path is not None and Path(config_path).is_file()
    except (OSError, TypeError):
        exists = False
    if not exists:
        return passed
    try:
        from local_webpage_access.config import load_config

        disk = load_config(workspace)
    except Exception:  # noqa: BLE001 — 损坏配置不得放行旧公网授权
        return False
    disk_visibility = getattr(disk, "visibility", None)
    if disk_visibility is None:
        return False
    return bool(getattr(getattr(disk_visibility, "outlet", None), "enabled", False))


def _manifest_active_alias(manifest: Any) -> str | None:
    """按 compile 优先级读取 manifest 中持久化的生效别名。"""
    sections = (
        getattr(manifest, "network", None),
        getattr(manifest, "static", None),
        getattr(manifest, "container", None),
    )
    for section in sections:
        if section is None:
            continue
        if str(getattr(section, "routeMode", "")).lower() == "name" and getattr(
            section, "routeHost", None
        ):
            return str(section.routeHost)
    return None


def persisted_instance_alias(
    workspace: Any, instance_id: str, registry: Any = None
) -> str | None:
    """返回实例配置中持久化的路径别名（不接受请求体临时覆盖）。"""
    ws = workspace if hasattr(workspace, "app_manifest_path") else None
    if ws is not None:
        manifest_path = ws.app_manifest_path(instance_id)
        if manifest_path.is_file():
            try:
                from local_webpage_access.models import InstanceManifest

                manifest = InstanceManifest.load(manifest_path)
                return _manifest_active_alias(manifest)
            except Exception:  # noqa: BLE001 — 损坏 manifest 无持久别名
                pass
    if registry is not None:
        for table in ("static_sites", "containers"):
            try:
                row = registry._fetchone(
                    f"SELECT route_host FROM {table} WHERE instance_id = ? AND route_mode = 'name'",
                    (instance_id,),
                )
            except Exception:  # noqa: BLE001
                continue
            if row is not None and row.get("route_host"):
                return str(row["route_host"])
    return None


def manifest_route_target(
    workspace: Any, manifest: Any, *, instance_id: str
) -> dict[str, Any]:
    """从 manifest 提取路由目标；static 显式停用且无容器时视为无后端服务。"""
    static_cfg = getattr(manifest, "static", None)
    container_cfg = getattr(manifest, "container", None)
    network_cfg = getattr(manifest, "network", None)
    static_disabled = bool(
        static_cfg is not None
        and getattr(static_cfg, "enabled", True) is False
    )
    host_port: int | None = None
    alias: str | None = None
    local_static: dict[str, Any] | None = None
    if static_disabled and container_cfg is None:
        return {
            "host_port": None,
            "alias": None,
            "local_static": None,
            "static_disabled": True,
            "alias_source": None,
        }
    if static_disabled and container_cfg is not None:
        host_port = getattr(container_cfg, "hostPort", None)
        if (
            str(getattr(container_cfg, "routeMode", "")).lower() == "name"
            and getattr(container_cfg, "routeHost", None)
        ):
            alias = str(container_cfg.routeHost)
        return {
            "host_port": int(host_port) if host_port else None,
            "alias": alias,
            "local_static": None,
            "static_disabled": True,
            "alias_source": "container" if alias else None,
        }
    if network_cfg is not None:
        host_port = getattr(network_cfg, "hostPort", None)
        if (
            str(getattr(network_cfg, "routeMode", "")).lower() == "name"
            and getattr(network_cfg, "routeHost", None)
        ):
            alias = str(network_cfg.routeHost)
    if host_port is None and static_cfg is not None:
        host_port = getattr(static_cfg, "hostPort", None)
        if alias is None and (
            str(getattr(static_cfg, "routeMode", "")).lower() == "name"
            and getattr(static_cfg, "routeHost", None)
        ):
            alias = str(static_cfg.routeHost)
    if host_port is None and container_cfg is not None:
        host_port = getattr(container_cfg, "hostPort", None)
        if alias is None and (
            str(getattr(container_cfg, "routeMode", "")).lower() == "name"
            and getattr(container_cfg, "routeHost", None)
        ):
            alias = str(container_cfg.routeHost)
    ws = workspace if hasattr(workspace, "app_public") else None
    if (
        static_cfg is not None
        and not static_disabled
        and getattr(static_cfg, "hostPort", None)
        and ws is not None
    ):
        local_static = {
            "listenHost": "127.0.0.1",
            "listenPort": int(static_cfg.hostPort),
            "root": str(ws.app_public(instance_id)),
            "spa_fallback": bool(getattr(getattr(manifest, "entry", None), "build", None)),
            "precompressed": bool(getattr(static_cfg, "precompressed", False)),
        }
        if host_port is None:
            host_port = int(static_cfg.hostPort)
    return {
        "host_port": int(host_port) if host_port else None,
        "alias": alias,
        "local_static": local_static,
        "static_disabled": static_disabled,
        "alias_source": None,
    }


def instance_route_target_issue(
    workspace: Any, instance_id: str
) -> tuple[str | None, dict[str, Any] | None]:
    """检查目标实例是否具备可编译路由的 manifest/hostPort/可用后端。"""
    ws = workspace if hasattr(workspace, "app_manifest_path") else None
    if ws is None:
        return None, None
    manifest_path = ws.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return "目标实例 manifest 缺失，无法生成/核实路由", None
    try:
        from local_webpage_access.models import InstanceManifest

        manifest = InstanceManifest.load(manifest_path)
    except Exception as exc:  # noqa: BLE001
        return f"目标实例 manifest 无法读取：{exc}", None
    target = manifest_route_target(ws, manifest, instance_id=instance_id)
    if target.get("static_disabled") and target.get("host_port") is None:
        return "目标实例静态服务已停用（static.enabled=false），无可发布后端", target
    if not target.get("host_port"):
        return "目标实例缺少 hostPort，无法生成/核实路由", target
    return None, target


def manifest_target_fingerprint(workspace: Any, instance_id: str) -> dict[str, Any] | None:
    ws = workspace if hasattr(workspace, "app_manifest_path") else None
    if ws is None:
        return None
    manifest_path = ws.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None
    try:
        from local_webpage_access.models import InstanceManifest

        manifest = InstanceManifest.load(manifest_path)
        target = manifest_route_target(ws, manifest, instance_id=instance_id)
        return {
            "host_port": target.get("host_port"),
            "alias": target.get("alias"),
            "static_disabled": bool(target.get("static_disabled")),
            "static_enabled": bool(
                getattr(getattr(manifest, "static", None), "enabled", True)
                if getattr(manifest, "static", None) is not None
                else None
            ),
            "path_alias_active": target.get("alias"),
            "source_sync_hash": getattr(manifest, "sourceSyncHash", None),
            "source_zip_hash": getattr(manifest, "sourceZipHash", None),
            "kind": str(getattr(manifest, "kind", "") or ""),
            "runtime": str(getattr(manifest, "runtime", "") or ""),
            # W17.3：补齐会影响路由目标/预览摘要的字段，避免只改这些值时
            # 预览摘要不变而被误当成同一计划。
            "route_mode": (
                str(getattr(manifest.network, "routeMode", "") or "")
                if getattr(manifest, "container", None) is not None
                else str(getattr(manifest.static, "routeMode", "") or "")
                if getattr(manifest, "static", None) is not None
                else ""
            ),
            "route_host": target.get("alias"),
            "container_internal_port": (
                int(getattr(manifest.container, "internalPort", 0) or 0)
                if getattr(manifest, "container", None) is not None
                else None
            ),
            "local_static": dict(target.get("local_static") or {}) or None,
        }
    except Exception:  # noqa: BLE001
        return {"unreadable": True, "mtime_ns": manifest_path.stat().st_mtime_ns if manifest_path.exists() else None}


def resolve_effective_default_lan_networks(
    config: Any,
    lan_evidence: Any = None,
) -> list[str]:
    """解析工作区级默认应用 LAN 授权网段（编译器、预览与状态核实统一口径）。

    优先显式 ``visibility.lanNetworks``；未配置时按本机可信物理 LAN 接口推导。
    仅当旧配置 ``management.scope=lan`` 的网段与真实接口匹配且完全落入可信网段
    或全为 /32 客户端限制时保留其作为来源许可，管理面网段不匹配时绝不绑到应用。
    """
    from local_webpage_access import visibility_sources

    visibility = getattr(config, "visibility", None)
    if visibility is None:
        return []
    management_policy = getattr(visibility, "management", None)
    scope = getattr(management_policy, "scope", "local")
    networks = list(getattr(management_policy, "networks", []) or [])
    try:
        management_networks = normalize_lan_networks(networks) if networks else []
    except ValueError:
        management_networks = []
    explicit_app_lan: list[str] = []
    try:
        raw_explicit = getattr(visibility, "lanNetworks", None)
        if raw_explicit:
            explicit_app_lan = normalize_lan_networks(list(raw_explicit))
    except ValueError:
        explicit_app_lan = []
    if explicit_app_lan:
        return explicit_app_lan
    lan_candidates_snapshot = lan_evidence
    if lan_candidates_snapshot is None:
        try:
            from local_webpage_access.lan_network import lan_candidates

            lan_candidates_snapshot = lan_candidates()
        except Exception:  # noqa: BLE001
            lan_candidates_snapshot = None
    candidate_list = list(lan_candidates_snapshot or [])
    trusted_app_networks: list[str] = []
    try:
        trusted_app_networks = visibility_sources.trusted_lan_networks(candidate_list)
    except Exception:  # noqa: BLE001
        trusted_app_networks = []
    if trusted_app_networks:
        use_management_legacy = False
        if scope == "lan" and management_networks:
            try:
                mgmt_nets = [ipaddress.IPv4Network(item) for item in management_networks]
                trusted_nets = [
                    ipaddress.IPv4Network(item) for item in trusted_app_networks
                ]
                if all(
                    any(m.overlaps(t) for t in trusted_nets) for m in mgmt_nets
                ) and (
                    all(m.prefixlen == 32 for m in mgmt_nets)
                    or all(m in trusted_nets for m in mgmt_nets)
                ):
                    use_management_legacy = True
            except ValueError:
                use_management_legacy = False
        return (
            list(management_networks)
            if use_management_legacy
            else trusted_app_networks
        )
    if scope == "lan" and management_networks:
        return list(management_networks)
    return []


def compile_workspace_routes_from_state(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    override_instance_id: str | None = None,
    override_private: list[str] | None = None,
    override_http_share: list[str] | None = None,
    override_public: dict[str, Any] | None | object = _KEEP,
    override_lan_networks: list[str] | None | object = _KEEP,
    override_route_version: int | None = None,
    override_alias: str | None = None,
    lan_evidence: Iterable[Any] | None = None,
    tailscale_snapshot: dict[str, Any] | None = None,
    local_static_overrides: dict[str, dict[str, Any]] | None = None,
    defer_ambiguous_lan: bool = False,
    persist_private_ports: bool = True,
    confirmed_share_ports: dict[tuple[str, str], int] | None = None,
) -> RoutePlan:
    """从配置、registry 授权和实例 manifest 编译新模型工作区的路由清单。

    仅读取当前授权、主机网络证据与 manifest，不信任旧 ``visibility-routes.json``
    或残留 ``static-gateway/*.conf``；冷启动/自愈也走本函数。``config`` 必须是
    新模型（含 ``visibility``）。
    """
    from local_webpage_access import visibility_sources
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        raise RouteConflictError("旧模型不使用可见范围路由清单")
    from local_webpage_access.visibility_store import workspace_compile_guard

    guard_reason = workspace_compile_guard(registry, workspace)
    if guard_reason:
        raise RouteConflictError(guard_reason)
    root = getattr(workspace, "root", workspace)
    ws = workspace if hasattr(workspace, "app_manifest_path") else None
    visibility = getattr(config, "visibility", None)
    management_policy = getattr(visibility, "management", None)
    scope = getattr(management_policy, "scope", "local")
    networks = list(getattr(management_policy, "networks", []) or [])
    try:
        management_networks = normalize_lan_networks(networks) if networks else []
    except ValueError:
        management_networks = []
    lan_candidates_snapshot = lan_evidence
    if lan_candidates_snapshot is None:
        try:
            from local_webpage_access.lan_network import lan_candidates

            lan_candidates_snapshot = lan_candidates()
        except Exception:  # noqa: BLE001
            lan_candidates_snapshot = None
    candidate_list = list(lan_candidates_snapshot or [])
    authorized_networks = resolve_effective_default_lan_networks(config, candidate_list)
    tls_mode = "internal" if getattr(config, "gatewayTls", "off") == "internal" else "off"
    from local_webpage_access.config import (
        MANAGER_TLS_PORT_DEFAULT,
        http_share_port,
        https_entry_port,
    )

    manager_port = int(getattr(config, "managerPort", 17800))
    manager_tls_port = int(getattr(config, "managerTlsPort", MANAGER_TLS_PORT_DEFAULT))
    warnings: list[str] = []

    management: Any = None
    if scope == "lan":
        if tls_mode != "internal":
            warnings.append("LAN 远程管理需要 gatewayTls=internal；已跳过远程管理路由")
        else:
            try:
                addresses = _lan_route_addresses(
                    management_networks,
                    lan_evidence,
                    selected_address=(
                        str(getattr(config, "manualLanIp", "") or "")
                        if getattr(config, "lanIpStrategy", "auto") == "manual"
                        else None
                    ),
                )
            except RouteConflictError as exc:
                if defer_ambiguous_lan and "多个网卡/地址同时匹配已授权 LAN" in str(exc):
                    warnings.append(
                        "LAN 管理入口存在多个匹配地址，已暂不生成并等待手动选择"
                    )
                    addresses = []
                else:
                    raise
            if not addresses:
                warnings.append("缺少已授权 LAN 网段的本机接口证据；未生成 LAN 管理路由")
            else:
                management = [
                    {
                        "scope": "lan",
                        "listenHost": addr,
                        "addressFamily": "ipv6" if ":" in addr else "ipv4",
                        "listenPort": manager_tls_port,
                        "protocol": "https",
                        "tls": "internal",
                        "hosts": (addr,),
                        "tls_names": (addr,),
                        "allowed_sources": tuple(management_networks),
                        "upstreamPort": manager_port,
                    }
                    for addr in addresses
                ]
    elif scope == "tailscale":
        if tls_mode != "internal":
            warnings.append("Tailscale 远程管理需要 gatewayTls=internal；已跳过远程管理路由")
        else:
            allowed, addresses, reason = _tailscale_route_state(tailscale_snapshot)
            if not allowed:
                warnings.append(f"Tailscale 路径未核实（{reason}）；未生成 Tailscale 管理路由")
            else:
                management = [
                    {
                        "scope": "tailscale",
                        "listenHost": addr,
                        "addressFamily": "ipv6" if ":" in addr else "ipv4",
                        "listenPort": manager_tls_port,
                        "protocol": "https",
                        "tls": "internal",
                        "hosts": (addr,),
                        "tls_names": (addr,),
                        "allowed_sources": (
                            (str(visibility_sources.TAILSCALE_V4),)
                            if ":" not in addr
                            else (str(visibility_sources.TAILSCALE_V6),)
                        ),
                        "upstreamPort": manager_port,
                    }
                    for addr in addresses
                ]
    elif scope == "public":
        raise RouteConflictError("管理面禁止 public 路由")

    workspace_id = ""
    get_ws_id = getattr(registry, "get_or_create_workspace_id", None)
    if callable(get_ws_id):
        workspace_id = str(get_ws_id())
    static_gateway_port = https_entry_port(config)
    gateway_port = int(static_gateway_port) if static_gateway_port is not None else None
    protocol = "https" if tls_mode == "internal" else "http"
    configured_share_port = http_share_port(config)
    share_gateway_port = int(configured_share_port) if configured_share_port is not None else None
    outlet_enabled = _effective_outlet_enabled(workspace, config)
    forbidden_ports: set[int] = {80, 443, int(ADMIN_DEFAULT_PORT), manager_port}
    if gateway_port is not None:
        forbidden_ports.add(gateway_port)
    if share_gateway_port is not None:
        forbidden_ports.add(share_gateway_port)
    for attr in ("managerTlsPort", "staticGatewayPort", "gatewayTlsPort", "gatewayPlainPort"):
        value = getattr(config, attr, None)
        if isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535:
            forbidden_ports.add(value)
    # 预扫描全部实例公网授权端口（不能边循环边收集，否则会漏掉靠后实例的端口）。
    try:
        grant_rows = registry._fetchall(
            "SELECT listen_port FROM visibility_grants WHERE scope = 'public' "
            "AND status IN ('pending','active','revoking') AND listen_port IS NOT NULL"
        )
        for grant_row in grant_rows:
            try:
                port_value = int(grant_row["listen_port"])
            except (TypeError, ValueError, KeyError):
                continue
            if 1 <= port_value <= 65535:
                forbidden_ports.add(port_value)
    except Exception:  # noqa: BLE001
        pass
    try:
        from local_webpage_access.admin_port import read_admin_port

        admin_port = read_admin_port(workspace)
        if isinstance(admin_port, int) and not isinstance(admin_port, bool):
            forbidden_ports.add(admin_port)
    except Exception:  # noqa: BLE001
        pass
    if isinstance(override_public, dict):
        try:
            override_public_port = int(override_public.get("listenPort") or 0)
        except (TypeError, ValueError):
            override_public_port = 0
        if 1 <= override_public_port <= 65535:
            forbidden_ports.add(override_public_port)
    apps: list[dict[str, Any]] = []
    overrides = dict(local_static_overrides or {})
    seen_override: set[str] = set()
    for row in registry.list_instances():
        instance_id = str(row.get("id") or "")
        if not instance_id:
            continue
        state = registry._fetchone(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        )
        manifest = None
        if ws is not None:
            manifest_path = ws.app_manifest_path(instance_id)
            if manifest_path.is_file():
                try:
                    manifest = InstanceManifest.load(manifest_path)
                except Exception:  # noqa: BLE001
                    manifest = None
        host_port: int | None = None
        alias: str | None = None
        local_static: dict[str, Any] | None = None
        target_static_disabled = False
        if manifest is not None:
            target_info = manifest_route_target(
                workspace if ws is not None else None, manifest, instance_id=instance_id
            )
            host_port = target_info.get("host_port")
            alias = target_info.get("alias")
            local_static = target_info.get("local_static")
            target_static_disabled = bool(target_info.get("static_disabled"))
        if instance_id in overrides:
            override_local = overrides[instance_id]
            local_static = {
                "listenHost": str(override_local.get("listenHost") or "127.0.0.1"),
                "listenPort": int(override_local.get("listenPort") or host_port or 0),
                "root": str(override_local.get("root") or (local_static or {}).get("root") or ""),
                "spa_fallback": bool(
                    override_local.get("spa_fallback", (local_static or {}).get("spa_fallback", False))
                ),
                "precompressed": bool(
                    override_local.get(
                        "precompressed", (local_static or {}).get("precompressed", False)
                    )
                ),
            }
            if local_static["listenPort"] > 0:
                # 停止后重新启用或端口漂移时，本机站点和代理必须指向同一新端口。
                host_port = int(local_static["listenPort"])
                if manifest is not None and manifest.static is not None:
                    if alias is None and manifest.static.routeMode == "name":
                        alias = manifest.static.routeHost
                target_static_disabled = False
            seen_override.add(instance_id)
        active_state = state is not None and state["state"] == "active"
        effective_route_version = int(state["route_version"]) if state is not None else 0
        if instance_id == override_instance_id and override_route_version is not None:
            effective_route_version = int(override_route_version)
        if not active_state:
            if local_static is not None and host_port:
                apps.append(
                    {
                        "instance_id": instance_id,
                        "host_port": int(host_port),
                        "local_static": local_static,
                        "route_version": effective_route_version,
                    }
                )
            continue
        grants = registry._fetchall(
            "SELECT * FROM visibility_grants WHERE instance_id = ? AND instance_identity = ? "
            "AND status IN ('pending','active','revoking') ORDER BY scope, grant_id",
            (instance_id, str(state["identity"])),
        )
        private = [
            str(grant["scope"])
            for grant in grants
            if grant["scope"] in ("lan", "tailscale") and grant["status"] != "revoking"
        ]
        public = None
        for grant in grants:
            if grant["scope"] != "public" or not grant["listen_host"]:
                continue
            forbidden_ports.add(int(grant["listen_port"]))
            # revoking 是撤旧中/撤旧失败的旧授权：绝不再编译进路由，等待重试核实关闭。
            if outlet_enabled and grant["status"] != "revoking" and public is None:
                public = {
                    "mode": grant["public_mode"],
                    "protocol": grant["protocol"] or "http",
                    "addressFamily": grant["address_family"],
                    "listenHost": grant["listen_host"],
                    "listenPort": grant["listen_port"],
                }
        if not outlet_enabled and any(g["scope"] == "public" for g in grants):
            warnings.append(
                f"公网出口已停用：忽略实例 {instance_id} 的残留公网授权，不生成公开路由"
            )
        from local_webpage_access.visibility_store import instance_http_share_scopes

        http_share_scopes, _share_corrupt = instance_http_share_scopes(
            registry, str(state["identity"]), private
        )
        if instance_id == override_instance_id:
            if override_private is not None:
                private = [item for item in override_private if item in ("lan", "tailscale")]
                http_share_scopes = [
                    item for item in http_share_scopes if item in set(private)
                ]
            if override_http_share is not None:
                requested_share = [
                    item
                    for item in ("lan", "tailscale")
                    if item in set(override_http_share)
                ]
                unknown = [
                    item
                    for item in override_http_share
                    if item not in ("lan", "tailscale")
                ]
                if unknown:
                    raise RouteConflictError(
                        "HTTP 分享范围非法：" + ", ".join(map(str, unknown))
                    )
                out_of_scope = [item for item in requested_share if item not in set(private)]
                if out_of_scope:
                    raise RouteConflictError(
                        "HTTP 分享范围必须属于已授权私网："
                        + ", ".join(out_of_scope)
                    )
                http_share_scopes = requested_share
            if override_public is not _KEEP:
                public = override_public  # type: ignore[assignment]
            if not outlet_enabled:
                public = None
        if tls_mode != "internal" and http_share_scopes:
            warnings.append(
                f"实例 {instance_id} 未启用内部 HTTPS，忽略 HTTP 分享范围："
                + ", ".join(http_share_scopes)
            )
            http_share_scopes = []
        if override_alias is not None and instance_id == override_instance_id:
            # 别名必须持久化于实例配置；拒绝请求体临时覆盖造成预览/重启不一致。
            if str(override_alias) != str(alias or ""):
                raise RouteConflictError(
                    f"实例 {instance_id} 的别名 {override_alias!r} 未持久化于实例配置"
                    f"（持久别名：{alias!r}），拒绝临时覆盖"
                )
        if host_port is None:
            if instance_id == override_instance_id:
                reason = (
                    "静态服务已停用（static.enabled=false），无可发布后端"
                    if target_static_disabled
                    else "缺少 manifest 或 hostPort"
                )
                warnings.append(f"目标实例 {instance_id} 无法生成路由：{reason}")
            continue
        if host_port:
            forbidden_ports.add(int(host_port))
        effective_alias = alias
        private_routes: list[dict[str, Any]] = []
        instance_networks = list(authorized_networks)
        from local_webpage_access.visibility_store import get_instance_state

        state_view = get_instance_state(registry, instance_id) or {}
        network_override = state_view.get("lan_networks")
        if instance_id == override_instance_id and override_lan_networks is not _KEEP:
            network_override = override_lan_networks
        if network_override is not None:
            try:
                instance_networks = normalize_lan_networks(list(network_override))
            except (TypeError, ValueError):
                instance_networks = []
                warnings.append(f"实例 {instance_id} 的 LAN 网段覆盖无效，已拒绝对应入口")
        lan_cache: dict[tuple[str, ...], list[str]] = {}
        tailscale_addresses: list[str] | None = None
        tailscale_reason: str | None = None
        for priv_scope in private:
            if priv_scope == "lan":
                cache_key = tuple(instance_networks)
                if cache_key not in lan_cache:
                    try:
                        lan_cache[cache_key] = _lan_route_addresses(
                            list(instance_networks),
                            candidate_list,
                            selected_address=(
                                str(getattr(config, "manualLanIp", "") or "")
                                if getattr(config, "lanIpStrategy", "auto") == "manual"
                                else None
                            ),
                        )
                    except RouteConflictError as exc:
                        if defer_ambiguous_lan and "多个网卡/地址同时匹配已授权 LAN" in str(exc):
                            warnings.append(
                                f"LAN 私有入口存在多个匹配地址，已暂不生成并等待手动选择：{instance_id}"
                            )
                            lan_cache[cache_key] = []
                        else:
                            raise
                addresses = lan_cache[cache_key]
                allowed_sources = tuple(instance_networks)
                if not addresses:
                    warnings.append(
                        f"LAN 私有入口缺少可信本机接口证据：{instance_id}（保持本机回环）"
                    )
                    continue
                if not allowed_sources:
                    warnings.append(f"LAN 私有入口未授权网段：{instance_id}")
                    continue
            else:
                if tailscale_addresses is None:
                    ok, tailscale_addresses, tailscale_reason = _tailscale_route_state(
                        tailscale_snapshot
                    )
                    if not ok:
                        tailscale_addresses = []
                addresses = tailscale_addresses
                if not addresses:
                    warnings.append(
                        f"Tailscale 私有入口路径未核实：{instance_id}（{tailscale_reason or '无可用地址'}）"
                    )
                    continue
            for addr in addresses:
                if effective_alias:
                    if gateway_port is None:
                        raise RouteConflictError(
                            "网关入口端口未配置（staticGatewayPort/gatewayTlsPort 为空）"
                        )
                    port = gateway_port
                else:
                    port = _allocate_private_gateway_port(
                        registry,
                        config,
                        instance_id,
                        priv_scope,
                        listen_host=addr,
                        forbidden=forbidden_ports,
                        instance_identity=str(state["identity"]),
                        persist=persist_private_ports,
                    )
                    forbidden_ports.add(port)
                if priv_scope == "tailscale":
                    allowed_sources = (
                        (str(visibility_sources.TAILSCALE_V4),)
                        if ":" not in addr
                        else (str(visibility_sources.TAILSCALE_V6),)
                    )
                private_routes.append(
                    {
                        "scope": priv_scope,
                        "listenHost": addr,
                        "listenPort": port,
                        "addressFamily": "ipv6" if ":" in addr else "ipv4",
                        "protocol": protocol,
                        "tls": tls_mode,
                        "tls_names": (addr,),
                        "allowed_sources": allowed_sources,
                        "alias": effective_alias,
                    }
                )
                if priv_scope in http_share_scopes:
                    confirmed_port = None
                    if instance_id == override_instance_id and confirmed_share_ports is not None:
                        confirmed_port = confirmed_share_ports.get((priv_scope, addr))
                        if confirmed_port is None or (effective_alias and confirmed_port != share_gateway_port):
                            raise ShareCandidateChanged("HTTP 分享地址已变化，请重新预览")
                    if effective_alias:
                        if share_gateway_port is None:
                            raise RouteConflictError(
                                "已开启 HTTP 分享但未配置分享入口端口（staticGatewayPort/gatewayPlainPort）"
                            )
                        share_port = share_gateway_port
                    else:
                        share_port = _allocate_private_gateway_port(
                            registry,
                            config,
                            instance_id,
                            priv_scope,
                            listen_host=addr,
                            forbidden=forbidden_ports,
                            instance_identity=str(state["identity"]),
                            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
                            persist=persist_private_ports,
                            confirmed_port=confirmed_port,
                        )
                        forbidden_ports.add(share_port)
                    private_routes.append(
                        {
                            "scope": priv_scope,
                            "listenHost": addr,
                            "listenPort": share_port,
                            "addressFamily": "ipv6" if ":" in addr else "ipv4",
                            "protocol": "http",
                            "tls": "off",
                            "tls_names": (),
                            "allowed_sources": allowed_sources,
                            "alias": effective_alias,
                            "purpose": PRIVATE_PORT_PURPOSE_SHARE_HTTP,
                        }
                    )
        apps.append(
            {
                "instance_id": instance_id,
                "instance_identity": str(state["identity"]),
                "policy_revision": int(state["policy_revision"]),
                "route_version": effective_route_version,
                "host_port": int(host_port),
                "alias": effective_alias,
                "private": private,
                "private_routes": private_routes,
                "public": public,
                "local_static": local_static,
            }
        )
    for iid, override_local in sorted(overrides.items()):
        if iid in seen_override:
            continue
        port = int(override_local.get("listenPort") or 0)
        root_path = str(override_local.get("root") or "")
        if port <= 0 or not root_path:
            continue
        apps.append(
            {
                "instance_id": iid,
                "host_port": port,
                "local_static": {
                    "listenHost": str(override_local.get("listenHost") or "127.0.0.1"),
                    "listenPort": port,
                    "root": root_path,
                    "spa_fallback": bool(override_local.get("spa_fallback", False)),
                    "precompressed": bool(override_local.get("precompressed", False)),
                },
                "route_version": 0,
            }
        )
    return compile_workspace_plan(
        workspace_id or str(Path(root)),
        apps=apps,
        management=management,
        policy_revision=0,
        warnings=warnings,
    )


def refresh_workspace_route_manifest(workspace: Any, config: Any, registry: Any) -> RoutePlan | None:
    """从当前状态重新编译并写入 visibility-routes.json（旧模型不处理）。"""
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        return None
    plan = compile_workspace_routes_from_state(workspace, config, registry)
    write_route_manifest(workspace, plan)
    return plan


__all__ = [
    "RouteConflictError",
    "RouteEntry",
    "RoutePlan",
    "SCOPES",
    "compile_route_plan",
    "compile_workspace_plan",
    "compile_workspace_routes_from_state",
    "load_route_manifest",
    "render_alias_rules",
    "render_local_routes",
    "render_management_routes",
    "render_plan_config",
    "refresh_workspace_route_manifest",
    "render_private_routes",
    "render_public_routes",
    "render_scope_routes",
    "validate_route_plan",
    "write_route_manifest",
]