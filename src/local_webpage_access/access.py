"""访问地址刷新与可用性复核（G1 / G2 / G5）。

本模块回应 `gateway-switch-access-review` 复盘的三类能力缺口：

* :func:`refresh_network_entries`（G1）—— 用当前 ``resolve_lan_ip`` 重算所有
  实例 ``network.lanUrl``/``routeUrl`` 并落盘。DHCP 换网 / 重启网关后，管理页
  链接不再指向失效的旧 LAN IP。
* :func:`review_access`（G2 / G5）—— 对每个实例的声明 URL 做**真探活**（入口
  HTML + 抽样绝对路径子资源 + 端口独占 + LAN IP 一致性），返回结构化报告。
  避免「入口返回 200 ≠ 页面可渲染」（IMP-023：空 200 / 404 / 错误 MIME）与
  「CLI 报 FAIL ≠ 真失败」两类**状态报告缺口**。
* :func:`instances_needing_rebuild` / :func:`maybe_rebuild_after_review`（G6）——
  从复核报告收集 IMP-023 命中实例；默认只提示，``--rebuild-if-needed`` 时可选
  自动 ``rebuild_instance``。

探测口径遵循复盘文档 §9：入口 OK ∧ 无 IMP-023 子资源错位 ∧ 无端口双开/孤儿监听 ∧
lanUrl host 未过期，才允许对外宣称「可访问」。
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import subprocess
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from functools import partial
from html.parser import HTMLParser
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from local_webpage_access.config import Config
from local_webpage_access.errors import LwaError
from local_webpage_access.logging import get_logger
from local_webpage_access.paths import Workspace
from local_webpage_access.ports import entry_scheme as _entry_scheme_of
from local_webpage_access.lan_network import is_benchmark_ip, lan_url_host, parse_lan_url
from local_webpage_access.ports import lan_entry_port, resolve_lan_ip
from local_webpage_access.probe import mark_probe_url, urlopen_direct, urlopen_no_redirect
from local_webpage_access.registry import Registry

log = get_logger("access")

# 探测 HTTP 的默认超时（短）：声明 URL 不应在数秒内无响应。
_PROBE_TIMEOUT = 3.0
# 单实例最多抽样的 SPA 绝对路径资源数量（避免对大型入口做过多请求）。
_MAX_SUBRESOURCES = 6
_OPENAPI_MAX_BYTES = 1024 * 1024
_OPENAPI_READ_CHUNK_BYTES = 64 * 1024
# 访问探针只读“有没有正文”：入口 HTML / JS bundle 各自设上限，超限截断即可
# （BUG-1047：流式响应会不断重置单次 socket timeout，必须按总时限放弃）。
_PROBE_BODY_MAX_BYTES = 1024 * 1024
_HTML_MAX_BYTES = 4 * 1024 * 1024
_JS_MAX_BYTES = 8 * 1024 * 1024

# 匹配 HTML 中 src=/href= 引用的绝对路径资源（以单个 / 开头，非 // 协议相对）。
_ABS_RESOURCE_RE = re.compile(r"""(?:src|href)\s*=\s*["'](/[^/"'][^"']*)["']""", re.IGNORECASE)

# 静态资源扩展名：用于识别「绝对路径返回 HTML」类错误 MIME（BUG-381）。
_ASSET_EXT_RE = re.compile(r"\.(js|mjs|cjs|css|map|woff2?|ttf|otf|eot)$", re.IGNORECASE)


# ---- 数据结构 ---------------------------------------------------------------


@dataclass
class UrlProbe:
    """单次 HTTP GET 探测结果。"""

    url: str
    status_code: int | None = None
    content_length: int | None = None
    content_type: str | None = None
    ok: bool = False
    note: str | None = None  # EMPTY_BODY / TIMEOUT / REFUSED / PARSE 等

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "url": self.url,
            "statusCode": self.status_code,
            "contentLength": self.content_length,
            "ok": self.ok,
        }
        if self.content_type:
            d["contentType"] = self.content_type
        if self.note:
            d["note"] = self.note
        return d


@dataclass
class SubresourceFinding:
    """SPA 绝对路径子资源的探测对照（IMP-023 / BUG-381）。"""

    path: str
    absolute: UrlProbe  # http://127.0.0.1:entry/assets/x.js（无别名前缀）
    prefixed: UrlProbe  # http://127.0.0.1:entry/alias/assets/x.js（带前缀）
    empty_200: bool = False  # 绝对路径返回 200 但 0 字节，带前缀有实体
    alias_resource_mismatch: bool = False  # 含 empty_200 / 404 / 错误 MIME

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "absolute": self.absolute.to_dict(),
            "prefixed": self.prefixed.to_dict(),
            "empty200": self.empty_200,
            "aliasResourceMismatch": self.alias_resource_mismatch,
        }


@dataclass
class ApiPathFinding:
    """绝对 API 路径在别名入口根 vs 带前缀的探测对照（IMP-055）。

    SPA 的前端 API 客户端若用绝对 ``/api/...``，在别名入口根会打到空 200
    或 404；带 ``/<alias>/api/...`` 前缀时 handle_path 去前缀后可达后端。
    """

    path: str
    absolute: UrlProbe
    prefixed: UrlProbe
    mismatch: bool = False
    # BUG-843：两侧都 404（GET 无法区分「路由不存在」与「仅接受非 GET」）时
    # 证据不足——记不确定，不计错位、不升 WARN。
    uncertain: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "absolute": self.absolute.to_dict(),
            "prefixed": self.prefixed.to_dict(),
            "mismatch": self.mismatch,
            "uncertain": self.uncertain,
        }


@dataclass
class PortListener:
    """端口监听者（lsof best-effort 探测）。"""

    port: int
    pids: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    ok: bool = True  # 是否符合当前后端预期

    def to_dict(self) -> dict[str, Any]:
        return {
            "port": self.port,
            "pids": self.pids,
            "names": self.names,
            "ok": self.ok,
        }


@dataclass
class InstanceAccessReport:
    """单实例访问可用性报告。"""

    instance_id: str
    runtime: str | None = None
    host_port: int | None = None
    path_alias: str | None = None
    lan_url: str | None = None
    route_url: str | None = None
    localhost_probe: UrlProbe | None = None
    lan_probe: UrlProbe | None = None
    route_probe: UrlProbe | None = None
    subresources: list[SubresourceFinding] = field(default_factory=list)
    api_findings: list[ApiPathFinding] = field(default_factory=list)
    lan_url_stale: bool = False
    port_listener: PortListener | None = None
    status: str = "ok"  # ok / warn / fail / skip
    findings: list[str] = field(default_factory=list)
    # #155：证据不足的“不确定”说明（INFO）。只展示，不参与 status 计算，
    # 与 findings（真问题，非空即 WARN）严格区分。
    notes: list[str] = field(default_factory=list)
    # #156：端口直达入口 HTML 引用 /<alias>/ 前缀资源——按别名（方案 B）构建，
    # 端口直达会白屏。是受支持的设计，只作 INFO 提示，不影响 status。
    port_direct_blank: bool = False

    @property
    def needs_rebuild(self) -> bool:
        """G6：IMP-023 别名资源不匹配触发「建议 / 可选自动 rebuild」。"""
        return any(s.alias_resource_mismatch for s in self.subresources)

    @property
    def has_api_mismatch(self) -> bool:
        """IMP-055：绝对 API 路径在别名入口根空 200/失败，带前缀有内容。

        BUG-468：必须看 ``finding.mismatch``，而不是 ``bool(api_findings)``。
        只要执行过 API 探测就会产生 finding（即便对照后判定不 mismatch），
        用前者会把正常实例误判为 mismatch。
        """
        return any(f.mismatch for f in self.api_findings)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "instanceId": self.instance_id,
            "runtime": self.runtime,
            "hostPort": self.host_port,
            "pathAlias": self.path_alias,
            "lanUrl": self.lan_url,
            "routeUrl": self.route_url,
            "status": self.status,
            "findings": self.findings,
            "notes": self.notes,
            "portDirectBlank": self.port_direct_blank,
            "lanUrlStale": self.lan_url_stale,
            "needsRebuild": self.needs_rebuild,
        }
        if self.localhost_probe:
            d["localhostProbe"] = self.localhost_probe.to_dict()
        if self.lan_probe:
            d["lanProbe"] = self.lan_probe.to_dict()
        if self.route_probe:
            d["routeProbe"] = self.route_probe.to_dict()
        if self.subresources:
            d["subresources"] = [s.to_dict() for s in self.subresources]
        if self.api_findings:
            d["apiFindings"] = [f.to_dict() for f in self.api_findings]
        if self.port_listener:
            d["portListener"] = self.port_listener.to_dict()
        return d


@dataclass
class AccessReviewReport:
    """完整访问复核报告。"""

    lan_ip: str | None = None
    backend: str | None = None
    static_gateway_port: int | None = None
    instances: list[InstanceAccessReport] = field(default_factory=list)

    @property
    def overall(self) -> str:
        worst = "ok"
        order = {"ok": 0, "skip": 0, "warn": 1, "fail": 2}
        for rep in self.instances:
            if order.get(rep.status, 0) > order.get(worst, 0):
                worst = rep.status
        return worst

    @property
    def has_failures(self) -> bool:
        return any(r.status == "fail" for r in self.instances)

    @property
    def has_warnings(self) -> bool:
        return any(r.status == "warn" for r in self.instances)

    @property
    def needs_rebuild_ids(self) -> list[str]:
        """G6：报告中建议重建的实例 ID（稳定顺序）。"""
        return [r.instance_id for r in self.instances if r.needs_rebuild]

    def to_dict(self) -> dict[str, Any]:
        return {
            "lanIp": self.lan_ip,
            "backend": self.backend,
            "staticGatewayPort": self.static_gateway_port,
            "overall": self.overall,
            "needsRebuild": self.needs_rebuild_ids,
            "instances": [r.to_dict() for r in self.instances],
        }


@dataclass
class RebuildActionResult:
    """单实例可选自动 rebuild 的结果（G6）。

    ``ok``：rebuild 调用未抛异常。``still_imp023``：重建后复检仍检出 IMP-023
    （空 200 / 404 / 错误 MIME；常见原因：Vite ``base`` 仍为 ``/``，产物未变）
    ——调用成功但问题未解决。
    """

    instance_id: str
    ok: bool
    error: str | None = None
    still_imp023: bool = False

    @property
    def resolved(self) -> bool:
        """重建成功且复检不再命中 IMP-023。"""
        return self.ok and not self.still_imp023

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "instanceId": self.instance_id,
            "ok": self.ok,
            "stillImp023": self.still_imp023,
            "resolved": self.resolved,
        }
        if self.error:
            d["error"] = self.error
        return d


@dataclass
class RebuildAfterReviewReport:
    """``--rebuild-if-needed`` 执行汇总（G6）。"""

    candidates: list[str] = field(default_factory=list)
    results: list[RebuildActionResult] = field(default_factory=list)
    skipped: bool = False  # True：未开开关，仅列出候选

    @property
    def all_ok(self) -> bool:
        """全部「真正解决」：rebuild 成功且复检不再命中 IMP-023。"""
        if self.skipped:
            return True
        return all(r.resolved for r in self.results)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidates": self.candidates,
            "skipped": self.skipped,
            "results": [r.to_dict() for r in self.results],
            "allOk": self.all_ok,
        }


@dataclass
class RefreshedInstance:
    """单实例地址刷新结果。"""

    instance_id: str
    old_host: str | None = None
    new_host: str | None = None
    lan_url: str | None = None
    route_url: str | None = None
    drifted: bool = False


@dataclass
class RefreshReport:
    """地址刷新汇总。"""

    lan_ip: str | None = None
    lan_reason: str | None = None
    lan_probe_address: str | None = None
    refreshed: list[RefreshedInstance] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    lock_skipped: list[str] = field(default_factory=list)
    lock_retries: int = 0
    lock_waited: float = 0.0
    # issue #44：TLS 站点块仍绑旧 LAN IP 时是否已重载在线 Caddy。
    caddy_reloaded: bool = False
    caddy_reload_error: str | None = None

    @property
    def drifted_count(self) -> int:
        return sum(1 for r in self.refreshed if r.drifted)

    def to_dict(self) -> dict[str, Any]:
        return {
            "lanIp": self.lan_ip,
            "lanReason": self.lan_reason,
            "lanProbeAddress": self.lan_probe_address,
            "driftedCount": self.drifted_count,
            "refreshed": [
                {
                    "instanceId": r.instance_id,
                    "oldHost": r.old_host,
                    "newHost": r.new_host,
                    "lanUrl": r.lan_url,
                    "routeUrl": r.route_url,
                    "drifted": r.drifted,
                }
                for r in self.refreshed
            ],
            "skipped": self.skipped,
            "lockSkipped": self.lock_skipped,
            "lockRetries": self.lock_retries,
            "lockWaited": round(self.lock_waited, 3),
            "caddyReloaded": self.caddy_reloaded,
            "caddyReloadError": self.caddy_reload_error,
        }


# ---- LAN URL 刷新（G1）-----------------------------------------------------


def _extract_host_port(manifest: Any) -> tuple[int | None, int | None]:
    """从 manifest 提取 (hostPort, internalPort)。"""
    host_port: int | None = None
    internal_port: int | None = None
    static = getattr(manifest, "static", None)
    container = getattr(manifest, "container", None)
    network = getattr(manifest, "network", None)

    if static is not None and getattr(static, "hostPort", None):
        host_port = static.hostPort
    elif container is not None and getattr(container, "hostPort", None):
        host_port = container.hostPort
        internal_port = getattr(container, "internalPort", None)
    elif network is not None and getattr(network, "hostPort", None):
        host_port = network.hostPort
        internal_port = getattr(network, "internalPort", None)
    return host_port, internal_port


def _extract_active_path_alias(manifest: Any) -> str | None:
    """提取**当前生效**的路径别名（须 ``routeMode=name``）。

    与 :func:`local_webpage_access.path_alias._current_alias` 对齐，供
    :func:`refresh_network_entries` 持久化使用（BUG-109）：不得把已切回
    ``routeMode=port`` 后磁盘残留的 ``routeHost`` 写回 ``routeMode=name``。
    """
    from local_webpage_access.models import RouteMode

    name = RouteMode.NAME.value
    static = getattr(manifest, "static", None)
    if (
        static is not None
        and getattr(static, "routeMode", None) == name
        and getattr(static, "routeHost", None)
    ):
        return static.routeHost
    container = getattr(manifest, "container", None)
    if (
        container is not None
        and getattr(container, "routeMode", None) == name
        and getattr(container, "routeHost", None)
    ):
        return container.routeHost
    network = getattr(manifest, "network", None)
    if (
        network is not None
        and getattr(network, "routeMode", None) == name
        and getattr(network, "routeHost", None)
    ):
        return network.routeHost
    return None


def _extract_path_alias_for_review(manifest: Any) -> str | None:
    """review 用别名：忽略 ``routeMode``，从任意段读 ``routeHost``。

    复盘 §10.3-I2：容器已 ``routeMode=port`` 但磁盘仍有别名片段 / 残留
    ``static.routeHost`` 时，仍须能检出 SPA 空 200。**仅**供
    :func:`review_access`，不得用于 refresh 持久化（见 BUG-109）。
    """
    network = getattr(manifest, "network", None)
    static = getattr(manifest, "static", None)
    container = getattr(manifest, "container", None)
    for section in (network, static, container):
        if section is None:
            continue
        rh = getattr(section, "routeHost", None)
        if rh:
            return rh
    return None


def _extract_host_port_alias(
    manifest: Any, *, for_review: bool = False
) -> tuple[int | None, str | None, int | None]:
    """从 manifest 提取 (hostPort, pathAlias, internalPort)。

    * ``for_review=False``（默认，refresh）：别名须 ``routeMode=name``（BUG-109）。
    * ``for_review=True``：忽略 routeMode，便于 IMP-023 漏检兜底（I2）。
    """
    host_port, internal_port = _extract_host_port(manifest)
    if for_review:
        path_alias = _extract_path_alias_for_review(manifest)
    else:
        path_alias = _extract_active_path_alias(manifest)
    return host_port, path_alias, internal_port


def record_lan_observation(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    *,
    vantage: str,
    protocol: str,
    evidence: str,
    status_code: int | None = None,
    url: str | None = None,
    observed_at: str | None = None,
) -> dict[str, Any]:
    """把一次受约束的外部观测写入实例 manifest，供 status/API/doctor 消费。"""
    from local_webpage_access.models import InstanceManifest, NetworkConfig
    from local_webpage_access.wsl_network import (
        build_lan_observation,
        collect_wsl_network_snapshot,
        describe_instance_access,
    )

    path = workspace.app_manifest_path(instance_id)
    if not path.is_file():
        raise LwaError(f"实例 {instance_id} 的 manifest 不存在", code="INSTANCE_NOT_FOUND")
    snap = collect_wsl_network_snapshot()
    from local_webpage_access.lifecycle import instance_lock

    with instance_lock(workspace, instance_id):
        if not path.is_file():
            raise LwaError(
                f"实例 {instance_id} 的 manifest 不存在", code="INSTANCE_NOT_FOUND"
            )
        manifest = InstanceManifest.load(path)
        if manifest.network is None:
            manifest.network = NetworkConfig()
        route_host = (
            manifest.network.routeHost if manifest.network.routeMode == "name" else None
        )
        try:
            # BUG-981：观测指纹按本实例入口端口作用域化（与 describe 读取侧同口径），
            # 须先读 manifest 取得 hostPort / 生效别名。
            observation = build_lan_observation(
                snapshot=snap,
                vantage=vantage,
                protocol=protocol,
                evidence=evidence,
                status_code=status_code,
                url=url,
                observed_at=observed_at,
                host_port=manifest.network.hostPort,
                route_host=route_host,
                config=config,
            )
        except ValueError as exc:
            raise LwaError(str(exc), code="LAN_OBSERVATION_INVALID") from exc
        manifest.network.externalLanObservation = observation.to_dict()
        view = describe_instance_access(
            snap,
            host_port=manifest.network.hostPort,
            route_host=route_host,
            config=config,
            observation=observation,
        )
        manifest.save(path)
    return {
        "instanceId": instance_id,
        "lanExposure": view.lan_exposure,
        "lanObservationStale": view.observation_stale,
        "lanObservation": observation.to_dict(),
        "hostLanUrl": view.host_lan_url,
    }


def refresh_network_entries(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    instance_ids: set[str] | None = None,
    lan_ip: str | None = None,
) -> RefreshReport:
    """用当前 LAN IP 重算实例的 ``network.lanUrl``/``routeUrl``（G1）。

    锁竞争重试使用 ``instance_ids`` 限定范围，并复用首轮 ``lan_ip`` 与网关同步结果。

    对每个有 ``hostPort`` 的实例：以当前 :func:`resolve_lan_ip` 重建
    :func:`build_network_entry`（保留 hostPort/internalPort/**生效中的** pathAlias），
    更新 ``manifest.network`` 并保存 ``local-web.json``。管理页 API 列表直接读
    manifest，故保存后链接立即反映新地址。返回漂移摘要。

    BUG-109：别名仅在 ``routeMode=name`` 时传入 ``build_network_entry``，避免把
    端口模式下残留的 ``routeHost`` 误写回 ``routeMode=name`` / ``routeUrl``。

    issue #44：``gatewayTls=internal`` 时主 Caddyfile 的 HTTPS 站点块绑定当前
    LAN IP。manifest 写完后若磁盘上的绑定仍是旧 IP（或仅回环），且 Caddy admin
    已在线，则 ``reload_all``。网关被关掉时不拉起。
    """
    from local_webpage_access.models import InstanceManifest, merge_network_entry
    from local_webpage_access.ports import build_network_entry

    if lan_ip is None:
        lan_ip = resolve_lan_ip(config)
    report = RefreshReport(lan_ip=lan_ip)
    rows = registry.list_instances()
    if instance_ids is not None:
        rows = [row for row in rows if str(row["id"]) in instance_ids]
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        # 新模型地址只来自核验后的路由清单，不得向旧 manifest.network 回写
        # 明文 lanUrl/routeUrl（W08 P1 只读/旧入口污染）。
        report.caddy_reloaded, report.caddy_reload_error = sync_visibility_model_routes(
            workspace, config, registry
        )
        return report
    if lan_ip is None:
        from local_webpage_access.ports import lan_reason_text, resolve_lan_resolution

        resolution = resolve_lan_resolution(config)
        report.lan_reason = resolution.reason
        report.lan_probe_address = resolution.probe_address
        # BUG-325：临时探测失败时保留最后一次可信 URL，不能把所有地址写成 None。
        report.skipped.extend(str(row["id"]) for row in rows)
        reason = lan_reason_text(resolution.reason, resolution.probe_address)
        log.warning("刷新访问地址：%s；保留现有地址并跳过写盘", reason or "未解析到 LAN IP")
        if instance_ids is None:
            from local_webpage_access.visibility_runtime import uses_visibility_model

            if uses_visibility_model(config):
                # 新模型纯 Tailscale / 无 LAN IP 场景也必须按当前证据重编路由。
                reloaded, reload_error = sync_visibility_model_routes(
                    workspace, config, registry
                )
                report.caddy_reloaded = reloaded
                report.caddy_reload_error = reload_error
        return report
    for row in rows:
        iid = row["id"]
        manifest_path = workspace.app_manifest_path(iid)
        if not manifest_path.is_file():
            report.skipped.append(iid)
            continue
        from local_webpage_access.errors import InstanceLockBusyError, LifecycleError
        from local_webpage_access.lifecycle import instance_lock

        try:
            with instance_lock(workspace, iid, timeout=0):
                try:
                    manifest = InstanceManifest.load(manifest_path)
                except Exception as exc:  # noqa: BLE001 — 单个 manifest 损坏不阻断整体刷新
                    log.warning("刷新地址：实例 %s manifest 读取失败，跳过：%s", iid, exc)
                    report.skipped.append(iid)
                    continue
                host_port, path_alias, internal_port = _extract_host_port_alias(manifest, for_review=False)
                if host_port is None:
                    report.skipped.append(iid)
                    continue
                old_lan = manifest.network.lanUrl if manifest.network else None
                old_host = lan_url_host(old_lan)
                entry = build_network_entry(
                    config,
                    host_port,
                    internal_port=internal_port,
                    path_alias=path_alias,
                    lan_ip=lan_ip,
                )
                # BUG-365：NetworkConfig(extra=allow) 的附加字段须保留，不可 **entry 重建抹掉。
                manifest.network = merge_network_entry(manifest.network, entry)
                manifest.touch()
                try:
                    manifest.save(manifest_path)
                except OSError as exc:
                    log.warning("刷新地址：实例 %s manifest 写入失败：%s", iid, exc)
                    report.skipped.append(iid)
                    continue
        except InstanceLockBusyError as exc:
            log.warning("刷新地址：实例 %s 正被其他操作占用，跳过本次刷新：%s", iid, exc)
            report.skipped.append(iid)
            report.lock_skipped.append(iid)
            continue
        except LifecycleError as exc:
            log.warning("刷新地址：实例 %s 更新失败，跳过：%s", iid, exc)
            report.skipped.append(iid)
            continue
        new_lan = entry["lanUrl"]
        new_host = lan_url_host(new_lan)
        report.refreshed.append(
            RefreshedInstance(
                instance_id=iid,
                old_host=old_host,
                new_host=new_host,
                lan_url=new_lan,
                route_url=entry.get("routeUrl"),
                drifted=(old_host != new_host),
            )
        )
        if old_host != new_host:
            registry.add_event(
                iid,
                "access",
                f"刷新访问地址：lanUrl {old_lan or '(空)'} → {new_lan or '(无 LAN IP)'}",
            )
            log.info("实例 %s 地址已刷新：%s → %s", iid, old_lan, new_lan)
    log.info(
        "地址刷新完成：当前 LAN IP=%s，刷新 %d 个实例（其中 %d 个地址漂移）",
        lan_ip or "(无)",
        len(report.refreshed),
        report.drifted_count,
    )
    if instance_ids is None:
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(config):
            report.caddy_reloaded, report.caddy_reload_error = sync_visibility_model_routes(
                workspace, config, registry
            )
        else:
            report.caddy_reloaded, report.caddy_reload_error = sync_caddy_tls_bind(workspace, config, lan_ip)
    return report


_CADDY_HTTPS_BIND = re.compile(r"https://(\[[^\]]+\]|[^,\s/:]+):(\d+)")
_LOOPBACK_HTTPS_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})


def caddyfile_tls_hosts(text: str, ports: set[int]) -> dict[int, set[str]]:
    """读取指定 HTTPS 端口的主机名（IPv6 保留 URL 方括号）。"""
    hosts_by_port: dict[int, set[str]] = {}
    for host, port_s in _CADDY_HTTPS_BIND.findall(text):
        port = int(port_s)
        if port in ports:
            hosts_by_port.setdefault(port, set()).add(host)
    return hosts_by_port


def caddyfile_tls_bind_stale(
    text: str, lan_ip: str | None, ports: set[int], *, extra_hosts: list[str] | None = None
) -> bool:
    """主 Caddyfile 的 HTTPS 主机集合是否与当前入口地址不符。

    只看 ``ports`` 里的端口（别名入口与管理面），并且**逐端口**判断：某个端口
    已经出现当前 LAN IP，不能抵消另一个端口仍只绑回环或仍绑旧 IP。没有任何
    HTTPS 站点块时不算陈旧（明文 ``:port`` 块不绑 LAN IP）。某一端口完全没有
    HTTPS 地址时跳过该端口。
    """
    from local_webpage_access.ports import format_http_host

    expected = {format_http_host(host) for host in (extra_hosts or [])}
    if lan_ip:
        expected.add(format_http_host(lan_ip))
    expected -= _LOOPBACK_HTTPS_HOSTS
    hosts_by_port = caddyfile_tls_hosts(text, ports)
    for hosts in hosts_by_port.values():
        lan_hosts = hosts - _LOOPBACK_HTTPS_HOSTS
        if lan_hosts != expected:
            return True
    return False


_VISIBILITY_FINGERPRINT_KEY = "visibility_private_evidence_fingerprint"


def _read_visibility_fingerprint(registry: Registry) -> str | None:
    try:
        row = registry._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (_VISIBILITY_FINGERPRINT_KEY,),
        )
    except Exception:  # noqa: BLE001
        return None
    if row is None:
        return None
    try:
        return str(row["value"])
    except Exception:  # noqa: BLE001
        return None


def _write_visibility_fingerprint(registry: Registry, fingerprint: str) -> None:
    try:
        with registry.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (_VISIBILITY_FINGERPRINT_KEY, fingerprint),
            )
    except Exception:  # noqa: BLE001
        pass


def sync_visibility_model_routes(
    workspace: Workspace,
    config: Config,
    registry: Registry | None = None,
) -> tuple[bool, str | None]:
    """新可见范围模型：按当前网络证据重编并应用路由清单。

    与旧模型 ``sync_caddy_tls_bind`` 不同，本路径统一走
    ``compile_workspace_routes_from_state`` + ``apply_route_plan``（经操作锁、
    运行配置核实与 ``visibility-routes.json`` 更新），默认 HTTP 与纯 Tailscale
    场景也会运行；网络证据与清单摘要均未变化时不触发 reload，避免重载风暴。
    """
    from local_webpage_access.visibility_runtime import uses_visibility_model
    from local_webpage_access.visibility_service import visibility_operation_lock

    def _run() -> tuple[bool, str | None]:
        if not uses_visibility_model(config):
            return False, None
        fresh = config
        try:
            from local_webpage_access.config import load_config

            disk = load_config(workspace)
            if getattr(disk, "visibility", None) is not None:
                fresh = disk
        except Exception:  # noqa: BLE001 — 磁盘配置损坏时保留调用方已验证配置
            fresh = config
        if not uses_visibility_model(fresh):
            return False, None
        own_registry = registry is None
        reg = registry
        if reg is None:
            from local_webpage_access.registry import Registry

            reg = Registry(workspace.db_path)
            reg.open()
        try:
            from local_webpage_access.visibility_apply import read_apply_state
            from local_webpage_access.visibility_routes import (
                RouteConflictError,
                compile_workspace_routes_from_state,
                write_route_manifest,
            )
            from local_webpage_access.visibility_sources import (
                evidence_fingerprint,
                reconcile_private_routes,
            )
            from local_webpage_access import lan_network, tailscale_network

            visibility = getattr(fresh, "visibility", None)
            net_fn = getattr(visibility, "application_lan_networks", None)
            networks = list(net_fn()) if callable(net_fn) else []
            try:
                candidates = lan_network.lan_candidates() or []
            except Exception:  # noqa: BLE001
                candidates = []
            if not networks:
                from local_webpage_access.visibility_sources import trusted_lan_networks

                with __import__("contextlib").suppress(Exception):
                    networks = trusted_lan_networks(candidates)
            # 工作区级默认网段与实例网卡异构时，个别实例的显式 lanNetworks
            # 覆盖也可能与本机接口匹配；合并活动实例覆盖参与路径核验，避免
            # reconcile 把合法实例 LAN 路由误判为失效并裁掉。最终路由仍由
            # compile_workspace_routes_from_state 按实例覆盖逐条裁决。
            try:
                from local_webpage_access.visibility_policy import normalize_lan_networks
                from local_webpage_access.visibility_store import get_instance_state

                identity_rows = reg._fetchall(
                    "SELECT instance_id FROM visibility_identities WHERE state = 'active'"
                )
                instance_networks: list[str] = []
                for identity_row in identity_rows:
                    state_view = (
                        get_instance_state(reg, str(identity_row["instance_id"])) or {}
                    )
                    override = state_view.get("lan_networks")
                    if override is None:
                        continue
                    try:
                        instance_networks.extend(normalize_lan_networks(list(override)))
                    except (TypeError, ValueError):
                        continue
                if instance_networks:
                    try:
                        networks = normalize_lan_networks(list(networks) + instance_networks)
                    except ValueError:
                        networks = sorted(set(networks) | set(instance_networks))
            except Exception:  # noqa: BLE001 — 身份表缺失时沿用工作区级网段
                pass
            try:
                grant_rows = reg._fetchall(
                    "SELECT DISTINCT scope FROM visibility_grants WHERE scope IN ('lan','tailscale') "
                    "AND status IN ('pending','active','revoking')"
                )
                scopes = [str(r["scope"]) for r in grant_rows]
            except Exception:  # noqa: BLE001
                scopes = []
            snapshot = tailscale_network.cached_tls_snapshot()
            try:
                from local_webpage_access.platform_detect import detect_platform

                platform = detect_platform()
            except Exception:  # noqa: BLE001
                platform = None
            runtime_path = (snapshot or {}).get("runtimePath") if isinstance(snapshot, dict) else None
            fp = evidence_fingerprint(
                lan_candidates=candidates,
                tailscale_snapshot=snapshot,
                platform=platform,
                runtime_path=runtime_path,
            )
            previous_fp = _read_visibility_fingerprint(reg)
            reconciliation = reconcile_private_routes(
                scopes,
                networks=networks,
                previous_fingerprint=previous_fp,
                current_fingerprint=fp,
                lan_candidates=candidates,
                tailscale_snapshot=snapshot,
                platform=platform,
                runtime_path=runtime_path,
            )
            from local_webpage_access.visibility_gateway_adapter import (
                filter_pending_candidate_routes,
            )

            revoked_scopes = set(reconciliation.get("revokedScopes") or [])

            def _compile_network_plan() -> Any:
                latest_cfg = load_config(workspace)
                try:
                    compiled = compile_workspace_routes_from_state(
                        workspace,
                        latest_cfg,
                        reg,
                        lan_evidence=candidates,
                        tailscale_snapshot=snapshot,
                    )
                except RouteConflictError as exc:
                    # 多网卡歧义只影响 LAN 入口本身；不得阻断已明确失效 Tailscale/
                    # 其他私网入口的安全收缩。先暂撤歧义 LAN 并继续撤回失效入口。
                    if "多个网卡/地址同时匹配已授权 LAN" not in str(exc):
                        raise
                    compiled = compile_workspace_routes_from_state(
                        workspace,
                        latest_cfg,
                        reg,
                        lan_evidence=candidates,
                        tailscale_snapshot=snapshot,
                        defer_ambiguous_lan=True,
                    )
                active_scopes = {
                    route.access_mode
                    for route in compiled.routes
                    if route.scope == "private"
                }
                partial_scopes = {
                    scope
                    for scope in revoked_scopes
                    if str((reconciliation.get("invalidReasons") or {}).get(scope) or "").endswith(
                        "_partial"
                    )
                }
                # 部分证据时保留编译器已逐实例确认的有效覆盖；完全未核实的
                # 范围仍按原语义撤回，不能借其他实例的合法路由整组放行。
                effective_revoked_scopes = revoked_scopes - (active_scopes & partial_scopes)
                if effective_revoked_scopes:
                    kept = [
                        route
                        for route in compiled.routes
                        if not (
                            route.scope == "private"
                            and route.access_mode in effective_revoked_scopes
                        )
                    ]
                    if len(kept) != len(compiled.routes):
                        from local_webpage_access.visibility_routes import (
                            RouteEntry,
                            RoutePlan,
                            validate_route_plan,
                        )

                        compiled = RoutePlan(
                            workspace_id=compiled.workspace_id,
                            routes=tuple(sorted(kept, key=RouteEntry.route_key)),
                            policy_revision=compiled.policy_revision,
                            warnings=compiled.warnings
                            + tuple(
                                f"已按网络证据自动撤回失效私网入口：{scope}"
                                for scope in sorted(effective_revoked_scopes)
                            ),
                        )
                        validate_route_plan(compiled)
                # BUG-1699：统一过滤待撤回的失败静态站点候选，避免网络刷新复活候选路由。
                return filter_pending_candidate_routes(workspace, compiled)

            plan = _compile_network_plan()
            state = read_apply_state(workspace) or {}
            plan_digest = plan.digest()
            digest_matches = (
                state.get("status") == "verified"
                and not state.get("block_reuse")
                and (
                    state.get("applied_digest") == plan_digest
                    or (
                        state.get("source_digest") == plan_digest
                        and previous_fp == fp
                    )
                )
            )
            from local_webpage_access.static_gateway import StaticGateway

            static = StaticGateway(workspace, fresh)
            if static.detect_backend() != "caddy":
                write_route_manifest(workspace, plan)
                _write_visibility_fingerprint(reg, fp)
                return False, None
            if not static._admin_alive():
                # 网关被用户关闭时不擅自拉起，也不改动当前磁盘主配置。
                _write_visibility_fingerprint(reg, fp)
                return False, None
            if digest_matches:
                # 证据指纹可能因控制面元数据刷新而变化；清单摘要与已核实配置一致时
                # 不触发 reload，避免 reload 风暴/状态分裂，仅更新指纹记录。
                _write_visibility_fingerprint(reg, fp)
                return False, None
            from local_webpage_access.visibility_apply import (
                GatewayApplyError,
                apply_route_plan,
            )

            # BUG-1700：通过 reload_plan 在网关锁内复核最新权威计划，并发停止/撤回时
            # 拒绝过期计划并按最新权威状态重编重试（最多 2 次）；同时兼容仅接收两参的旧测试桩。
            import inspect

            try:
                sig = inspect.signature(apply_route_plan)
                accepts_reload_plan = "reload_plan" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in sig.parameters.values()
                )
            except (TypeError, ValueError):
                accepts_reload_plan = True
            result: dict[str, Any] | None = None
            for attempt in range(3):
                try:
                    if accepts_reload_plan:
                        result = apply_route_plan(
                            static,
                            plan,
                            reload_plan=_compile_network_plan,
                        )
                    else:
                        result = apply_route_plan(static, plan)
                    break
                except GatewayApplyError as exc:
                    if getattr(exc, "stage", None) == "stale_plan" and attempt + 1 < 3:
                        plan = _compile_network_plan()
                        static.config = load_config(workspace)
                        continue
                    raise
            assert result is not None
            _write_visibility_fingerprint(reg, fp)
            return bool(result.get("ok")), None if result.get("ok") else str(result.get("error") or "")
        except Exception as exc:  # noqa: BLE001 — 刷新失败记录警告，不推翻已落盘地址刷新
            log.warning("可见范围路由重编/同步失败（可手动检查网关）：%s", exc)
            return False, str(exc)
        finally:
            if own_registry and reg is not None:
                reg.close()


    if getattr(workspace, "run", None) is None:
        return _run()
    with visibility_operation_lock(workspace):
        return _run()

def sync_caddy_tls_bind(
    workspace: Workspace, config: Config, lan_ip: str | None
) -> tuple[bool, str | None]:
    """同步在线 Caddy 的 LAN、WSL 额外入口和 Tailscale TLS 地址集合。

    返回 ``(是否已 reload, 失败说明)``。TLS 未开启、Caddy 未在跑、绑定已是当前
    IP 时返回 ``(False, None)``——不调用 ``reload_all``，因此不会把用户关掉的
    网关重新拉起。reload 失败只记警告，不回滚已经写好的 manifest。
    """
    from local_webpage_access.config import tls_enabled
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        # 新模型统一按清单重编（HTTP/HTTPS、LAN/Tailscale、换网/恢复都走同一路径）。
        return sync_visibility_model_routes(workspace, config)

    if not lan_ip or not tls_enabled(config):
        return False, None
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.static_gateway import StaticGateway

    try:
        gateway = StaticGateway(workspace, config)
        if gateway.detect_backend() != "caddy":
            return False, None
        main = gateway.main_config_path()
        if not main.is_file():
            return False, None
        try:
            text = main.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("读取主 Caddyfile 失败，跳过 TLS 绑定同步：%s", exc)
            return False, str(exc)
        ports = {int(config.gatewayTlsPort), int(config.managerTlsPort)}
        hosts, _foreign = gateway._tls_hosts(lan_ip=lan_ip)
        if not caddyfile_tls_bind_stale(text, lan_ip, ports, extra_hosts=hosts):
            return False, None
        if not gateway._admin_alive():
            log.info("TLS 入口地址已变但 Caddy 未在线，跳过 reload（不拉起已关闭的网关）")
            return False, None
        gateway.reload_all()
    except GatewayError as exc:
        log.warning(
            "TLS 入口地址变化后重载 Caddy 失败（可手动 lwa gateway on）：%s",
            exc,
        )
        return False, str(exc)
    except Exception as exc:  # noqa: BLE001 — 探测或 reload 失败不得推翻已落盘的地址刷新
        log.warning(
            "TLS 入口地址变化后重载 Caddy 失败（可手动 lwa gateway on）：%s",
            exc,
        )
        return False, str(exc)
    log.info("入口地址变化后已重载 Caddy（TLS 主机 %s）", ", ".join(hosts))
    return True, None


# ---- 访问可用性复核（G2 / G5）----------------------------------------------


def _http_get(
    url: str, *, timeout: float = _PROBE_TIMEOUT, ssl_context: ssl.SSLContext | None = None
) -> UrlProbe:
    """对 ``url`` 做 GET，返回 :class:`UrlProbe`（不抛异常）。

    W08：https URL 提供验证上下文（LWA internal CA 根证书 + 系统 CA）——
    错误证书按 UNREACHABLE/ERROR 呈现，绝不降级 verify=False。
    """
    probe = UrlProbe(url=url)
    # 实际请求带 __lwa_probe=1（不计入浏览量），UrlProbe 仍展示干净 URL
    req = urllib.request.Request(mark_probe_url(url), headers={"User-Agent": "lwa-access-review"})
    try:
        with urlopen_direct(req, timeout=timeout, ssl_context=ssl_context) as resp:
            probe.status_code = resp.status
            probe.content_type = _content_type(resp.headers)
            probe.ok = 200 <= resp.status < 300
            declared = _content_length(resp.headers)
            if declared is not None:
                # 有 Content-Length 就不必读正文：只关心“有没有实体”。
                # 也避免对声明了长度的流式响应做无界读取（BUG-1047）。
                probe.content_length = declared
                return probe
            body_len, reason = _consume_body_limited(resp, timeout=timeout)
            probe.content_length = body_len
            if reason == "TIMEOUT":
                probe.note = "TIMEOUT"
                # 已经开始输出的流式响应不是“空 200”，不能当作 API 路径缺失
                if probe.status_code == 200 and body_len == 0:
                    probe.content_length = 1
            elif reason == "BODY_LIMIT":
                probe.note = "BODY_LIMIT"
            elif reason == "ERROR":
                probe.note = "ERROR"
            return probe
    except urllib.error.HTTPError as exc:
        # 4xx/5xx 仍拿到响应头；尽量读 body 以补全 Content-Length（IMP-055 JSON 404）
        probe.status_code = exc.code
        probe.content_type = _content_type(exc.headers)
        body_len, reason = _consume_body_limited(exc, timeout=timeout)
        probe.content_length = _content_length(exc.headers) or body_len
        probe.note = f"HTTP {exc.code}"
        if reason == "BODY_LIMIT":
            probe.note = f"HTTP {exc.code} BODY_LIMIT"
        elif reason == "TIMEOUT":
            probe.note = f"HTTP {exc.code} TIMEOUT"
        probe.ok = 200 <= exc.code < 300
        return probe
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        probe.note = "REFUSED" if "refused" in str(reason).lower() else "UNREACHABLE"
        return probe
    except (TimeoutError, OSError) as exc:
        probe.note = "TIMEOUT" if "timed out" in str(exc).lower() else "UNREACHABLE"
        return probe
    except Exception:  # noqa: BLE001
        probe.note = "ERROR"
        return probe


def _content_length(headers: Any) -> int | None:
    """从响应头读 Content-Length（容忍缺失/非法）。"""
    if headers is None:
        return None
    try:
        val = headers.get("Content-Length")
    except Exception:  # noqa: BLE001
        return None
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _content_type(headers: Any) -> str | None:
    """从响应头读 Content-Type（去掉参数，容忍缺失）。"""
    if headers is None:
        return None
    try:
        val = headers.get("Content-Type")
    except Exception:  # noqa: BLE001
        return None
    if not val:
        return None
    return str(val).split(";", 1)[0].strip().lower() or None


def _is_wrong_asset_mime(path: str, probe: UrlProbe) -> bool:
    """绝对路径像静态资源，却返回 text/html（常见入口回落页）。"""
    if not probe.ok or not probe.content_type:
        return False
    if not _ASSET_EXT_RE.search(path.split("?", 1)[0]):
        return False
    return probe.content_type.startswith("text/html")


def _alias_resource_mismatch(
    path: str, absolute: UrlProbe, prefixed: UrlProbe
) -> tuple[bool, bool]:
    """判定 IMP-023：返回 ``(empty_200, alias_resource_mismatch)``。

    仅把「拿到了 HTTP 响应但仍异常」算 mismatch：空 200 / 4xx·5xx / 错误 MIME。
    连接级失败（TIMEOUT/REFUSED/UNREACHABLE、无 status_code）不算 IMP-023，
    避免瞬时网络抖动触发误 rebuild（BUG-399）。
    """
    prefixed_ok = prefixed.ok and (prefixed.content_length or 0) > 0
    if not prefixed_ok:
        return False, False
    empty_200 = absolute.ok and (absolute.content_length == 0)
    http_failed = absolute.status_code is not None and not absolute.ok
    wrong_mime = _is_wrong_asset_mime(path, absolute)
    return empty_200, bool(empty_200 or http_failed or wrong_mime)


def _extract_absolute_resources(html: str, *, limit: int = _MAX_SUBRESOURCES) -> list[str]:
    """从入口 HTML 抽样绝对路径资源（以 ``/`` 开头、非协议相对 ``//``）。"""
    seen: set[str] = set()
    out: list[str] = []
    for match in _ABS_RESOURCE_RE.finditer(html):
        path = match.group(1)
        if path in seen:
            continue
        seen.add(path)
        out.append(path)
        if len(out) >= limit:
            break
    return out


# ---- SPA 绝对路径资源结构化扫描（issue #10）--------------------------------
#
# 旧守卫复用上面的正则抽样（上限 6 条）做拦截判定，有三处缺陷：
# 1. 不认识别名前缀：按 --base=/<alias>/ 正确构建的 /<alias>/assets/… 也被当成
#    危险绝对路径，「推荐修复方案过不了守卫本身」；
# 2. 抽样阶段就截断：前 6 条恰好都是别名前缀资源、第 7 条才是 /assets/… 时漏报；
# 3. 不区分资源语义：canonical / favicon / 导航链接 404 不致命，却同样硬拦截。
# 结构化扫描器先完整解析、分类、过滤（别名前缀豁免按路径段边界），
# 展示样本的截断留给调用方，与探测预算（_MAX_SUBRESOURCES）解耦。

# 加载型 link rel 值：加载失败直接白屏/样式丢失，别名守卫硬拦截。
_LOAD_LINK_RELS = frozenset({"stylesheet", "modulepreload", "preload", "prefetch"})
# 提示型 link rel 值：仅影响 SEO / 图标 / 备选入口，别名下 404 不致命，只警告。
_WARN_LINK_RELS = frozenset(
    {"canonical", "icon", "shortcut", "apple-touch-icon", "alternate", "manifest", "author"}
)
# src 属性视为加载型的标签（图片/媒体/子文档等渲染必需资源）。
_LOAD_SRC_TAGS = frozenset({"img", "source", "video", "audio", "iframe", "embed", "track"})


@dataclass(frozen=True)
class SpaAbsoluteResourceScan:
    """入口 HTML 绝对路径资源扫描结果（issue #10：结构化分类）。

    * ``load_paths``：加载型资源（``script src``、stylesheet / modulepreload /
      preload 等 ``link``、``img`` 等媒体标签），别名下会白屏 -> 硬拦截；
    * ``warn_paths``：提示型引用（导航 ``a``、canonical、favicon 等），只警告。
    两个列表均已去重、且不截断（截断由调用方按展示需要再做）。
    """

    load_paths: tuple[str, ...] = ()
    warn_paths: tuple[str, ...] = ()


class _AbsoluteResourceCollector(HTMLParser):
    """结构化抽取 HTML 中 src=/href= 引用的绝对路径资源并按语义分类。

    用 :class:`html.parser.HTMLParser` 逐标签解析（而非全文正则），保证
    ``rel`` 与 ``href`` 无论先后顺序都能正确关联到同一个 ``<link>``。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._load: list[str] = []
        self._warn: list[str] = []
        self._seen_load: set[str] = set()
        self._seen_warn: set[str] = set()

    def _record(self, value: str | None, *, load: bool) -> None:
        # 绝对路径判定：单个 ``/`` 开头，排除协议相对 ``//cdn…``。
        if not value or not value.startswith("/") or value.startswith("//"):
            return
        bucket, seen = (self._load, self._seen_load) if load else (self._warn, self._seen_warn)
        if value not in seen:
            seen.add(value)
            bucket.append(value)

    def _record_srcset(self, value: str | None) -> None:
        # srcset="a.png 1x, /img/b.png 2x"：逐候选取 URL 部分。
        if not value:
            return
        for candidate in value.split(","):
            url = candidate.strip().split(" ")[0] if candidate.strip() else ""
            self._record(url, load=True)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script":
            self._record(attr.get("src"), load=True)
            return
        if tag == "link":
            href = attr.get("href")
            if not href:
                return
            rels = {r.lower() for r in attr.get("rel", "").split()}
            if rels & _LOAD_LINK_RELS:
                self._record(href, load=True)
            elif rels & _WARN_LINK_RELS:
                self._record(href, load=False)
            return
        if tag == "a" or tag == "area":
            self._record(attr.get("href"), load=False)
            return
        if tag == "base":
            # <base href> 改变相对路径解析基，语义偏导航，只警告不拦截。
            self._record(attr.get("href"), load=False)
            return
        if tag in _LOAD_SRC_TAGS:
            self._record(attr.get("src"), load=True)
            self._record_srcset(attr.get("srcset"))

    # <script src> 偶见自闭合写法，按开始标签同等处理即可。

    def result(self) -> SpaAbsoluteResourceScan:
        return SpaAbsoluteResourceScan(load_paths=tuple(self._load), warn_paths=tuple(self._warn))


def _alias_exempt(path: str, alias: str | None) -> bool:
    """按**路径段边界**判断 ``path`` 是否带 ``/{alias}`` 前缀（issue #10）。

    允许 ``/{alias}`` 与 ``/{alias}/...``（含查询串/锚点，比较前剥离）；
    ``/{alias}-other/...`` 前缀相同但段不同，**不**豁免。
    """
    if not alias:
        return False
    bare = path.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    prefix = f"/{alias}"
    return bare == prefix or bare.startswith(prefix + "/")


def scan_absolute_spa_resources(html: str, *, alias: str | None = None) -> SpaAbsoluteResourceScan:
    """结构化扫描入口 HTML 的绝对路径资源并按语义分类（issue #10）。

    先完整解析、分类（不截断），再按 ``alias`` 豁免 ``/{alias}`` /
    ``/{alias}/...`` 前缀资源（正确按 base path 构建的产物不应被拦截）；
    返回的两组路径由调用方自行决定展示样本数量，避免「先截断后过滤」漏报。
    """
    collector = _AbsoluteResourceCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001 -- 病态 HTML 不应让守卫崩溃，退回空结果
        log.warning("入口 HTML 解析失败，跳过结构化资源扫描（issue #10）")
        return SpaAbsoluteResourceScan()
    if alias is None:
        return collector.result()
    scan = collector.result()
    return SpaAbsoluteResourceScan(
        load_paths=tuple(p for p in scan.load_paths if not _alias_exempt(p, alias)),
        warn_paths=tuple(p for p in scan.warn_paths if not _alias_exempt(p, alias)),
    )


# 匹配 HTML / JS 中出现的绝对 API 路径模式（/api、/api/、/api/v1/、/api/v1/members 等）。
# 尾斜杠后允许 0 个字符，这样 fetch("/api/") 仍能识别为页面引用。
_API_PATH_RE = re.compile(r"""["'`](/api(?:/[^"'`\s]*)?)["'`]""", re.IGNORECASE)
# 匹配 const EP = "..." 这类把字面量直接赋给变量的形态（用于间接拼接过滤）。
_ASSIGNED_NAME_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*=\s*$")
# 匹配 HTML 中 <script src=...> 引用的脚本路径（绝对或相对），用于 fetch bundle
# 后再抽取其中的 API 路径（BUG-467：home-bookshelf 的 /api/v1/members 在 JS bundle 内）。
_JS_SRC_RE = re.compile(r"""<script\b[^>]*\bsrc\s*=\s*["']([^"']+\.js)["']""", re.IGNORECASE)
# 常见 API 根路径（即使 HTML 中未直接出现也值得探测）。
_DEFAULT_API_PATHS = ["/api/", "/api/v1/"]


def _extract_api_paths(html: str, *, limit: int = 6) -> list[str]:
    """从文本（入口 HTML 或 JS bundle）抽取绝对 API 路径（``/api/...``）。

    返回去重后的路径列表，最多 ``limit`` 条。**保留原始路径形式**：
    目录形（``/api/v1/``）保留尾部 ``/``；具体端点（``/api/v1/members``）
    不强制加尾部 ``/``——BUG-467 前把 ``/api/v1/members`` 探成
    ``/api/v1/members/`` 会因尾斜杠不匹配返回 404，漏报真实 mismatch。
    """
    seen: set[str] = set()
    out: list[str] = []
    for match in _API_PATH_RE.finditer(html):
        # BUG-843：``BASE + '/api/...'`` 拼接形态（含压缩产物 ``af="/alias/"+e``）
        # 中的字面量不是绝对路径证据——前端实际请求的是折叠后的带前缀路径，
        # 据裸字面量探测会误报错位。跳过紧邻 ``+`` 的拼接上下文。
        prefix_ctx = html[: match.start()].rstrip()
        if prefix_ctx.endswith("+"):
            continue
        path = match.group(1)
        # 模板插值里的静态片段不是完整路径（/api/${id} 形态）。
        if "${" in path:
            continue
        # BUG-1047：间接拼接同样不是绝对证据——
        #   const EP = "/api/v1/members"; fetch(P + EP);
        # 路径字面量赋给变量后作为 + 的右操作数，实际请求是 base + path。
        name_match = _ASSIGNED_NAME_RE.search(
            html[max(0, match.start() - 80) : match.start()]
        )
        if name_match and re.search(
            r"\+\s*" + re.escape(name_match.group(1)) + r"\b", html
        ):
            continue
        if path in seen:
            continue
        seen.add(path)
        out.append(path)
        if len(out) >= limit:
            break
    return out


def _extract_js_bundle_paths(html: str, *, limit: int = 4) -> list[str]:
    """从入口 HTML 抽取 ``<script src>`` 引用的站内 JS bundle 路径。

    返回去重后的路径列表（HTML 中书写的原样：绝对 ``/assets/x.js``、
    相对 ``./assets/x.js`` 或 ``assets/x.js``），最多 ``limit`` 条。
    外部（CDN）与内联引用在计数前即过滤（#49），不占样本名额。
    调用方据此拼装 URL fetch bundle 正文，再抽取其中的 ``/api/...``。
    """
    seen: set[str] = set()
    out: list[str] = []
    for match in _JS_SRC_RE.finditer(html):
        src = match.group(1).strip()
        if not src or src in seen:
            continue
        if classify_resource_ref(src)[0] != "same_origin":
            continue
        seen.add(src)
        out.append(src)
        if len(out) >= limit:
            break
    return out


_INLINE_REF_PREFIXES = ("data:", "blob:", "javascript:")


def classify_resource_ref(src: str, base_url: str = "/") -> tuple[str, str | None]:
    """判定 HTML 资源引用的类别，并解析出站内路径（#49 / PLN-052 S1-03）。

    返回 ``(kind, path)``：

    - ``inline``：``data:``、``blob:``、``javascript:`` 等不发起站内请求的引用，path 为 None；
    - ``external``：带 scheme 或 netloc 的跨站引用（含 ``//cdn.example/x.js``），path 为 None；
    - ``same_origin``：其余引用，path 为 ``urljoin(base_url, src)`` 的路径部分（不含查询串）；
    - ``invalid``：URL 无法解析的引用（无效 IPv6 host、异常 port 等），path 为 None。

    旧实现把 ``//cdn.example/x.js`` 当作站内路径 ``/cdn.example/x.js`` 去探测，
    且外部 CDN 脚本先占用样本名额。
    """
    raw = (src or "").strip()
    if not raw or raw.lower().startswith(_INLINE_REF_PREFIXES):
        return "inline", None
    try:
        parts = urlsplit(raw)
        _ = parts.port
    except ValueError:
        return "invalid", None
    if parts.scheme or parts.netloc:
        return "external", None
    return "same_origin", _fold_site_path(urlsplit(urljoin(base_url, raw)).path or "/")


def _fold_site_path(path: str) -> str:
    """规范为以 ``/`` 开头的站内路径，折叠 ``.``/``..`` 段（越过根的 ``..`` 丢弃）。

    ``urljoin`` 在根目录上解析 ``../x`` 会去掉前导 ``/``，故此处自行折叠。
    """
    segs: list[str] = []
    for seg in path.split("/"):
        if seg == "..":
            if segs:
                segs.pop()
        elif seg not in ("", "."):
            segs.append(seg)
    folded = "/" + "/".join(segs)
    if path.endswith("/") and segs:
        folded += "/"
    return folded


def _resolve_alias_aware_script_urls(
    src: str, *, path_alias: str | None
) -> tuple[str | None, str | None]:
    """别名感知的 script URL 解析（BUG-467 / CHK-186）。

    覆盖三种 HTML 写法，生成去重后的后端直连路径与带单前缀网关路径：

    | script src              | backend_path     | gateway_path              |
    |-------------------------|------------------|---------------------------|
    | ``/assets/app.js``      | ``/assets/...``  | ``/<alias>/assets/...``   |
    | ``./assets/app.js``     | ``/assets/...``  | ``/<alias>/assets/...``   |
    | ``/<alias>/assets/...`` | ``/assets/...``  | ``/<alias>/assets/...``   |

    已带别名前缀时先剥离再拼接，**永远不会**产生 ``/<alias>/<alias>/...``。
    非站内引用（外部 CDN、内联）返回 ``(None, None)``，调用方应跳过。
    """
    kind, clean = classify_resource_ref(src, base_url="/")
    if kind != "same_origin" or clean is None:
        return None, None
    if not path_alias:
        return clean, None
    alias = path_alias.strip("/")
    if not alias:
        return clean, None
    prefix = f"/{alias}"
    if clean == prefix or clean.startswith(prefix + "/"):
        backend = clean[len(prefix) :] or "/"
        if not backend.startswith("/"):
            backend = "/" + backend
    else:
        backend = clean
    gateway = f"{prefix}{backend}"
    return backend, gateway


def _is_javascript_content_type(content_type: str | None) -> bool:
    """仅把明确的 JavaScript MIME 当作 bundle（HTML SPA fallback 不算）。"""
    if not content_type:
        return False
    base = content_type.split(";", 1)[0].strip().lower()
    if base in {
        "application/javascript",
        "text/javascript",
        "application/x-javascript",
        "application/ecmascript",
        "text/ecmascript",
    }:
        return True
    return "javascript" in base


def _fetch_javascript(
    url: str, *, timeout: float = _PROBE_TIMEOUT, ssl_context: ssl.SSLContext | None = None
) -> str | None:
    """GET url，仅当 Content-Type 为 JavaScript 时返回正文；否则 None。

    FastAPI/SPA fallback 常对错误路径返回 ``text/html`` 200，若当 bundle
    解析会抽到入口页里的误导性 ``/api/...`` 或静默失败。
    BUG-726：https 入口候选须经证书验证上下文（http URL 自动忽略该参数）。
    """
    req = urllib.request.Request(mark_probe_url(url), headers={"User-Agent": "lwa-access-review"})
    try:
        with urlopen_direct(req, timeout=timeout, ssl_context=ssl_context) as resp:
            if not (200 <= resp.status < 300):
                return None
            if not _is_javascript_content_type(_content_type(resp.headers)):
                return None
            body, _reason = _read_text_limited(
                resp, timeout=timeout, max_bytes=_JS_MAX_BYTES
            )
            if body is None:
                return None
            return body.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def _read_json_body_chunks(resp: Any, *, max_bytes: int) -> bytes | None:
    read_chunk = getattr(resp, "read1", None) or resp.read
    chunks: list[bytes] = []
    size = 0
    while True:
        chunk = read_chunk(min(_OPENAPI_READ_CHUNK_BYTES, max_bytes + 1 - size))
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)
        size += len(chunk)
        if size > max_bytes:
            return None


def _abort_response_read(resp: Any) -> None:
    fp = getattr(resp, "fp", None)
    raw = getattr(fp, "raw", None)
    sock = getattr(raw, "_sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _consume_body_limited(
    resp: Any, *, timeout: float, max_bytes: int = _PROBE_BODY_MAX_BYTES
) -> tuple[int, str | None]:
    """读取并丢弃正文，返回 (已读字节数, 停止原因)（BUG-1047）。

    访问探针只需要“有没有实体”，不保留正文。单次 read 的 socket timeout
    会被持续到达的数据不断重置（SSE/日志流永不过期），因此与
    :func:`_read_json_body` 一样用守护线程 + 总时限，到期 shutdown socket。
    停止原因：None 正常读完、"TIMEOUT" 总时限内未读完、
    "BODY_LIMIT" 超过上限、"ERROR" 连接异常。
    """
    state = {"total": 0}
    outcome: list[str | None] = []

    def read_body() -> None:
        read_chunk = getattr(resp, "read1", None) or resp.read
        try:
            while state["total"] < max_bytes:
                chunk = read_chunk(
                    min(_OPENAPI_READ_CHUNK_BYTES, max_bytes - state["total"])
                )
                if not chunk:
                    outcome.append(None)
                    return
                state["total"] += len(chunk)
            outcome.append("BODY_LIMIT")
        except Exception as exc:  # noqa: BLE001
            outcome.append(
                "TIMEOUT"
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
                else "ERROR"
            )

    started = time.monotonic()
    worker = threading.Thread(target=read_body, name="lwa-probe-body", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        _abort_response_read(resp)
        return state["total"], "TIMEOUT"
    if time.monotonic() - started >= timeout:
        return state["total"], "TIMEOUT"
    return state["total"], (outcome[0] if outcome else None)


def _read_text_limited(
    resp: Any, *, timeout: float, max_bytes: int
) -> tuple[bytes | None, str | None]:
    """限时限量读取正文文本字节；超限返回已读前缀，超时返回 None。"""
    chunks: list[bytes] = []
    state = {"total": 0}
    outcome: list[str | None] = []

    def read_body() -> None:
        read_chunk = getattr(resp, "read1", None) or resp.read
        try:
            while state["total"] < max_bytes:
                chunk = read_chunk(
                    min(_OPENAPI_READ_CHUNK_BYTES, max_bytes - state["total"])
                )
                if not chunk:
                    outcome.append(None)
                    return
                chunks.append(chunk)
                state["total"] += len(chunk)
            outcome.append("BODY_LIMIT")
        except Exception as exc:  # noqa: BLE001
            outcome.append(
                "TIMEOUT"
                if isinstance(exc, TimeoutError) or "timed out" in str(exc).lower()
                else "ERROR"
            )

    started = time.monotonic()
    worker = threading.Thread(target=read_body, name="lwa-probe-text", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        _abort_response_read(resp)
        return None, "TIMEOUT"
    if time.monotonic() - started >= timeout:
        return None, "TIMEOUT"
    reason = outcome[0] if outcome else None
    if reason in ("TIMEOUT", "ERROR"):
        return None, reason
    return b"".join(chunks), reason


def _read_json_body(resp: Any, *, timeout: float, max_bytes: int) -> bytes | None:
    """限时限量读取正文；超限返回 None，调用方按 OpenAPI 不可用回退。"""
    content_length = resp.headers.get("Content-Length")
    if content_length is not None:
        try:
            if int(content_length) > max_bytes:
                return None
        except ValueError:
            pass

    result: list[bytes | None] = []

    def read_body() -> None:
        try:
            result.append(_read_json_body_chunks(resp, max_bytes=max_bytes))
        except Exception:  # noqa: BLE001
            result.append(None)

    started = time.monotonic()
    worker = threading.Thread(target=read_body, name="lwa-openapi-read", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        _abort_response_read(resp)
        return None
    if time.monotonic() - started >= timeout:
        return None
    return result[0] if result else None


def _fetch_json(
    url: str, *, timeout: float = _PROBE_TIMEOUT, ssl_context: ssl.SSLContext | None = None
) -> dict[str, Any] | None:
    """GET url，仅 2xx 且 JSON Content-Type 时解析对象；否则 None。

    IMP-070 二期：OpenAPI 关闭、认证拦截、HTML 回退、非法 JSON 都静默失败。
    不跟随 3xx：别名入口可能把 /openapi.json 重定向到同网关另一应用。
    正文限制为 1 MiB，读取共享总时限；超限同样按不可用回退。
    """
    req = urllib.request.Request(mark_probe_url(url), headers={"User-Agent": "lwa-access-review"})
    try:
        with urlopen_no_redirect(req, timeout=timeout, ssl_context=ssl_context) as resp:
            if not (200 <= resp.status < 300):
                return None
            if not _is_json_content_type(_content_type(resp.headers)):
                return None
            body = _read_json_body(resp, timeout=timeout, max_bytes=_OPENAPI_MAX_BYTES)
            if body is None:
                return None
            raw = body.decode("utf-8", "replace")
        data = json.loads(raw)
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


def _collect_api_paths(
    entry_html: str | None,
    *,
    host_port: int | None = None,
    entry_port: int | None = None,
    path_alias: str | None = None,
    fetch_text=None,
    entry_scheme: str = "http",
    entry_origin: str | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> list[str]:
    """汇总入口 HTML 及其引用 JS bundle 中的绝对 API 路径（BUG-467）。

    顺序：入口 HTML 中直接出现的 ``/api/...`` → 引用 JS bundle 正文中的
    ``/api/...``。HTML 为空时返回空列表（调用方用默认路径兜底）。

    bundle fetch 为 best-effort，候选经 :func:`_resolve_alias_aware_script_urls`
    生成并去重：

    1. 后端 ``host_port`` + backend_path（去别名前缀的真实资源路径）
    2. 别名入口 ``entry_port`` + gateway_path（单前缀，无双拼）

    仅 Content-Type 为 JavaScript 的响应才抽取 API（见 ``_fetch_javascript``）。
    """
    if not entry_html:
        return []
    # 延迟解析：默认走 JS Content-Type 校验；测试可注入 fetch_text 覆盖。
    # BUG-726：提供证书上下文时默认 fetch 绑定之（注入的 fetch_text 不受影响）。
    if fetch_text is None:
        fetch_text = (
            partial(_fetch_javascript, ssl_context=ssl_context)
            if ssl_context is not None
            else _fetch_javascript
        )
    api_paths = _extract_api_paths(entry_html)
    for src in _extract_js_bundle_paths(entry_html):
        backend_path, gateway_path = _resolve_alias_aware_script_urls(src, path_alias=path_alias)
        if backend_path is None:
            continue
        candidates: list[str] = []
        seen_urls: set[str] = set()
        if host_port is not None:
            url = f"http://127.0.0.1:{host_port}{backend_path}"
            if url not in seen_urls:
                seen_urls.add(url)
                candidates.append(url)
        entry_base = (
            entry_origin
            if entry_origin
            else (
                f"{entry_scheme}://127.0.0.1:{entry_port}"
                if entry_port is not None
                else None
            )
        )
        if entry_base and gateway_path:
            # BUG-726：别名入口候选跟随 entry_scheme（TLS 下 https+证书验证）；
            # host_port 候选保持 http——实例直连口本就明文（BUG-713 口径）。
            url = f"{entry_base}{gateway_path}"
            if url not in seen_urls:
                seen_urls.add(url)
                candidates.append(url)
        for url in candidates:
            bundle_text = fetch_text(url)
            if not bundle_text:
                continue
            for p in _extract_api_paths(bundle_text):
                if p not in api_paths:
                    api_paths.append(p)
    return api_paths


def _is_json_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    base = content_type.split(";", 1)[0].strip().lower()
    return base == "application/json" or base.endswith("+json") or "json" in base


def _is_html_content_type(content_type: str | None) -> bool:
    """IMP-070：识别 2xx 的 SPA 回退 HTML，避免把 index.html 当作 API 路由。"""
    if not content_type:
        return False
    base = content_type.split(";", 1)[0].strip().lower()
    return base in {"text/html", "application/xhtml+xml"}


def _is_empty_200(probe: UrlProbe) -> bool:
    """空 200 视为无实体响应；204 等成功码即使 0 字节也不算缺失。"""
    return probe.status_code == 200 and (probe.content_length or 0) == 0


def _is_missing_api_response(probe: UrlProbe) -> bool:
    return probe.status_code == 404 or _is_empty_200(probe)


_OPENAPI_HTTP_METHODS = frozenset(
    {"get", "put", "post", "delete", "patch", "head", "options", "trace"}
)


def _is_openapi_document(doc: Any) -> bool:
    """只接受三段数值的 OpenAPI 3.x.y 或 Swagger 2.0 版本值。"""
    if not isinstance(doc, dict):
        return False
    if "openapi" in doc:
        version = doc.get("openapi")
        return isinstance(version, str) and bool(
            re.fullmatch(r"3\.\d+\.\d+", version.strip())
        )
    version = doc.get("swagger")
    return isinstance(version, str) and version.strip() == "2.0"


def _parse_openapi_methods(doc: Any) -> dict[str, frozenset[str]]:
    """从 OpenAPI 文档提取具体 path → HTTP method 集合（IMP-070 二期）。

    含 ``{param}`` 的模板路径跳过：不能当作字面量去探测。非法文档返回空表。
    操作对象必须是 dict：``post: null`` 这类普通 JSON 不得当成规范。
    """
    if not _is_openapi_document(doc):
        return {}
    paths = doc.get("paths")
    if not isinstance(paths, dict):
        return {}
    base_path = ""
    if "openapi" not in doc:
        raw_base_path = doc.get("basePath", "")
        if not isinstance(raw_base_path, str) or (
            raw_base_path and not raw_base_path.startswith("/")
        ):
            return {}
        base_path = raw_base_path.rstrip("/")
    out: dict[str, frozenset[str]] = {}
    for path, item in paths.items():
        if not isinstance(path, str) or not path.startswith("/") or "{" in path:
            continue
        if not isinstance(item, dict):
            continue
        methods: set[str] = set()
        for key, operation in item.items():
            if str(key).lower() not in _OPENAPI_HTTP_METHODS:
                continue
            if not isinstance(operation, dict):
                continue
            methods.add(str(key).lower())
        if methods:
            out[f"{base_path}{path}"] = frozenset(methods)
    return out


def _openapi_lookup_path(path: str) -> str:
    """规范查找用路径：去掉 query/fragment，保留尾斜杠。"""
    return urlsplit(path).path or path


def _openapi_verbs_for(
    path: str, table: dict[str, frozenset[str]]
) -> frozenset[str] | None:
    """按字面路径查找 OpenAPI method；不折叠尾斜杠。"""
    return table.get(_openapi_lookup_path(path))


def _load_openapi_methods(
    config: Config,
    path_alias: str,
    *,
    host_port: int | None = None,
    ssl_context: ssl.SSLContext | None = None,
    entry_origin: str | None = None,
) -> dict[str, frozenset[str]]:
    """best-effort 拉取 OpenAPI：别名入口优先，失败再试容器直连口。"""
    entry_port = lan_entry_port(config)
    scheme = _entry_scheme_of(config)
    candidates: list[str] = []
    if entry_origin:
        candidates.append(f"{entry_origin}/{path_alias}/openapi.json")
    elif entry_port is not None:
        candidates.append(f"{scheme}://127.0.0.1:{entry_port}/{path_alias}/openapi.json")
    if host_port is not None:
        candidates.append(f"http://127.0.0.1:{host_port}/openapi.json")
    for url in candidates:
        doc = _fetch_json(url, ssl_context=ssl_context)
        if not doc:
            continue
        methods = _parse_openapi_methods(doc)
        if methods:
            return methods
    return {}


def _check_api_paths(
    rep: InstanceAccessReport,
    config: Config,
    path_alias: str,
    html: str | None,
    *,
    host_port: int | None = None,
    ssl_context: ssl.SSLContext | None = None,
    openapi_methods: dict[str, frozenset[str]] | None = None,
    entry_origin: str | None = None,
) -> None:
    """IMP-055：对照绝对 API 路径在别名入口根 vs 带前缀的可用性。

    调用方应保证 ``serving_mode == container``（IMP-070）：共享静态站没有
    同源后端，API 对照没有判定对象。入口 HTML/JS bundle 未发现路径时仍用默认
    ``/api/`` ``/api/v1/`` 兜底，但默认路径只作 ℹ，不判错位。

    mismatch 判定（BUG-843 / IMP-070 收紧）：

    * **错位**：路径确实从入口 HTML/JS bundle 发现，入口根 404/空 200（或只拿到
      带正文的 2xx text/html 回退），且带前缀到达真实 API 路由（非 404、非空 200、
      且不是**带正文**的 2xx text/html SPA 回退；204/205 等无正文成功码即使带
      text/html 也视为路由存在）。
    * **默认兜底**：未发现路径时探测 ``/api/`` ``/api/v1/``；即使入口根缺失、
      带前缀可达，也只记 ℹ，不判错位、不升 WARN。页面明确写出的 ``/api/`` 仍对照。
    * **不确定**：入口根与带前缀都 404/空 200——GET 无法区分「路由不存在」
      与「该端点仅接受非 GET」，证据不足不计错位，仅记一条说明（不发 POST、
      不升 WARN）。OpenAPI 标明该 path 不含 GET **且两端实际 404** 时改为「预期」ℹ，
      不再标不确定。
    * 根返回 401/405/422 等非 2xx 响应说明绝对路由存在，不判错位；但带正文的
      2xx text/html 只是根站 catch-all/SPA 回退，不能当证据（与带前缀侧同口径）。
    * OpenAPI 只解释已探测路径的 method，不把规范里的其它 path 并入 discovered。
    """
    entry_port = lan_entry_port(config)
    _entry_scheme = _entry_scheme_of(config)
    if entry_origin is None:
        if entry_port is None:
            return
        entry_origin = f"{_entry_scheme}://127.0.0.1:{entry_port}"

    # BUG-467：先从入口 HTML + JS bundle 汇总 API 路径；都没有才用默认兜底。
    discovered = _collect_api_paths(
        html,
        host_port=host_port,
        entry_port=entry_port,
        path_alias=path_alias,
        entry_scheme=_entry_scheme,
        entry_origin=entry_origin,
        ssl_context=ssl_context,
    )
    from_default = not discovered
    api_paths = discovered if discovered else _DEFAULT_API_PATHS[:]
    if openapi_methods is None:
        openapi_methods = _load_openapi_methods(
            config,
            path_alias,
            host_port=host_port,
            ssl_context=ssl_context,
            entry_origin=entry_origin,
        )

    uncertain_paths: list[str] = []
    default_evidence_paths: list[str] = []
    html_fallback_paths: list[str] = []
    openapi_explained: list[tuple[str, frozenset[str]]] = []
    for api_path in api_paths[:5]:  # 最多探测 5 条（含具体端点）
        absolute = _http_get(
            f"{entry_origin}{api_path}", ssl_context=ssl_context
        )
        prefixed = _http_get(
            f"{entry_origin}/{path_alias}{api_path}",
            ssl_context=ssl_context,
        )
        # BUG-843：GET 的 404 不证明路由不存在（POST-only 端点同样 404）；
        # 任何非 404 响应都证明路由存在于该位置。空 200 仍视为缺失（网关无实体）；
        # 204/205 等成功码即使 0 字节也证明路由已到达。
        # IMP-070/BUG-1047：入口根的“带正文 2xx HTML”同样只是 SPA/站点回退，
        # 不能当作绝对 API 路由存在——与带前缀侧同口径，否则根站 catch-all 会
        # 吞掉该路径、漏报真实错位。
        abs_html_fallback = (
            absolute.ok
            and (absolute.content_length or 0) > 0
            and _is_html_content_type(absolute.content_type)
        )
        abs_missing = _is_missing_api_response(absolute) or abs_html_fallback
        # IMP-070：SPA/StaticFiles 回退常对未知路径返回 200 text/html，
        # 不能当作“API 路由存在”。401/403/405/422 等非 2xx 仍证明路由已到达。
        # 只有“带正文”的 2xx HTML 才是 SPA 回退：204/205 等无正文成功码即使
        # 带了 text/html Content-Type 也证明路由已到达（BUG-1047）。
        prefixed_html_fallback = (
            prefixed.ok
            and (prefixed.content_length or 0) > 0
            and _is_html_content_type(prefixed.content_type)
        )
        prefixed_route_exists = (
            prefixed.status_code is not None
            and prefixed.status_code != 404
            and not _is_empty_200(prefixed)
            and not prefixed_html_fallback
        )
        prefixed_missing = _is_missing_api_response(prefixed)
        # IMP-070：默认兜底路径证据不足，最多记 ℹ；只有从入口 HTML/JS bundle
        # 确实发现的绝对 API 路径才允许判错位。
        mismatch = abs_missing and prefixed_route_exists and not from_default
        uncertain = (not mismatch) and abs_missing and prefixed_missing
        verbs = _openapi_verbs_for(api_path, openapi_methods)
        # 「GET 404 为预期」只适用于两端实际 404，不能把 204 成功当缺失。
        explained = bool(
            absolute.status_code == 404
            and prefixed.status_code == 404
            and verbs is not None
            and "get" not in verbs
        )
        if explained:
            uncertain = False
        default_evidence = from_default and abs_missing and prefixed_route_exists
        html_fallback_evidence = (
            (not from_default) and abs_missing and prefixed_html_fallback
        )

        finding = ApiPathFinding(
            path=api_path,
            absolute=absolute,
            prefixed=prefixed,
            mismatch=mismatch,
            uncertain=uncertain,
        )
        rep.api_findings.append(finding)
        if mismatch:
            if absolute.status_code == 404:
                abs_desc = "返回 404"
            elif abs_html_fallback:
                abs_desc = (
                    f"返回 {absolute.status_code} 的 HTML 回退"
                    f"（{absolute.content_length or 0} 字节）"
                )
            else:
                abs_desc = "返回 200 但 0 字节"
            detail = (
                f"绝对 API 路径 {api_path} 在别名入口根{abs_desc}，"
                f"带前缀 /{path_alias}{api_path} 路由存在"
                f"（返回 {prefixed.status_code}，{prefixed.content_length or 0} 字节）"
            )
            rep.findings.append(
                f"IMP-055 API 路径错位：{detail}"
                "--前端 API 客户端需从 BASE_URL 派生请求路径"
                f"（如 /{path_alias}/api/v1），而非绝对 /api/v1"
            )
            if rep.status == "ok":
                rep.status = "warn"
        elif explained and not from_default:
            openapi_explained.append((api_path, verbs or frozenset()))
        elif uncertain and not from_default:
            uncertain_paths.append(api_path)
        elif default_evidence:
            default_evidence_paths.append(api_path)
        elif html_fallback_evidence:
            html_fallback_paths.append(api_path)

    if openapi_explained:
        bits = []
        for path, verbs in openapi_explained[:5]:
            method_text = "/".join(sorted(v.upper() for v in verbs)) or "非 GET"
            bits.append(f"{path}（仅 {method_text}）")
        rep.notes.append(
            "IMP-055 OpenAPI 标明 "
            + ", ".join(bits)
            + "——GET 404 为预期，不计错位"
        )
    if uncertain_paths:
        # #155：证据不足不计错位，也不升 WARN——记入 notes（INFO），不进 findings。
        rep.notes.append(
            "IMP-055 API 路径仅以 GET 探测无法判定（入口根缺失或只得到 HTML 回退，"
            "带前缀也返回 404/空 200，可能为仅接受非 GET 的端点）："
            + ", ".join(uncertain_paths[:5])
            + "——不确定，不计错位"
        )
    if default_evidence_paths:
        # IMP-070：默认兜底不是页面实际引用，证据不足，只作 INFO。
        rep.notes.append(
            "IMP-055 默认兜底路径在入口根缺失、带前缀可达："
            + ", ".join(default_evidence_paths[:5])
            + "——未从入口 HTML/JS 发现对应 API 引用，证据不足，仅提示、不计错位"
        )
    if html_fallback_paths:
        # IMP-070：带前缀 200 只是 SPA 回退 HTML，不能证明 API 路由存在。
        rep.notes.append(
            "IMP-055 绝对 API 路径的带前缀探测只得到 HTML 回退（非 API 路由）："
            + ", ".join(html_fallback_paths[:5])
            + "——未能证明路由存在，不计错位"
        )


def _detect_backend(gateway) -> str:
    """静默探测静态后端（不触发 detect_backend 的 warning 日志污染）。"""
    import shutil

    if gateway.config.staticGateway != "caddy":
        return "builtin"
    return "caddy" if shutil.which("caddy") else "builtin"


def _probe_listeners(ports: list[int]) -> dict[int, PortListener]:
    """best-effort：用 lsof 探测各端口监听进程（POSIX；Windows 返回空 pids）。

    返回 ``{port: PortListener}``；lsof 不可用时返回空 pids 的占位项（``ok=True``）。
    """
    result: dict[int, PortListener] = {p: PortListener(port=p) for p in ports}
    if shutil.which("lsof") is None:
        return result
    for port in ports:
        listener = result[port]
        try:
            proc = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if proc.returncode != 0:
            continue
        for line in proc.stdout.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 2:
                continue
            listener.pids.append(parts[1])
            listener.names.append(parts[0])
    return result


def review_access(workspace: Workspace, config: Config, registry: Registry) -> AccessReviewReport:
    """对每个实例的声明 URL 做真探活，返回结构化报告（G2 / G5）。

    逐实例探测（遵循复盘 §4.5 / §9）：

    1. **回环对照**：``http://127.0.0.1:<hostPort>/`` 必须通——区分「服务死了」
       与「仅 LAN URL 陈旧」。
    2. **LAN 探活**：声明 ``lanUrl`` 发 GET；其 host 与当前 :func:`resolve_lan_ip`
       不一致则标 ``lan_url_stale``（G1 漂移）。
    3. **别名入口**：声明 ``routeUrl`` 发 GET；解析入口 HTML 的绝对路径 ``src``/``href``，
       对照 ``127.0.0.1:entry + 绝对路径``（无别名前缀）与 ``routeUrl + 路径``（带前缀）。
       前者空 200 / 404 / 错误 MIME、后者有实体 → **IMP-023 别名资源错位**（WARN）。
    4. **端口监听**：best-effort lsof 列出 hostPort 监听者，供人工核对 builtin+caddy 双开。

    回环不通即 FAIL；LAN/别名问题为 WARN。
    """
    from local_webpage_access.static_gateway import StaticGateway

    lan_ip = resolve_lan_ip(config)
    gateway = StaticGateway(workspace, config)
    backend = _detect_backend(gateway)
    report = AccessReviewReport(
        lan_ip=lan_ip,
        backend=backend,
        static_gateway_port=lan_entry_port(config),
    )
    visibility_model = False
    visibility_snapshot: dict[str, Any] | None = None
    try:
        from local_webpage_access.visibility_runtime import uses_visibility_model

        visibility_model = uses_visibility_model(config)
    except Exception:  # noqa: BLE001
        visibility_model = False
    if visibility_model:
        try:
            from local_webpage_access.visibility_status import (
                build_visibility_probes,
                collect_visibility_snapshot,
            )

            probes = build_visibility_probes(
                workspace, config, registry, include_platform=True
            )
            visibility_snapshot = collect_visibility_snapshot(
                workspace,
                config=config,
                registry=registry,
                runtime_loader=probes.get("runtime_loader"),
                listener_checker=probes.get("listener_checker"),
                host_ports=probes.get("host_ports"),
                host_port_checker=probes.get("host_port_checker"),
                gateway_running=probes.get("gateway_running"),
                docker_checker=probes.get("docker_checker"),
                wsl_checker=probes.get("wsl_checker"),
                auto_detect_gateway=False,
            )
        except Exception as exc:  # noqa: BLE001
            visibility_snapshot = {"instances": {}, "notes": [f"可见范围状态核验失败：{exc}"]}
    rows = registry.list_instances()
    seen_ids: set[str] = set()
    for row in rows:
        iid = str(row.get("id") or "")
        seen_ids.add(iid)
        entry = None
        if isinstance(visibility_snapshot, dict):
            entry = (visibility_snapshot.get("instances") or {}).get(iid)
        report.instances.append(
            _review_instance(
                workspace,
                config,
                registry,
                row,
                lan_ip,
                gateway,
                backend,
                visibility_model=visibility_model,
                visibility_entry=entry,
                visibility_snapshot=visibility_snapshot,
            )
        )
    if visibility_model and isinstance(visibility_snapshot, dict):
        # 墓碑/孤儿公开入口不在 list_instances 中，也必须进入访问复核。
        for key, entry in (visibility_snapshot.get("instances") or {}).items():
            if str(key) in seen_ids or not isinstance(entry, dict):
                continue
            if not (
                entry.get("reservations")
                or entry.get("routes")
                or entry.get("possiblyPublic")
                or entry.get("unfinishedOperations")
                or entry.get("status")
                in (
                    "residual_public",
                    "retract_failed",
                    "retracted_pending",
                    "retracted_reserved",
                    "recovery_required",
                )
                or str(entry.get("identityState") or "") == "recovery_required"
            ):
                continue
            iid = str(entry.get("instanceId") or key)
            rep = InstanceAccessReport(instance_id=iid, runtime=None)
            _apply_visibility_review(
                rep,
                visibility_entry=entry,
                visibility_snapshot=visibility_snapshot,
            )
            if rep.status != "fail":
                rep.status = "warn" if rep.findings else "skip"
            report.instances.append(rep)
    return report


def _apply_visibility_review(
    rep: InstanceAccessReport,
    *,
    visibility_entry: dict[str, Any] | None,
    visibility_snapshot: dict[str, Any] | None,
) -> None:
    """把可见范围快照中的状态/风险归并到访问复核结果（新模型共用）。"""
    entry = visibility_entry or {}
    for warning in entry.get("addressWarnings") or []:
        rep.findings.append(str(warning))
    entry_status = str(entry.get("status") or "")
    if entry_status in (
        "retracted_pending",
        "retracted_reserved",
        "residual_public",
        "retract_failed",
    ):
        rep.findings.append(
            f"可见范围状态 {entry_status}：{entry.get('reason') or ''}"
        )
        if entry_status in ("residual_public", "retract_failed"):
            rep.status = "fail"
        elif rep.status != "fail":
            rep.status = "warn"
    elif entry.get("possiblyPublic") and entry_status != "effective":
        rep.findings.append(
            f"公网入口未确认清理或未核实生效：{entry.get('reason') or entry_status or 'unknown'}"
        )
        if rep.status != "fail":
            rep.status = "warn"
    if str(entry.get("identityState") or "active") == "recovery_required":
        rep.findings.append("实例可见范围身份处于 recovery_required 恢复态")
        rep.status = "fail"
    for operation_id in entry.get("unfinishedOperations") or []:
        rep.findings.append(f"存在未完成可见范围操作：{operation_id}")
        if rep.status != "fail":
            rep.status = "warn"
    authorized = entry.get("authorized") or {}
    public_grant = (
        authorized.get("public") if isinstance(authorized, dict) else None
    )
    active_public_port = (
        public_grant.get("listenPort") if isinstance(public_grant, dict) else None
    )
    active_public_host = (
        str(public_grant.get("listenHost") or "").strip("[]")
        if isinstance(public_grant, dict)
        else ""
    )
    for reservation in entry.get("reservations") or []:
        if str(reservation.get("purpose") or "") != "public":
            continue
        # 当前有效公开授权的端口保留属于正常占用，不报“未释放”。
        if (
            active_public_port is not None
            and str(reservation.get("port")) == str(active_public_port)
            and str(reservation.get("listenHost") or "").strip("[]")
            == active_public_host
        ):
            continue
        rep.findings.append(
            f"公网端口保留未释放：{reservation.get('port')}"
        )
        if rep.status != "fail":
            rep.status = "warn"
    if visibility_snapshot is None:
        rep.findings.append("可见范围状态快照缺失，不能确认公开入口状态")


def _review_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    row: dict[str, Any],
    lan_ip: str | None,
    gateway,
    backend: str,
    *,
    visibility_model: bool = False,
    visibility_entry: dict[str, Any] | None = None,
    visibility_snapshot: dict[str, Any] | None = None,
) -> InstanceAccessReport:
    """复核单个实例。"""
    from local_webpage_access.models import InstanceManifest

    iid = row["id"]
    rep = InstanceAccessReport(
        instance_id=iid,
        runtime=row.get("runtime"),
    )
    # W08：TLS 模式下对外 URL（lanUrl/routeUrl 为 https）的探活走证书验证
    from local_webpage_access.config import tls_enabled
    from local_webpage_access.static_gateway import make_https_ssl_context

    entry_ctx = make_https_ssl_context(workspace) if tls_enabled(config) else None
    manifest_path = workspace.app_manifest_path(iid)
    if not manifest_path.is_file():
        rep.status = "skip"
        rep.findings.append("无 manifest，跳过访问复核")
        return rep
    try:
        manifest = InstanceManifest.load(manifest_path)
    except Exception as exc:  # noqa: BLE001
        rep.status = "skip"
        rep.findings.append(f"manifest 读取失败：{exc}")
        return rep
    desired_state = (
        manifest.desiredState.value
        if hasattr(manifest.desiredState, "value")
        else manifest.desiredState
    )
    host_port, path_alias, _internal = _extract_host_port_alias(manifest, for_review=True)
    rep.host_port = host_port
    rep.path_alias = path_alias
    if visibility_model:
        # W08-1：新模型不得使用 manifest 里陈旧/未授权的直连 lanUrl/routeUrl；
        # 只采用统一状态核验服务根据当前授权与路由清单推导的地址。
        entry = visibility_entry or {}
        recommended = entry.get("recommendedUrls") or []
        private_urls = [
            u
            for u in recommended
            if str(u.get("kind") or "").startswith("private")
        ]
        rep.lan_url = next(
            (u.get("url") for u in private_urls if u.get("kind") == "private-lan"),
            None,
        )
        rep.route_url = next(
            (
                u.get("url")
                for u in private_urls
                if "仅别名路径" in str(u.get("note") or "")
            ),
            None,
        )
        _apply_visibility_review(
            rep,
            visibility_entry=visibility_entry,
            visibility_snapshot=visibility_snapshot,
        )
    elif manifest.network:
        rep.lan_url = manifest.network.lanUrl
        rep.route_url = manifest.network.routeUrl
    if desired_state == "stopped":
        if rep.status in ("fail", "warn"):
            return rep
        rep.status = "skip"
        rep.findings.append("实例 desiredState=stopped（已停用），跳过访问探测")
        return rep

    if host_port is None:
        rep.status = "skip"
        rep.findings.append("无 hostPort，跳过访问复核")
        return rep

    # 1. 回环对照（权威信号）：127.0.0.1:hostPort 必须通。
    localhost_probe = _http_get(f"http://127.0.0.1:{host_port}/")
    rep.localhost_probe = localhost_probe
    if not localhost_probe.ok:
        rep.findings.append(
            f"回环 127.0.0.1:{host_port}/ 不可达（{localhost_probe.note or '非 2xx'}）"
            "——服务未运行或网关未就绪"
        )
        rep.status = "fail"
        _fill_port_listener(rep, host_port)
        return rep

    # 2. 两个外部 URL 的地址来源与漂移判断；本机探活不代表独立客户端可达。
    probed_external_urls: set[str] = set()
    for label, url in (("lanUrl", rep.lan_url), ("routeUrl", rep.route_url)):
        if url and url in probed_external_urls:
            continue
        if url:
            probed_external_urls.add(url)
        host = lan_url_host(url)
        if not url:
            continue
        if not host:
            rep.findings.append(f"{label} 格式无效，请运行 `lwa access refresh` 更新")
        elif is_benchmark_ip(host):
            rep.findings.append(
                f"{label} 指向基准测试网段，不能作为 LAN 入口。"
                "请检查 `lwa access lan show`，选定可用地址后刷新。"
            )
        elif visibility_model:
            # 新模型地址来自已验证的路由清单，不按旧 manifest lan_ip 漂移口径重写。
            continue
        elif host not in ("127.0.0.1", "::1", "localhost") and not lan_ip:
            rep.findings.append(
                f"{label} host={host} 的当前来源无法确认；本机探活不能替代 LAN 客户端验证。"
                "请运行 `lwa access lan show` 查看候选或设置手工地址。"
            )
        elif lan_ip and host not in (lan_ip, "127.0.0.1", "::1", "localhost"):
            rep.findings.append(
                f"{label} host={host} 与当前 LAN IP={lan_ip} 不一致（地址漂移，"
                "运行 `lwa access refresh` 刷新）"
            )
        else:
            continue
        if label == "lanUrl":
            rep.lan_url_stale = True
    # 带别名的私网入口：lanUrl 与 routeUrl 是同一个 /<alias>/ 地址，只在别名入口处探一次。
    lan_probe_shared_with_route = (
        bool(path_alias)
        and bool(rep.route_url)
        and rep.lan_url == rep.route_url
    )
    if lan_url_host(rep.lan_url) and not lan_probe_shared_with_route:
        rep.lan_probe = _http_get(rep.lan_url, ssl_context=entry_ctx)
        if not rep.lan_probe.ok and not rep.lan_url_stale:
            rep.findings.append(
                f"lanUrl {rep.lan_url} 探活失败（{rep.lan_probe.note or '非 2xx'}）"
            )

    # 3. 别名入口 + SPA 子资源空 200 检测（IMP-023）。
    # I2：routeUrl 为空但仍有 path_alias（或磁盘别名元数据）时，用回环合成入口探测。
    # W07/W08：入口端口与 scheme 跟随 TLS 配置；回环入口探活同样验证证书
    from local_webpage_access.ports import entry_scheme, lan_entry_port

    entry_port = lan_entry_port(config)
    entry_scheme_now = entry_scheme(config)
    route_target = rep.route_url if lan_url_host(rep.route_url) else None
    visibility_entry_origin: str | None = None
    if visibility_model:
        # 新模型只使用已核验地址：优先已验证路由 origin，其次 loopbackUrl origin，
        # 不再假设固定 127.0.0.1:lan_entry_port 能命中别名入口。
        source_url = rep.route_url or (
            (visibility_entry or {}).get("loopbackUrl")
        )
        if source_url:
            parsed = urlsplit(str(source_url))
            if parsed.scheme and parsed.netloc:
                visibility_entry_origin = f"{parsed.scheme}://{parsed.netloc}"
    elif (
        not route_target
        and path_alias
        and entry_port is not None
    ):
        route_target = f"{entry_scheme_now}://127.0.0.1:{entry_port}/{path_alias}/"
    if route_target and path_alias:
        route_probe = _http_get(route_target, ssl_context=entry_ctx)
        rep.route_probe = route_probe
        if lan_probe_shared_with_route:
            rep.lan_probe = route_probe
        if not rep.route_url:
            # 合成探测：便于报告展示实际检查的 URL
            rep.route_url = route_target
            rep.findings.append(f"network.routeUrl 为空，已用别名元数据合成探测 {route_target}")
        if not route_probe.ok:
            rep.findings.append(
                f"routeUrl {route_target} 探活失败（{route_probe.note or '非 2xx'}）"
            )
        elif route_probe.content_length and route_probe.content_length > 0:
            _check_subresources(
                rep,
                config,
                path_alias,
                ssl_context=entry_ctx,
                entry_origin=visibility_entry_origin,
            )
            _check_port_direct_alias(rep, host_port, path_alias, route_target)
            # IMP-055：对照绝对 API 路径在别名入口根 vs 带前缀
            # 评审-组8：staticGatewayPort=None 时不再拼 :None URL（死路径）
            if visibility_model:
                entry_url = (
                    f"{visibility_entry_origin}/{path_alias}/"
                    if visibility_entry_origin
                    else None
                )
            else:
                entry_url = (
                    f"{entry_scheme_now}://127.0.0.1:{entry_port}/{path_alias}/"
                    if entry_port is not None
                    else None
                )
            entry_html = (
                _fetch_text(entry_url, ssl_context=entry_ctx)
                if entry_url is not None
                else None
            )
            # IMP-070：shared-static 没有同源后端，API 对照无判定对象；
            # 仍保留上面的 IMP-023 子资源与端口直达白屏检查。
            serving_mode = getattr(manifest.servingMode, "value", manifest.servingMode)
            if serving_mode == "container":
                # BUG-467：内部从别名入口前缀 fetch JS bundle 抽取 API 路径
                _check_api_paths(
                    rep,
                    config,
                    path_alias,
                    entry_html,
                    host_port=host_port,
                    ssl_context=entry_ctx,
                    entry_origin=visibility_entry_origin,
                )

    _fill_port_listener(rep, host_port)

    if rep.status != "fail":
        rep.status = "warn" if rep.findings else "ok"
    return rep


def _fill_port_listener(rep: InstanceAccessReport, host_port: int) -> None:
    """best-effort 填充 hostPort 监听者信息。"""
    listeners = _probe_listeners([host_port])
    listener = listeners.get(host_port)
    if listener and (listener.pids or listener.names):
        rep.port_listener = listener
        names = sorted(set(listener.names))
        if len(names) > 1:
            rep.findings.append(
                f"hostPort {host_port} 有多个监听进程（{', '.join(names)}）"
                "——疑似 builtin + caddy 双开，运行 `lwa gateway off` 再 `lwa gateway on`"
            )
            if rep.status == "ok":
                rep.status = "warn"


def _check_port_direct_alias(
    rep: InstanceAccessReport, host_port: int, path_alias: str, route_target: str
) -> None:
    """#156：端口直达入口的 HTML 若引用 ``/<alias>/`` 前缀资源，端口直达会白屏。

    这是按别名（方案 B，``VITE_BASE=/<alias>/``）构建的受支持形态，所以只写 INFO
    （``notes``）并给出正确入口，不升 WARN（与 #155 同口径：设计内行为不制造噪声）。
    相对 base（``base: './'``）或根 base 的产物端口根不引用别名前缀，不提示。
    """
    html = _fetch_text(f"http://127.0.0.1:{host_port}/")
    if not html:
        return
    prefix = f"/{path_alias}/"
    if not any(p.startswith(prefix) for p in _extract_absolute_resources(html)):
        return
    rep.port_direct_blank = True
    rep.notes.append(
        f"端口直达 :{host_port} 的入口 HTML 引用 {prefix} 前缀资源（应用按别名构建），"
        f"直接打开端口会白屏；请使用别名入口 {route_target}。"
        "如需端口直达与别名入口同时可用，应用应使用相对 base（Vite: base: './'）"
    )


def _check_subresources(
    rep: InstanceAccessReport,
    config: Config,
    path_alias: str,
    *,
    ssl_context: ssl.SSLContext | None = None,
    entry_origin: str | None = None,
) -> None:
    """解析别名入口 HTML，对照绝对路径 vs 带前缀子资源（IMP-023 / BUG-381）。"""
    entry_port = lan_entry_port(config)
    if entry_origin is None:
        if entry_port is None:
            return
        entry_origin = f"{_entry_scheme_of(config)}://127.0.0.1:{entry_port}"
    html = _fetch_text(f"{entry_origin}/{path_alias}/", ssl_context=ssl_context)
    if not html:
        return
    resources = _extract_absolute_resources(html)
    for path in resources:
        absolute = _http_get(f"{entry_origin}{path}", ssl_context=ssl_context)
        prefixed = _http_get(
            f"{entry_origin}/{path_alias}{path}", ssl_context=ssl_context
        )
        empty_200, mismatch = _alias_resource_mismatch(path, absolute, prefixed)
        finding = SubresourceFinding(
            path=path,
            absolute=absolute,
            prefixed=prefixed,
            empty_200=empty_200,
            alias_resource_mismatch=mismatch,
        )
        rep.subresources.append(finding)
        if mismatch:
            if empty_200:
                detail = (
                    f"绝对路径 {path} 在别名入口根返回 200 但 0 字节，"
                    f"带前缀 /{path_alias}{path} 有实体（{prefixed.content_length} 字节）"
                )
            elif not absolute.ok:
                code = absolute.status_code or absolute.note or "失败"
                detail = (
                    f"绝对路径 {path} 返回 {code}，"
                    f"带前缀 /{path_alias}{path} 有实体（{prefixed.content_length} 字节）"
                )
            else:
                detail = (
                    f"绝对路径 {path} 返回错误类型 "
                    f"{absolute.content_type or 'unknown'}，"
                    f"带前缀 /{path_alias}{path} 有实体（{prefixed.content_length} 字节）"
                )
            rep.findings.append(
                f"IMP-023 风险：{detail}——SPA 需构建时设相对 base（Vite: base: './'）"
            )
            if rep.status == "ok":
                rep.status = "warn"


def _fetch_text(
    url: str, *, timeout: float = _PROBE_TIMEOUT, ssl_context: ssl.SSLContext | None = None
) -> str | None:
    """GET url 返回响应正文文本；失败返回 None。

    BUG-179：带 ``__lwa_probe=1`` 探针标记，避免 access review / gateway on /
    rebuild 复检拉取别名入口 HTML 时被 pageviews 计为真实浏览（与 _http_get 一致）。
    W08：https URL 提供验证上下文（错误证书拒绝）。
    """
    req = urllib.request.Request(mark_probe_url(url), headers={"User-Agent": "lwa-access-review"})
    try:
        with urlopen_direct(req, timeout=timeout, ssl_context=ssl_context) as resp:
            if not (200 <= resp.status < 300):
                return None
            body, _reason = _read_text_limited(
                resp, timeout=timeout, max_bytes=_HTML_MAX_BYTES
            )
            if body is None:
                return None
            return body.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        return None


def instances_needing_rebuild(report: AccessReviewReport) -> list[str]:
    """G6：从复核报告收集建议 rebuild 的实例 ID（IMP-023 别名资源不匹配）。"""
    return list(report.needs_rebuild_ids)


def _alias_for_instance(report: AccessReviewReport, instance_id: str) -> str | None:
    """从复核报告取实例路径别名（用于 rebuild 后复检）。"""
    for rep in report.instances:
        if rep.instance_id == instance_id:
            if rep.path_alias:
                return rep.path_alias
            if rep.route_url:
                parsed = parse_lan_url(rep.route_url)
                if parsed and (path := parsed.path.strip("/")):
                    return path.split("/")[0]
            return None
    return None


def instance_still_has_imp023(
    config: Config,
    *,
    path_alias: str,
    workspace: Workspace | None = None,
) -> bool:
    """rebuild 后简要复检：别名入口是否仍存在 IMP-023 别名资源不匹配。

    与 :func:`_check_subresources` 同口径；拉不到 HTML / 无绝对路径资源 → False
    （无法证明仍坏，不当作 still_imp023）。

    BUG-712：入口 scheme/端口跟随 TLS 配置，https 入口走证书验证——否则
    明文打 https 端口必失败，G6 防假绿复检在 TLS 部署下恒为"通过"。
    """
    entry_port = lan_entry_port(config)
    if entry_port is None or not path_alias:
        return False
    scheme = _entry_scheme_of(config)
    ssl_ctx: ssl.SSLContext | None = None
    if scheme == "https" and workspace is not None:
        from local_webpage_access.static_gateway import make_https_ssl_context

        ssl_ctx = make_https_ssl_context(workspace)
    html = _fetch_text(f"{scheme}://127.0.0.1:{entry_port}/{path_alias}/", ssl_context=ssl_ctx)
    if not html:
        return False
    resources = _extract_absolute_resources(html)
    if not resources:
        return False
    for path in resources:
        absolute = _http_get(f"{scheme}://127.0.0.1:{entry_port}{path}", ssl_context=ssl_ctx)
        prefixed = _http_get(
            f"{scheme}://127.0.0.1:{entry_port}/{path_alias}{path}",
            ssl_context=ssl_ctx,
        )
        _, mismatch = _alias_resource_mismatch(path, absolute, prefixed)
        if mismatch:
            return True
    return False


def maybe_rebuild_after_review(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    report: AccessReviewReport,
    *,
    rebuild_if_needed: bool = False,
    rebuild_fn: Callable[..., Any] | None = None,
) -> RebuildAfterReviewReport:
    """G6：按复核结果决定是否自动 rebuild，并在成功后复检 IMP-023。

    * ``rebuild_if_needed=False``（默认）：只返回候选列表，``skipped=True``，不执行重建。
    * ``rebuild_if_needed=True``：对候选依次调用 ``rebuild_instance``（或注入的
      ``rebuild_fn``）；调用成功后再对该实例别名入口做 IMP-023 复检——仍命中则
      ``still_imp023=True``（避免「rebuild 成功但产物未变」假绿）。
    """
    candidates = instances_needing_rebuild(report)
    out = RebuildAfterReviewReport(candidates=candidates)
    if not rebuild_if_needed:
        out.skipped = True
        return out
    if not candidates:
        return out
    if rebuild_fn is None:
        from local_webpage_access.lifecycle import rebuild_instance

        rebuild_fn = rebuild_instance
    for iid in candidates:
        try:
            rebuild_fn(workspace, config, registry, iid)
        except Exception as exc:  # noqa: BLE001 — 单实例失败不阻断其余
            out.results.append(RebuildActionResult(instance_id=iid, ok=False, error=str(exc)))
            log.warning("G6：自动 rebuild %s 失败：%s", iid, exc)
            continue
        alias = _alias_for_instance(report, iid)
        still = False
        if alias:
            try:
                still = instance_still_has_imp023(config, path_alias=alias, workspace=workspace)
            except Exception as exc:  # noqa: BLE001 — 复检失败不掩盖 rebuild 成功
                log.warning("G6：rebuild 后复检 %s 失败（不阻断）：%s", iid, exc)
                still = False
        out.results.append(RebuildActionResult(instance_id=iid, ok=True, still_imp023=still))
        if still:
            log.warning(
                "G6：已 rebuild %s 但 IMP-023 仍命中（需固化 Vite base: './'）",
                iid,
            )
        else:
            log.info("G6：因 IMP-023 已自动 rebuild %s，复检通过", iid)
    return out


def format_rebuild_advice(
    report: AccessReviewReport,
    *,
    rebuild_report: RebuildAfterReviewReport | None = None,
) -> str:
    """渲染 G6「建议重建 / 自动重建结果」段。"""
    lines: list[str] = []
    candidates = instances_needing_rebuild(report)
    api_mismatch_ids = [r.instance_id for r in report.instances if r.has_api_mismatch]
    # BUG-468：提前返回必须同时排除 API 路径错位，否则 API-only mismatch
    # （无静态资源重建候选）会被吞掉、不输出建议。
    has_rebuild_results = bool(rebuild_report and rebuild_report.results)
    if not candidates and not has_rebuild_results and not api_mismatch_ids:
        return ""
    lines.append("── 构建兼容（G6 / IMP-023）──")
    if rebuild_report is not None and not rebuild_report.skipped:
        if not rebuild_report.candidates:
            lines.append("  无需 rebuild（未检出 IMP-023 资源错位）")
        for r in rebuild_report.results:
            if not r.ok:
                lines.append(f"  [FAIL] 自动 rebuild {r.instance_id} 失败：{r.error or '未知错误'}")
            elif r.still_imp023:
                lines.append(
                    f"  [WARN] rebuild {r.instance_id} 完成，但 IMP-023 仍命中"
                    "——需固化 Vite base: './'（或等价）后再次 rebuild；"
                    "仅重跑构建不会改绝对路径产物"
                )
            else:
                lines.append(f"  [OK  ] 已自动 rebuild {r.instance_id}，复检通过")
    elif candidates:
        lines.append(f"  建议 rebuild {len(candidates)} 个实例（别名下 SPA 绝对路径资源错位）：")
        for iid in candidates:
            lines.append(f"    · {iid}  →  lwa rebuild {iid}")
        lines.append(
            "  仅检查不重建；需要自动重建时加 --rebuild-if-needed"
            "（请先固化 Vite --base=/<alias>/ 等构建配置，否则 rebuild 后可能仍命中 IMP-023）"
        )
    else:
        # 无静态资源重建候选，但有 API 路径错位：仍需本段标题承载 API 建议
        lines.append("  无静态资源重建候选（未检出 IMP-023 绝对路径资源错位）")
    # IMP-055：API 路径错位提示
    if api_mismatch_ids:
        lines.append("")
        lines.append("── API 路径错位（IMP-055）──")
        lines.append(
            "  以下实例的绝对 API 路径（/api/...）在别名入口根返回空 200 或失败，"
            "带别名前缀时有响应。前端 API 客户端需从 BASE_URL 派生请求路径："
        )
        for iid in api_mismatch_ids:
            lines.append(f"    · {iid}")
        lines.append(
            "  方案 B：构建时设 --base=/<alias>/，API 客户端从 import.meta.env.BASE_URL 派生"
        )
    return "\n".join(lines)


def format_review_report(
    report: AccessReviewReport,
    *,
    rebuild_report: RebuildAfterReviewReport | None = None,
) -> str:
    """把访问复核报告渲染为人类可读文本。"""
    lines: list[str] = []
    lines.append("── 访问地址可用性复核 ──")
    lines.append(
        f"  当前 LAN IP：{report.lan_ip or '(无)'}"
        f"  后端：{report.backend}  别名入口端口：{report.static_gateway_port or '—'}"
    )
    if not report.instances:
        lines.append("  （无实例）")
    for rep in report.instances:
        tag = rep.status.upper()
        rebuild_mark = " ⚠需rebuild" if rep.needs_rebuild else ""
        lines.append(f"  [{tag:4}] {rep.instance_id}（runtime={rep.runtime or '—'}）{rebuild_mark}")
        if rep.host_port:
            lp = rep.localhost_probe
            lines.append(f"           回环 :{rep.host_port} → {_probe_brief(lp) if lp else '—'}")
        if rep.lan_url:
            stale = " ⚠ 地址漂移" if rep.lan_url_stale else ""
            lines.append(
                f"           lanUrl {rep.lan_url}{stale} → "
                f"{_probe_brief(rep.lan_probe) if rep.lan_probe else '未探'}"
            )
        if rep.route_url:
            lines.append(
                f"           routeUrl {rep.route_url} → "
                f"{_probe_brief(rep.route_probe) if rep.route_probe else '未探'}"
            )
        for sub in rep.subresources:
            if sub.alias_resource_mismatch:
                if sub.empty_200:
                    detail = f"绝对路径空 200，带前缀 {sub.prefixed.content_length} 字节"
                elif not sub.absolute.ok:
                    code = sub.absolute.status_code or sub.absolute.note or "失败"
                    detail = f"绝对路径 {code}，带前缀 {sub.prefixed.content_length} 字节"
                else:
                    detail = (
                        f"绝对路径错误类型 {sub.absolute.content_type or 'unknown'}，"
                        f"带前缀 {sub.prefixed.content_length} 字节"
                    )
                lines.append(f"           ⚠ {sub.path}：{detail}（IMP-023）")
        for apif in rep.api_findings:
            if apif.mismatch:
                if apif.absolute.ok and apif.absolute.content_length == 0:
                    detail = f"根路径空 200，带前缀 {apif.prefixed.content_length} 字节"
                else:
                    code = apif.absolute.status_code or apif.absolute.note or "失败"
                    detail = f"根路径 {code}，带前缀 {apif.prefixed.content_length} 字节"
                lines.append(f"           ⚠ {apif.path}：{detail}（IMP-055 API 错位）")
        if rep.port_listener and rep.port_listener.names:
            lines.append(f"           监听进程：{', '.join(sorted(set(rep.port_listener.names)))}")
        for f in rep.findings:
            lines.append(f"           · {f}")
        for n in rep.notes:
            lines.append(f"           ℹ {n}")
    lines.append("")
    n_fail = sum(1 for r in report.instances if r.status == "fail")
    n_warn = sum(1 for r in report.instances if r.status == "warn")
    lines.append(f"总体：{report.overall.upper()}（{n_fail} 失败，{n_warn} 警告）")
    advice = format_rebuild_advice(report, rebuild_report=rebuild_report)
    if advice:
        lines.append("")
        lines.append(advice)
    return "\n".join(lines)


def _probe_brief(probe: UrlProbe | None) -> str:
    if probe is None:
        return "—"
    if probe.status_code is not None:
        size = probe.content_length if probe.content_length is not None else "?"
        return f"{probe.status_code}（{size}B）"
    return probe.note or "失败"


__all__ = [
    "UrlProbe",
    "SubresourceFinding",
    "ApiPathFinding",
    "PortListener",
    "InstanceAccessReport",
    "AccessReviewReport",
    "RebuildActionResult",
    "RebuildAfterReviewReport",
    "RefreshedInstance",
    "RefreshReport",
    "caddyfile_tls_bind_stale",
    "record_lan_observation",
    "refresh_network_entries",
    "sync_caddy_tls_bind",
    "sync_visibility_model_routes",
    "review_access",
    "instances_needing_rebuild",
    "instance_still_has_imp023",
    "maybe_rebuild_after_review",
    "format_rebuild_advice",
    "format_review_report",
]
