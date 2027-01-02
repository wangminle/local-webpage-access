"""IMP-006：实例路径别名在线设置与清除（管理页 API / CLI 共用）。"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
import ssl
import urllib.error
import urllib.request
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin

from local_webpage_access.atomic_io import atomic_write_bytes
from local_webpage_access.config import Config
from local_webpage_access.errors import GatewayError, LifecycleError, RecognitionError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.models import (
    InstanceManifest,
    RouteMode,
    Runtime,
    StaticConfig,
    merge_network_entry,
)
from local_webpage_access.paths import Workspace, validate_path_alias
from local_webpage_access.ports import build_network_entry
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway

log = get_logger("path_alias")

# BUG-167：工作区级别名锁，串行化「查唯一性 → 写 manifest/子表/Caddy」全流程。
_ALIAS_LOCK_TIMEOUT = 30.0
_alias_thread_lock = threading.RLock()

# S2-05 / #58：别名活验证采样上限（原 6 条放宽到 20 条）。
_ALIAS_PROBE_LIMIT = 20


@dataclass(frozen=True)
class AliasProbeCoverage:
    """#58：别名活验证采样覆盖。

    * ``found``：入口 HTML 中发现的站内加载型资源引用总数（去重）；
    * ``checked``：实际参与探测的条数（≤ 上限）；
    * ``truncated``：found > checked（有引用因上限未探测）；
    * ``skippedExternal``：外部 / 内联 / 非法引用条数（不占样本名额，#49）。
    """

    checked: int = 0
    found: int = 0
    truncated: bool = False
    skippedExternal: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "checked": self.checked,
            "found": self.found,
            "truncated": self.truncated,
            "skippedExternal": self.skippedExternal,
        }


@dataclass(frozen=True)
class AliasLiveVerifyResult:
    """verify_alias_live 成功后的返回值（此前为 None，调用方忽略返回值）。"""

    coverage: AliasProbeCoverage = field(default_factory=AliasProbeCoverage)
    # S2-05 / D7：纯 API 契约（servesUi=false）——入口非 5xx 即通过，
    # 跳过 HTML 与资源探针，记 passed(api-only)。
    api_only: bool = False


@dataclass(frozen=True)
class PathAliasResult:
    instance_id: str
    alias: str | None
    route_url: str | None
    alias_entry_enabled: bool
    gateway_reloaded: bool
    unchanged: bool
    html_verified: bool = False
    html_warnings: tuple[str, ...] = ()
    live_verified: bool = False
    compat_check_skipped: bool = False
    rebuild_recommended: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "instanceId": self.instance_id,
            "alias": self.alias,
            "routeUrl": self.route_url,
            "aliasEntryEnabled": self.alias_entry_enabled,
            "gatewayReloaded": self.gateway_reloaded,
            "unchanged": self.unchanged,
            "htmlVerified": self.html_verified,
            "htmlWarnings": list(self.html_warnings),
            "liveVerified": self.live_verified,
            "compatCheckSkipped": self.compat_check_skipped,
            "rebuildRecommended": self.rebuild_recommended,
        }


def _current_alias(manifest: InstanceManifest) -> str | None:
    """读取当前别名（静态站点或容器实例，IMP-014 放开容器别名后两者共用）。"""
    static = manifest.static
    if static is not None and static.routeMode == RouteMode.NAME.value and static.routeHost:
        return static.routeHost
    container = manifest.container
    if (
        container is not None
        and container.routeMode == RouteMode.NAME.value
        and container.routeHost
    ):
        return container.routeHost
    return None


def _alias_recovery_path(workspace: Workspace, instance_id: str):
    """M19：别名跨文件变更的待恢复记录；成功提交后删除。"""
    return workspace.run / "alias-recovery" / f"{instance_id}.json"


def _read_alias_recovery(
    workspace: Workspace, instance_id: str
) -> dict[str, Any] | None:
    """读取别名待恢复记录；损坏文件按待恢复（pending）fail-closed 处理。"""
    path = _alias_recovery_path(workspace, instance_id)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "stage": "unreadable",
            "pending_recovery": True,
            "errors": [str(exc)],
        }
    if not isinstance(data, dict):
        return {
            "stage": "unreadable",
            "pending_recovery": True,
            "errors": ["别名待恢复记录结构非法"],
        }
    return data


def _write_alias_recovery(
    workspace: Workspace,
    instance_id: str,
    state: dict[str, Any],
    *,
    allow_pending: bool = False,
) -> None:
    path = _alias_recovery_path(workspace, instance_id)
    if not allow_pending:
        existing = _read_alias_recovery(workspace, instance_id)
        if isinstance(existing, dict) and existing.get("pending_recovery"):
            raise RecognitionError(
                f"实例 {instance_id} 存在未完成的别名待恢复记录，拒绝覆盖；请先完成恢复/核对",
                instance_id=instance_id,
            )
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {**state, "instance_id": instance_id, "updated_at": now_iso()}
    atomic_write_bytes(
        path,
        (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
    )


def _clear_alias_recovery(
    workspace: Workspace, instance_id: str, *, force: bool = False
) -> bool:
    path = _alias_recovery_path(workspace, instance_id)
    if not path.is_file():
        return True
    if not force:
        existing = _read_alias_recovery(workspace, instance_id)
        if isinstance(existing, dict) and existing.get("pending_recovery"):
            # M19：待恢复记录必须由恢复流程显式处理，成功路径不得顺手删除。
            return False
    with contextlib.suppress(OSError):
        path.unlink()
    return True


def _mark_alias_recovery_pending(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    state: dict[str, Any],
    *,
    failed_stage: str,
    errors: list[str],
) -> None:
    pending = {
        **state,
        "stage": "compensation_failed",
        "failed_stage": failed_stage,
        "pending_recovery": True,
        "compensation_errors": list(errors),
    }
    with contextlib.suppress(Exception):
        _write_alias_recovery(workspace, instance_id, pending, allow_pending=True)
    with contextlib.suppress(Exception):
        registry.add_event(
            instance_id,
            "path-alias",
            f"别名变更在 {failed_stage} 失败且补偿未完成，已标记待恢复："
            + "；".join(errors)[:240],
        )


def _restore_alias_manifest_and_registry(
    workspace: Workspace,
    registry: Registry,
    previous_manifest: InstanceManifest,
    *,
    previous_manifest_bytes: bytes | None,
    had_container_row: bool,
    had_static_row: bool,
) -> None:
    """按变更前快照恢复 manifest 与登记子表；任一步失败向上抛出供标记待恢复。"""
    mpath = workspace.app_manifest_path(previous_manifest.id)
    if previous_manifest_bytes is not None:
        atomic_write_bytes(mpath, previous_manifest_bytes)
    if (
        previous_manifest.runtime == Runtime.DOCKER_COMPOSE
        and previous_manifest.container is not None
    ):
        if had_container_row:
            registry.upsert_container(previous_manifest.id, previous_manifest.container.model_dump())
        else:
            registry.delete_container(previous_manifest.id)
    else:
        if had_static_row:
            registry.upsert_static_site(
                previous_manifest.id,
                previous_manifest.static.model_dump() if previous_manifest.static else {},
            )
        else:
            registry.delete_static_site(previous_manifest.id)


def reject_alias_if_absolute_spa_assets(
    *,
    html: str | None,
    alias: str,
    instance_id: str,
) -> tuple[str, ...]:
    """入口 HTML 含**加载型**绝对路径资源时拒绝设别名（IMP-023 / IMP-055 硬拦截）。

    路径别名 ``handle_path`` 会去前缀；浏览器仍按 ``/assets/...`` 打到统一入口根，
    常见结果是空 200 / 白屏。能证明会挂时明确失败，避免「设置成功但打不开」。
    ``html`` 为空（探不到入口）时不拦截--无法证明不可用。

    issue #10 修复口径：

    * 结构化解析 HTML 标签后按语义分类--``script src`` / stylesheet /
      modulepreload 等加载型资源硬拦截；导航链接、canonical、favicon 等
      提示型引用仅警告（本函数返回警告路径列表，不拦截）；
    * 按**路径段边界**豁免 ``/{alias}`` 与 ``/{alias}/...`` 前缀资源：
      按 ``--base=/{alias}/`` 正确构建的产物可以通过守卫（此前守卫收到
      ``alias`` 却不参与判断，推荐的修复方案过不了守卫本身）；
      ``/{alias}-other/...`` 前缀相同但路径段不同，不豁免；
    * 先完整分类、过滤，再截断展示样本（此前抽样上限 6 先截断后过滤，
      前 6 条正确、第 7 条错误时漏报）。

    .. note:: IMP-055 撤销 docker-compose 豁免

        此前 BUG-465 曾为 docker-compose 追加全局 ``/assets`` 回退路由并跳过本守卫。
        IMP-055 收敛该回退（多实例争抢 ``/assets`` 且管不住 ``/api`` 与 Router），
        恢复对所有 runtime 的硬拦截。应用侧须按显式 base path 方案改造（方案 B）。

    Returns:
        提示型警告路径列表（导航 / canonical / favicon 等绝对路径引用）；
        空列表表示无警告或未拦截（``html`` 为空）。
    """
    if not html:
        return ()
    from local_webpage_access.access import scan_absolute_spa_resources

    scan = scan_absolute_spa_resources(html, alias=alias)
    if scan.warn_paths:
        sample = ", ".join(scan.warn_paths[:3])
        more = "…" if len(scan.warn_paths) > 3 else ""
        log.warning(
            "入口 HTML 含提示型绝对路径引用（别名 /%s/ 下可能 404，不拦截）：%s%s（实例 %s）",
            alias,
            sample,
            more,
            instance_id,
        )
    if not scan.load_paths:
        return scan.warn_paths
    sample = ", ".join(scan.load_paths[:3])
    more = "…" if len(scan.load_paths) > 3 else ""
    raise RecognitionError(
        f"入口 HTML 含未带别名前缀的加载型绝对路径资源（{sample}{more}），"
        f"设置路径别名 /{alias}/ 后浏览器会绕过别名加载这些资源，页面会白屏"
        f"（IMP-023 / IMP-055 / issue #10）。\n"
        f"解决方法（方案 B - 显式、可配置的 base path，选一）：\n"
        f"  1. 构建时设 --base=/{alias}/（Vite: vite build --base=/{alias}/），"
        f"产物资源路径形如 /{alias}/assets/…，可正常通过本守卫；"
        f"同步重建静态产物后重新设置别名；\n"
        f"  2. Vue Router 用 createWebHistory(import.meta.env.BASE_URL)，"
        f"前端 API 客户端从 BASE_URL 派生请求路径（如 /{alias}/api/v1）；\n"
        f"  3. 若无源码或无法重建（C 类），路径别名模型下无解，"
        f"请继续用 hostPort 端口直达。\n"
        f"注意：base: './' 可消除绝对资源路径但不推荐作为最终方案"
        f"（Router/API 仍需跟 BASE_URL）。",
        kind="content",
        instance_id=instance_id,
    )


def _fetch_entrypoint_html_for_alias_guard(
    *,
    workspace: Workspace,
    manifest: InstanceManifest,
    host_port: int | None,
) -> str | None:
    """best-effort 取入口 HTML，供设别名前的 IMP-023 守卫。

    优先 GET ``http://127.0.0.1:{hostPort}/``；静态站再尝试磁盘 ``index.html``。
    失败返回 ``None``（调用方不拦截）。
    """
    from local_webpage_access.access import _fetch_text

    if host_port is not None:
        html = _fetch_text(f"http://127.0.0.1:{host_port}/")
        if html:
            return html

    if manifest.runtime == Runtime.SHARED_STATIC:
        root = workspace.app_current(manifest.id)
        for candidate in (root / "index.html", root / "public" / "index.html"):
            if not candidate.is_file():
                continue
            try:
                return candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return None


def _gateway_port(config: Config) -> int | None:
    return config.staticGatewayPort


def _looks_like_html_body(body: bytes) -> bool:
    head = body[:256].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


class _AliasLiveProbeCollector(HTMLParser):
    """按文档顺序收集入口 HTML 的加载型资源引用（S2-05 / #58）。

    覆盖 ``script src``、stylesheet / modulepreload / preload 等加载型 ``link``、
    ``img`` 等媒体标签与 ``srcset``——相对路径资源同样参与别名活验证
    （浏览器在 /{alias}/ 下会按相对路径解析）。提示型引用（canonical /
    favicon / 导航）与 ``<base>`` 不收集：别名下 404 不致命。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.refs: list[str] = []
        self._seen: set[str] = set()

    def _record(self, value: str | None) -> None:
        if not value:
            return
        value = value.strip()
        if not value or value in self._seen:
            return
        self._seen.add(value)
        self.refs.append(value)

    def _record_srcset(self, value: str | None) -> None:
        if not value:
            return
        for candidate in value.split(","):
            piece = candidate.strip()
            if piece:
                self._record(piece.split(" ")[0])

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        from local_webpage_access.access import _LOAD_LINK_RELS, _LOAD_SRC_TAGS

        attr = {k.lower(): (v or "") for k, v in attrs}
        if tag == "script":
            self._record(attr.get("src"))
            return
        if tag == "link":
            rels = {r.lower() for r in attr.get("rel", "").split()}
            if rels & _LOAD_LINK_RELS:
                self._record(attr.get("href"))
            return
        if tag in _LOAD_SRC_TAGS:
            self._record(attr.get("src"))
            self._record_srcset(attr.get("srcset"))


def _collect_alias_live_probe_paths_with_coverage(
    html: str, alias: str, *, limit: int = _ALIAS_PROBE_LIMIT
) -> tuple[list[str], AliasProbeCoverage]:
    """收集别名入口下应可达的资源路径（/{alias}/...）并返回采样覆盖（#58）。

    统一走 S1-03 的 ``classify_resource_ref`` 分类：external / inline / invalid
    引用不占样本名额，计入 ``skippedExternal``；相对路径拼上别名前缀参与探测；
    绝对路径仅别名豁免（``/{alias}/...``）的参与探测。采样上限 20 条
    （``truncated`` 标记是否有引用因上限被跳过）。
    """
    from local_webpage_access.access import _alias_exempt, classify_resource_ref

    collector = _AliasLiveProbeCollector()
    try:
        collector.feed(html)
        collector.close()
    except Exception:  # noqa: BLE001 -- 病态 HTML 不应让活验证崩溃
        log.warning("别名活验证：入口 HTML 解析失败，跳过资源采样（%s）", alias)
        return [], AliasProbeCoverage()

    paths: list[str] = []
    seen_paths: set[str] = set()
    found = 0
    skipped_external = 0
    for src in collector.refs:
        kind, path = classify_resource_ref(src, base_url="/")
        if kind != "same_origin" or path is None:
            skipped_external += 1
            continue
        bare = path.split("?", 1)[0].split("#", 1)[0]
        if not bare or bare in seen_paths:
            continue
        if src.strip().startswith("/") and not _alias_exempt(bare, alias):
            # 不带前缀的绝对加载型资源：守卫（reject_alias_if_absolute_spa_assets）
            # 已先行拦截，这里不探测、也不计入 found。
            continue
        found += 1
        if len(paths) >= limit:
            continue
        seen_paths.add(bare)
        if not src.strip().startswith("/"):
            # 相对引用：浏览器在 /{alias}/ 下按相对路径解析，拼前缀探测。
            paths.append(f"/{alias}{bare}")
        else:
            paths.append(bare)
    coverage = AliasProbeCoverage(
        checked=len(paths),
        found=found,
        truncated=found > len(paths),
        skippedExternal=skipped_external,
    )
    return paths, coverage


def _collect_alias_live_probe_paths(
    html: str, alias: str, *, limit: int = _ALIAS_PROBE_LIMIT
) -> list[str]:
    """收集别名入口下应可达的资源路径（/{alias}/...）。上限 20 条（#58）。"""
    paths, _coverage = _collect_alias_live_probe_paths_with_coverage(html, alias, limit=limit)
    return paths


def _http_probe_alias_resource(
    url: str, *, timeout: float = 3.0, ssl_context: ssl.SSLContext | None = None
) -> tuple[bool, int | None, str | None, bytes]:
    """GET 别名下资源；返回 (ok, status, content_type, body_prefix)。

    W08：https 入口提供验证上下文（错误证书按失败呈现，不降级）。
    """
    from local_webpage_access.probe import mark_probe_url, urlopen_direct

    req = urllib.request.Request(  # noqa: S310 — 本机 loopback 活验证
        mark_probe_url(url),
        headers={"User-Agent": "lwa-alias-live-verify"},
    )
    try:
        with urlopen_direct(req, timeout=timeout, ssl_context=ssl_context) as resp:
            code = int(getattr(resp, "status", None) or resp.getcode())
            ctype = resp.headers.get("Content-Type", "")
            body = resp.read(4096)
            ok = 200 <= code < 400
            return ok, code, ctype, body
    except urllib.error.HTTPError as exc:
        return False, exc.code, exc.headers.get("Content-Type"), b""
    except OSError:
        return False, None, None, b""


def _classify_probe_failure(code: int | None) -> str:
    """S2-05 / D2：探测失败的故障分类。

    连接错误（code=None）、5xx、超时为 ``transient``（应用慢启动 / 临时故障，
    维持 issue #21 保留策略只告警）；其余（4xx 等）为 ``content``。
    """
    if code is None or code >= 500:
        return "transient"
    return "content"


def _raise_verify(
    message: str,
    *,
    kind: str,
    instance_id: str,
    coverage: AliasProbeCoverage | None = None,
) -> None:
    """构造并抛出带故障分类（与可选采样覆盖）的 RecognitionError。"""
    err = RecognitionError(message, kind=kind, instance_id=instance_id)
    if coverage is not None:
        err.alias_probe_coverage = coverage  # type: ignore[attr-defined]
    raise err


def _visibility_alias_probe_hosts(
    workspace: Workspace,
    config: Config,
    alias: str,
    instance_id: str,
    *,
    port: int,
    scheme: str,
) -> list[str]:
    """新模型别名实际监听的入口地址（LAN / Tailscale / 公网专用入口）。

    路径别名在新模型编译为私网/公网专用入口路由，只绑定真实网卡地址，
    回环 127.0.0.1 不再监听；旧模型无 visibility 段时保持原有回环探测。
    """
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        return []
    db_path = getattr(workspace, "db_path", None)
    if db_path is None or not db_path.is_file():
        return []
    try:
        from local_webpage_access.visibility_routes import compile_workspace_routes_from_state

        reg = Registry(db_path)
        try:
            # compile 会读取/初始化 workspace_id（必要时写入 workspace_meta），
            # 不能使用只读连接；新模型配置下 open() 不会触发旧库降级保护。
            reg.open()
            plan = compile_workspace_routes_from_state(workspace, config, reg)
        finally:
            reg.close()
    except Exception as exc:  # noqa: BLE001 — 无法编译时交给原有回环探测如实失败
        log.debug("别名活验证读取可见范围路由失败：%s", exc)
        return []
    hosts: list[str] = []
    for route in plan.routes:
        if alias not in route.aliases:
            continue
        route_instance = str(route.instance_id or "")
        if instance_id and route_instance and route_instance != str(instance_id):
            continue
        if route.protocol != scheme or int(route.listen_port) != int(port):
            continue
        host = str(route.listen_host).strip().strip("[]")
        if host and host not in hosts:
            hosts.append(host)
    return hosts


def verify_alias_live(
    config: Config,
    alias: str,
    *,
    entry_html: str | None,
    instance_id: str,
    workspace: Workspace | None = None,
    serves_ui: bool = True,
) -> AliasLiveVerifyResult:
    """别名入口与关键静态资源的活验证（CHK-252 第三批）。

    设置别名并 reload 后，通过统一网关端口请求 ``/{alias}/`` 及 HTML 中引用的
    JS/CSS；若资源返回 SPA HTML 兜底或不可达则失败。

    S2-05：失败按 :func:`_classify_probe_failure` 分类（content/transient），
    经 ``RecognitionError.kind`` 传出；成功返回 :class:`AliasLiveVerifyResult`
    （含采样覆盖）。``serves_ui=False``（契约 servesUi=false 的纯 API 服务，
    D7 / BUG-758）时入口返回任意非 5xx 即通过，跳过 HTML 与资源探针，
    结果记 ``passed(api-only)``。
    """
    from local_webpage_access.ports import entry_scheme, format_http_host, lan_entry_port

    port = lan_entry_port(config)
    if port is None:
        raise RecognitionError(
            "路径别名活验证需要启用别名入口端口"
            "（staticGatewayPort 或 gatewayTls 的 gatewayTlsPort）",
            instance_id=instance_id,
        )
    # W07/W08：TLS 模式下入口为 https 且探活走证书验证——错误证书即失败。
    scheme = entry_scheme(config)
    ssl_ctx: ssl.SSLContext | None = None
    if scheme == "https" and workspace is not None:
        from local_webpage_access.static_gateway import make_https_ssl_context

        ssl_ctx = make_https_ssl_context(workspace)
    candidate_hosts: list[str] = []
    if workspace is not None:
        candidate_hosts = _visibility_alias_probe_hosts(
            workspace, config, alias, instance_id, port=port, scheme=scheme
        )
    bases: list[str] = []
    for candidate_host in candidate_hosts:
        candidate_base = f"{scheme}://{format_http_host(candidate_host)}:{port}"
        if candidate_base not in bases:
            bases.append(candidate_base)
    if not bases:
        bases.append(f"{scheme}://127.0.0.1:{port}")
    attempts: list[tuple[str, str, tuple[bool, int | None, str | None, bytes]]] = []
    selected: tuple[str, str, tuple[bool, int | None, str | None, bytes]] | None = None
    for candidate_base in bases:
        candidate_url = f"{candidate_base}/{alias}/"
        probe_result = _http_probe_alias_resource(candidate_url, ssl_context=ssl_ctx)
        attempts.append((candidate_base, candidate_url, probe_result))
        probe_ok, probe_code = probe_result[0], probe_result[1]
        if probe_ok or (
            not serves_ui and probe_code is not None and probe_code < 500
        ):
            selected = (candidate_base, candidate_url, probe_result)
            break
    if selected is None:
        base, entry_url, (ok, code, ctype, body) = attempts[0]
    else:
        base, entry_url, (ok, code, ctype, body) = selected
    if not serves_ui:
        # D7 / BUG-758/836：纯 API 服务没有 HTML 入口——任何非 5xx 响应（含
        # 401/404 等鉴权或路由语义）即视为别名可用；连接失败与 5xx 仍按分类失败。
        if ok or (code is not None and code < 500):
            return AliasLiveVerifyResult(coverage=AliasProbeCoverage(), api_only=True)
    if not ok:
        _raise_verify(
            f"别名入口 {entry_url} 活验证失败（HTTP {code}）",
            kind=_classify_probe_failure(code),
            instance_id=instance_id,
        )
    if not body:
        _raise_verify(
            f"别名入口 {entry_url} 返回空响应（HTTP {code}）",
            kind="content",
            instance_id=instance_id,
        )
    if "html" not in (ctype or "").lower() and not _looks_like_html_body(body):
        _raise_verify(
            f"别名入口 {entry_url} 未返回 HTML（Content-Type={ctype!r}）",
            kind="content",
            instance_id=instance_id,
        )
    live_html = body.decode("utf-8", "replace")
    # BUG-678：始终以本次别名 HTTP 响应做守卫与探针；传入的直达 HTML 只能加严，
    # 不得覆盖实际入口（直达正常、别名仍引用 /assets/... 时会误盖章）。
    reject_alias_if_absolute_spa_assets(html=live_html, alias=alias, instance_id=instance_id)
    if entry_html:
        reject_alias_if_absolute_spa_assets(html=entry_html, alias=alias, instance_id=instance_id)
    html = live_html
    paths, coverage = _collect_alias_live_probe_paths_with_coverage(html, alias)
    for path in paths:
        url = urljoin(base + "/", path.lstrip("/"))
        rok, rcode, rctype, rbody = _http_probe_alias_resource(url, ssl_context=ssl_ctx)
        if not rok:
            _raise_verify(
                f"别名资源 {path} 活验证失败（HTTP {rcode}，URL {url}）",
                kind=_classify_probe_failure(rcode),
                instance_id=instance_id,
                coverage=coverage,
            )
        lower_path = path.lower()
        if lower_path.endswith((".js", ".mjs", ".css")) and _looks_like_html_body(rbody):
            _raise_verify(
                f"别名资源 {path} 返回了 HTML 而非静态文件（疑似 SPA 兜底），"
                f"页面在 /{alias}/ 下仍会白屏",
                kind="content",
                instance_id=instance_id,
                coverage=coverage,
            )
        if lower_path.endswith((".js", ".mjs")) and rctype and "html" in rctype.lower():
            _raise_verify(
                f"别名资源 {path} Content-Type 为 {rctype!r}（期望 script）",
                kind="content",
                instance_id=instance_id,
                coverage=coverage,
            )
    return AliasLiveVerifyResult(coverage=coverage)


def _alias_previously_verified(manifest: InstanceManifest, alias: str) -> bool:
    """issue #21：别名是否通过过至少一次活验证（标记匹配当前别名）。"""
    return bool(manifest.aliasLiveVerifiedAt and manifest.aliasLiveVerifiedFor == alias)


def _stamp_alias_guard(manifest: InstanceManifest, result: str) -> None:
    """记录别名内容守卫结果（passed / failed(...) / skipped(...)），不单独落盘。

    S2-05：同时清空最近失败原因与采样覆盖——新结果生效后旧失败信息不得残留
    （failed 路径在盖章后由调用方另行写入 error/coverage）。
    """
    manifest.aliasGuardCheckedAt = now_iso()
    manifest.aliasGuardResult = result
    manifest.aliasGuardError = None
    manifest.aliasProbeCoverage = None


def _persist_alias_guard(
    workspace: Workspace, instance_id: str, manifest: InstanceManifest, result: str
) -> None:
    _stamp_alias_guard(manifest, result)
    with contextlib.suppress(OSError):
        manifest.save(workspace.app_manifest_path(instance_id))


def maybe_verify_alias_after_start(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    *,
    skip_compat_check: bool = False,
    alias_fragment_preexisting: bool | None = None,
) -> bool:
    """实例首次 start 后对已配置别名补跑活验证（导入期未 running 时 deferred）。

    issue #21：活验证失败时的处置按「别名是否已被验证过」分流——

    - **已验证别名**（``aliasLiveVerifiedFor`` 标记匹配，或本轮 start 前
      别名片段已在盘——存量实例无标记但已跑过完整部署周期的旁证）：
      保留别名元数据与片段，仅记 warning 与事件，不抛错、不清除。
      应用慢启动 / 入口临时 5xx 不应静默摧毁用户配置的入口。
    - **deferred 别名**（导入期设置、从未验证、片段系本轮生成）：维持
      BUG-586 收敛行为——删除片段、清 manifest/registry 并抛错。
    """
    alias = _current_alias(manifest)
    if not alias:
        return False
    if skip_compat_check:
        # S2-05：显式跳过（--ignore-alias-guard / --skip-compat-check）记审计事件。
        _persist_alias_guard(workspace, instance_id, manifest, "skipped(显式跳过)")
        registry.add_event(
            instance_id,
            "path-alias",
            f"别名 /{alias}/ 守卫已跳过（--ignore-alias-guard / --skip-compat-check）",
        )
        return False
    gateway = StaticGateway(workspace, config)
    if gateway.detect_backend() != "caddy":
        # BUG-679：本次未跑活验证，不得沿用旧 passed。
        _persist_alias_guard(workspace, instance_id, manifest, "skipped(非 Caddy 后端)")
        return False
    host_port, _ = _resolve_host_port(manifest)
    html = _fetch_entrypoint_html_for_alias_guard(
        workspace=workspace, manifest=manifest, host_port=host_port
    )
    contract = getattr(manifest, "capabilityContract", None) or {}
    serves_ui = bool(contract.get("servesUi", True))
    try:
        outcome = verify_alias_live(
            config,
            alias,
            entry_html=html,
            instance_id=instance_id,
            workspace=workspace,
            serves_ui=serves_ui,
        )
    except RecognitionError as exc:
        hinted = _append_lwa_build_hint(exc, manifest, alias)
        # S2-05 / D2：故障分类。content 级 → failed(content)（命令退出码 4，
        # 由 CLI 据 aliasGuardResult 判定）；transient 维持 issue #21 保留策略。
        content_level = getattr(exc, "kind", None) != "transient"
        result_value = "failed(content)" if content_level else "failed(transient)"
        _stamp_alias_guard(manifest, result_value)
        manifest.aliasGuardError = (exc.message or str(exc))[:300]
        coverage = getattr(exc, "alias_probe_coverage", None)
        if coverage is not None:
            manifest.aliasProbeCoverage = coverage.to_dict()
        if _alias_previously_verified(manifest, alias) or alias_fragment_preexisting:
            log.warning(
                "实例 %s 别名 /%s/ 启动后活验证失败（%s）；"
                "别名此前已验证/已在用，保留别名配置，请检查应用入口",
                instance_id,
                alias,
                hinted,
            )
            registry.add_event(
                instance_id,
                "path-alias",
                f"别名 /{alias}/ 启动后活验证失败（已保留别名配置）：{str(hinted)[:200]}",
            )
            with contextlib.suppress(OSError):
                manifest.save(workspace.app_manifest_path(instance_id))
            return False
        _rollback_deferred_alias_after_failed_live_verify(
            workspace, config, registry, instance_id, manifest, host_port=host_port
        )
        raise hinted from exc
    except Exception as exc:  # noqa: BLE001
        if _alias_previously_verified(manifest, alias) or alias_fragment_preexisting:
            log.warning(
                "实例 %s 别名 /%s/ 启动后活验证异常（%s）；"
                "别名此前已验证/已在用，保留别名配置，请检查应用入口",
                instance_id,
                alias,
                exc,
            )
            registry.add_event(
                instance_id,
                "path-alias",
                f"别名 /{alias}/ 启动后活验证异常（已保留别名配置）：{str(exc)[:200]}",
            )
            _stamp_alias_guard(manifest, "failed(transient)")
            manifest.aliasGuardError = str(exc)[:300]
            with contextlib.suppress(OSError):
                manifest.save(workspace.app_manifest_path(instance_id))
            return False
        _rollback_deferred_alias_after_failed_live_verify(
            workspace, config, registry, instance_id, manifest, host_port=host_port
        )
        raise RecognitionError(
            f"别名 /{alias}/ 启动后活验证异常：{exc}",
            kind="transient",
            instance_id=instance_id,
        ) from exc
    # issue #21：验证通过即落标记，后续启动的活验证失败走「保留」分支。
    manifest.aliasLiveVerifiedAt = now_iso()
    manifest.aliasLiveVerifiedFor = alias
    # S2-05 / D7：纯 API 契约记 passed(api-only)；同时落采样覆盖与清空旧失败原因。
    # getattr 防御：单测可能 mock verify_alias_live 返回 None（旧签名无返回值）。
    api_only = bool(getattr(outcome, "api_only", False))
    _stamp_alias_guard(manifest, "passed(api-only)" if api_only else "passed")
    coverage = getattr(outcome, "coverage", None)
    if coverage is not None:
        manifest.aliasProbeCoverage = coverage.to_dict()
    manifest.aliasGuardError = None
    with contextlib.suppress(OSError):
        manifest.save(workspace.app_manifest_path(instance_id))
    registry.add_event(instance_id, "path-alias", f"别名 /{alias}/ 启动后活验证通过")
    return True


def _resolve_host_port(manifest: InstanceManifest) -> tuple[int | None, int | None]:
    """解析实例对外 hostPort / internalPort（静态站点或容器实例共用）。"""
    host_port: int | None = None
    internal_port: int | None = None
    if manifest.static is not None and manifest.static.hostPort is not None:
        host_port = manifest.static.hostPort
    if manifest.container is not None and manifest.container.hostPort is not None:
        host_port = host_port or manifest.container.hostPort
        internal_port = manifest.container.internalPort
    if manifest.network is not None:
        host_port = host_port or manifest.network.hostPort
        internal_port = internal_port or manifest.network.internalPort
    return host_port, internal_port


def _apply_manifest_alias(
    manifest: InstanceManifest,
    config: Config,
    alias: str | None,
) -> None:
    """写入 manifest.static（静态站点）或 manifest.container（容器，IMP-014）
    与 manifest.network（不持久化）。"""
    previous_alias = _current_alias(manifest)
    new_mode = RouteMode.NAME.value if alias else RouteMode.PORT.value
    # issue #21：换别名 / 清除别名时，旧别名的活验证标记随之失效。
    if manifest.aliasLiveVerifiedFor != alias:
        manifest.aliasLiveVerifiedAt = None
        manifest.aliasLiveVerifiedFor = None
        manifest.aliasGuardCheckedAt = None
        manifest.aliasGuardResult = None
        manifest.aliasGuardError = None
        manifest.aliasProbeCoverage = None
    if manifest.runtime == Runtime.DOCKER_COMPOSE:
        # IMP-014：容器别名写入 container.routeMode/routeHost，registry 容器表据此联动。
        if manifest.container is not None:
            manifest.container = manifest.container.model_copy(
                update={"routeMode": new_mode, "routeHost": alias}
            )
        # 别名跟随 + 宿主预构建（如 Python 容器内嵌 Vite 前端）：换别名后
        # effective_build_env() 派生的 VITE_BASE 已变化，自动置位 hostBuildPending，
        # 下次点击「重建」或 lwa rebuild 时直接按新别名重跑宿主预构建。
        if previous_alias != alias and manifest.buildBaseFromAlias:
            from local_webpage_access.host_build import configured_host_build

            if configured_host_build(manifest):
                manifest.hostBuildPending = True
    else:
        static = manifest.static or StaticConfig()
        manifest.static = static.model_copy(
            update={
                "routeMode": new_mode,
                "routeHost": alias,
            }
        )

    host_port, internal_port = _resolve_host_port(manifest)
    if host_port is not None:
        entry = build_network_entry(
            config,
            host_port,
            internal_port=internal_port,
            path_alias=alias,
            previous=manifest.network,
        )
        manifest.network = merge_network_entry(manifest.network, entry)
        return

    # 评审-组8：无 hostPort 且 network 为 None 的最小化 manifest 此前直接
    # AttributeError（非 LwaError，CLI 打裸 traceback）
    if manifest.network is None:
        from local_webpage_access.models import NetworkConfig as _NC

        manifest.network = _NC()
    if alias is None:
        manifest.network = manifest.network.model_copy(
            update={
                "routeMode": RouteMode.PORT.value,
                "routeHost": None,
                "routeUrl": None,
            }
        )
    else:
        manifest.network = manifest.network.model_copy(
            update={
                "routeMode": RouteMode.NAME.value,
                "routeHost": alias,
                "routeUrl": None,
            }
        )


def _rollback_alias_config(
    gateway: StaticGateway,
    instance_id: str,
    *,
    previous_alias: str | None,
    host_port: int | None,
    had_fragment: bool,
    previous_fragment: str | None,
    runtime: str | None = None,
) -> None:
    """Caddy reload 失败后恢复别名片段文件到变更前状态。"""
    path = gateway.ws.app_alias_config(instance_id)
    if had_fragment and previous_fragment is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(previous_fragment, encoding="utf-8")
    elif path.exists():
        path.unlink()
    elif previous_alias and host_port is not None:
        gateway.generate_alias_config(instance_id, previous_alias, host_port, runtime=runtime)


def _apply_gateway_alias(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    alias: str | None,
    host_port: int | None,
    *,
    previous_alias: str | None,
    runtime: str,
) -> tuple[bool, bool]:
    """运行中实例同步 Caddy 别名片段。返回 (alias_entry_enabled, gateway_reloaded)。

    旧模型须在 manifest/registry 落盘**之前**调用：reload 失败时回滚别名片段并抛
    :class:`GatewayError`，调用方不得持久化新别名。新模型在专用分支中先落盘，
    再通过统一清单同步与失败恢复，不经过这里的片段导入流程。

    静态站点（``runtime=shared-static``）仅在 ``gateway.is_enabled`` 时同步，
    与既有行为一致；容器实例（``runtime=docker-compose``，IMP-014）由 Docker
    托管进程、不经过 StaticGateway.enable，因此无 ``is_enabled`` 语义，只要
    Caddy 后端在线且 ``host_port`` 已知即生成别名片段（reverse_proxy hostPort）。
    """
    gateway = StaticGateway(workspace, config)
    backend = gateway.detect_backend()
    if host_port is None:
        return False, False
    if runtime == Runtime.SHARED_STATIC.value and not gateway.is_enabled(instance_id):
        return False, False

    if backend == "caddy":
        fragment_path = gateway.ws.app_alias_config(instance_id)
        had_fragment = fragment_path.is_file()
        previous_fragment = fragment_path.read_text(encoding="utf-8") if had_fragment else None
        try:
            if alias:
                gateway.generate_alias_config(instance_id, alias, host_port, runtime=runtime)
            else:
                gateway.remove_alias_config(instance_id)
            gateway.reload_all()
        except GatewayError:
            _rollback_alias_config(
                gateway,
                instance_id,
                previous_alias=previous_alias,
                host_port=host_port,
                had_fragment=had_fragment,
                previous_fragment=previous_fragment,
                runtime=runtime,
            )
            raise
        return bool(alias), True

    if alias:
        log.warning(
            "实例 %s 配置了路径别名 %s，但当前静态后端为 %s，别名入口未启用（仅通过端口 %s 访问）",
            instance_id,
            alias,
            backend,
            host_port,
        )
    gateway.remove_alias_config(instance_id)
    return False, False


def _alias_lock_path(workspace: Workspace):
    return workspace.run / "path-alias.lock"


@contextlib.contextmanager
def path_alias_lock(
    workspace: Workspace, *, timeout: float = _ALIAS_LOCK_TIMEOUT
) -> Iterator[None]:
    """工作区级路径别名互斥锁（BUG-167）。

    双层锁：进程内 ``RLock`` + 跨进程文件锁。须在 :func:`instance_lock` **之前**
    获取，避免与生命周期锁交叉死锁。
    """
    if not _alias_thread_lock.acquire(timeout=timeout):
        raise LifecycleError(f"路径别名锁等待超时（{timeout}s）")
    file_acquired = False
    fd: int | None = None
    lock_path = _alias_lock_path(workspace)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        ensure_lockable(fd)
        while True:
            try:
                try_acquire_exclusive(fd)
                write_lock_payload(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode())
                file_acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LifecycleError(f"路径别名锁被占用，等待超时（{timeout}s）")
                time.sleep(0.05)
        yield
    finally:
        if file_acquired and fd is not None:
            release_exclusive(fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        _alias_thread_lock.release()


def set_instance_path_alias(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    alias: str | None,
    *,
    skip_compat_check: bool = False,
    require_desired_alias: str | None = None,
) -> PathAliasResult:
    """设置或清除实例的路径别名 slug（IMP-006 静态站点 / IMP-014 容器实例）。

    BUG-167：持工作区别名锁 + 实例生命周期锁，并在锁内重新校验唯一性，
    避免并发「先查后写」写入重复别名或丢失 manifest 更新。

    ``skip_compat_check=True`` 跳过别名入口活验证（审计事件仍会记录）。
    ``require_desired_alias``：锁内重读后若期望别名已变（用户并发 clear），则中止。
    """
    from local_webpage_access.lifecycle import instance_lock
    from local_webpage_access.visibility_service import visibility_operation_lock

    if alias is not None:
        alias = alias.strip() or None

    with visibility_operation_lock(workspace):
        with path_alias_lock(workspace):
            with instance_lock(workspace, instance_id):
                return _set_instance_path_alias_locked(
                    workspace,
                    config,
                    registry,
                    instance_id,
                    alias,
                    skip_compat_check=skip_compat_check,
                    require_desired_alias=require_desired_alias,
                )


def _enrich_alias_rejection_with_findings(
    exc: RecognitionError,
    manifest: InstanceManifest,
) -> RecognitionError:
    """C.03（IMP-056 后置包）：IMP-055 拒绝原因后附加关联的预检 finding。

    只取 CHK-P03（绝对 API 路径 / 空 base 常量——与别名入口失效同族）且
    file 非空的 finding，按「预检线索」标注，最多 3 条。无关联 finding 时
    原样返回原异常（错误文案零变化）。**禁止**据此单独拒绝 alias——主错误
    仍来自 IMP-055 硬守卫。
    """
    findings = getattr(manifest, "compatibilityFindings", None) or []
    related = [
        f for f in findings if getattr(f, "checkId", "") == "CHK-P03" and getattr(f, "file", None)
    ]
    if not related:
        return exc
    # LwaError.__str__ 自带 [CODE] 前缀；拼接须用原始 message，避免双重前缀。
    lines = [
        exc.message or str(exc),
        "",
        "—— 预检线索（advisory，导入期静态扫描，不改变上述拒绝原因）——",
    ]
    for f in related[:3]:
        loc = f"{f.file}:{f.line}" if f.line else str(f.file)
        lines.append(f"  · {f.title}（{loc}）")
        lines.append(f"    修复建议：{f.fix}")
    if len(related) > 3:
        lines.append(f"  …另有 {len(related) - 3} 条，见 lwa doctor / 管理页")
    enriched = RecognitionError("\n".join(lines))
    enriched.context = dict(getattr(exc, "context", {}) or {})
    return enriched


def _append_lwa_build_hint(
    exc: RecognitionError,
    manifest: InstanceManifest,
    alias: str,
) -> RecognitionError:
    """DEV-132：Vite 前端实例的别名拒绝附加 LWA 侧最短解法。

    守卫方案 B 指向应用侧改造（改源码 / 本地重建）；对 shared-static 且
    stack 检出 Vite 的实例，LWA 自身即可完成「构建期注入 base」——
    manifest ``buildEnv`` 或 ``entry.build`` 注入 + rebuild；
    环境变量方式要求项目读取 VITE_BASE / BASE_URL / PUBLIC_URL 之一
    （BUG-984 起三个常见键同值注入）。仅提示，不改变拒绝判定；非 Vite 原样返回
    （错误文案零变化）。

    BUG-640：``buildBaseFromAlias`` 已开启时，构建期 ``effective_build_env()``
    会用当前已保存别名推导 ``VITE_BASE`` 并覆盖手动值——直接
    ``configure --build-env`` + rebuild 无法迁移到新 base，修复指引须先
    ``--no-follow-alias-base`` 关闭跟随，完成目标 base 构建与别名变更后再
    重新开启，否则指引本身会陷入重复失败。
    """
    if manifest.runtime not in (Runtime.SHARED_STATIC, Runtime.DOCKER_COMPOSE):
        return exc
    from local_webpage_access.host_build import configured_host_build
    from local_webpage_access.models import Kind

    stack_lower = {s.lower() for s in manifest.stack}
    has_host_build = bool(configured_host_build(manifest))
    if "vite" not in stack_lower and not manifest.buildBaseFromAlias and not has_host_build:
        return exc

    # LwaError.__str__ 自带 [CODE] 前缀；拼接须用原始 message。
    if manifest.runtime == Runtime.DOCKER_COMPOSE and manifest.kind == Kind.PYTHON:
        # BUG-685：开启跟随时 effective_build_env 仍用当前别名（无别名则 /）
        # 覆盖手动 VITE_BASE——直接 configure + rebuild 迁移不到目标 base，
        # 须复用「先关跟随 → 设目标 base → 重建切别名 → 恢复跟随」的顺序；
        # 同时也支持在管理页勾选「跳过兼容检查」保存新别名后立即重建（LWA 自动
        # 置位 hostBuildPending 并按新别名注入 VITE_BASE）。
        if manifest.buildBaseFromAlias:
            steps = [
                f"  · 管理页最简路径（推荐）：勾选「跳过兼容检查」保存新别名 /{alias}/，"
                "保存后管理页会自动触发「重建」（LWA 按新别名自动注入 "
                f"VITE_BASE=/{alias}/ 并重新执行前端构建，避免白屏）。",
                "  · 或在 CLI 按以下顺序无中断迁移：",
                f"  1. lwa configure {manifest.id} --no-follow-alias-base"
                f" --build-env VITE_BASE=/{alias}/"
                "（当前已开启别名跟随，手动 VITE_BASE 会被当前别名或 / 覆盖——"
                "先关跟随再设目标 base；buildEnv 整组替换，其他变量需一并传入）",
                (
                    f"  2. lwa rebuild {manifest.id} --host-build（执行宿主前端预构建并重建镜像）"
                    if has_host_build
                    else f"  2. lwa rebuild {manifest.id}（执行前端构建并复制产物）"
                ),
                f"  3. 重新设置别名 /{alias}/ 即可通过本守卫",
                f"  4. lwa configure {manifest.id} --follow-alias-base"
                "（迁移完成后重新开启跟随，后续构建按新别名推导 base）",
            ]
        else:
            steps = [
                f"  1. lwa configure {manifest.id} --build-env VITE_BASE=/{alias}/",
                (
                    f"  2. lwa rebuild {manifest.id} --host-build 后重新设置别名 /{alias}/"
                    if has_host_build
                    else "     （可选再加 --build-hook 'cd frontend && npm ci && npm run build'）"
                ),
                *(
                    []
                    if has_host_build
                    else [f"  2. lwa rebuild {manifest.id} 后重新设置别名 /{alias}/"]
                ),
            ]
        lines = [
            exc.message or str(exc),
            "",
            (
                "—— Python 容器前端（已配置 hostBuild 宿主预构建）——"
                if has_host_build
                else "—— Python 容器前端（Dockerfile 不会执行 manifest 里的构建命令字段）——"
            ),
            *(
                []
                if has_host_build
                else [
                    "  仅注入 VITE_BASE 不会改写已编译进镜像的静态产物。",
                    "  需要真实的前端构建及产物复制：源码须含 frontend/（或 web/、client/）"
                    "且具备 npm 锁文件与 build 脚本，LWA 会在 COPY 之后执行 "
                    "npm ci && npm run build；其余情况用 buildHooks 自定义。",
                ]
            ),
            *steps,
            "  预编译 backend/static 不会因环境变量自行带上别名前缀。",
        ]
        enriched = RecognitionError("\n".join(lines))
        enriched.context = dict(getattr(exc, "context", {}) or {})
        return enriched
    if manifest.buildBaseFromAlias:
        lines = [
            exc.message or str(exc),
            "",
            "—— Vite 构建配置（当前已开启别名跟随，手动 VITE_BASE 会被当前别名覆盖）——",
            f"  · 管理页最简路径（推荐）：勾选「跳过兼容检查」保存新别名 /{alias}/，"
            f"保存后管理页会自动触发「重建」（LWA 将按新别名自动注入 VITE_BASE=/{alias}/）。",
            f"  · 或在 CLI 按顺序迁移到 /{alias}/：",
            f"  1. lwa configure {manifest.id} --no-follow-alias-base"
            f" --build-env VITE_BASE=/{alias}/"
            "（先关跟随再设目标 base；buildEnv 整组替换，其他变量需一并传入；"
            "要求 vite.config 读 process.env.VITE_BASE）",
            f"  2. lwa rebuild {manifest.id}（产物资源将带 /{alias}/ 前缀）",
            f"  3. 重新设置别名 /{alias}/ 即可通过本守卫",
            f"  4. lwa configure {manifest.id} --follow-alias-base"
            "（迁移完成后重新开启跟随，后续构建按新别名推导 base）",
        ]
    else:
        lines = [
            exc.message or str(exc),
            "",
            "—— Vite 构建配置（环境变量方式需要项目配置配合）——",
            f"  选择下列方式后执行 lwa rebuild {manifest.id}：",
            f"  · lwa configure {manifest.id} --build-env VITE_BASE=/{alias}/"
            "（buildEnv 整组替换，其他变量需一并传入；要求 vite.config 读 process.env.VITE_BASE）",
            f'  · 或改 "entry": {{"build": "npm run build -- --base=/{alias}/"}}'
            "（仅适用于 build 脚本直接调用 Vite；entry.build 重扫时不保留）",
            f"  rebuild 后产物资源将带 /{alias}/ 前缀，重新设置别名即可通过本守卫。",
        ]
    enriched = RecognitionError("\n".join(lines))
    enriched.context = dict(getattr(exc, "context", {}) or {})
    return enriched


def _set_visibility_alias_locked(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    manifest: InstanceManifest,
    alias: str | None,
    *,
    current: str | None,
    host_port: int | None,
    html: str | None,
    html_verified: bool,
    html_warnings: tuple[str, ...],
    skip_compat_check: bool,
    release_failed_retraction: Any,
    release_completed_retraction: Any = None,
) -> PathAliasResult:
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import refresh_workspace_route_manifest

    pending_recovery = _read_alias_recovery(workspace, manifest.id)
    if isinstance(pending_recovery, dict) and pending_recovery.get("pending_recovery"):
        raise RecognitionError(
            f"实例 {manifest.id} 存在未完成的别名待恢复记录，拒绝覆盖；请先恢复/核对 {_alias_recovery_path(workspace, manifest.id)}",
            instance_id=manifest.id,
        )
    route_manifest_path = workspace.root / "static-gateway" / "visibility-routes.json"
    previous_route_manifest_bytes = (
        route_manifest_path.read_bytes() if route_manifest_path.is_file() else None
    )

    previous = manifest.model_copy(deep=True)
    mpath = workspace.app_manifest_path(manifest.id)
    previous_manifest_bytes = mpath.read_bytes() if mpath.is_file() else None
    had_container_row = registry.get_container(manifest.id) is not None
    had_static_row = registry.get_static_site(manifest.id) is not None
    recovery_state: dict[str, Any] = {
        "stage": "prepared",
        "old_alias": current,
        "target_alias": alias,
        "previous_manifest": (
            previous_manifest_bytes.decode("utf-8")
            if previous_manifest_bytes is not None
            else None
        ),
        "had_container_row": had_container_row,
        "had_static_row": had_static_row,
        "pending_recovery": False,
    }
    _write_alias_recovery(workspace, manifest.id, recovery_state)
    runtime = manifest.runtime.value
    gateway = StaticGateway(workspace, config)
    should_apply = bool(
        host_port is not None
        and gateway.detect_backend() == "caddy"
        and (runtime == Runtime.DOCKER_COMPOSE.value or gateway.is_enabled(manifest.id))
    )
    apply_attempted = False
    verified_digest = None

    def persist(value: InstanceManifest) -> None:
        value.save(mpath)
        registry.upsert_from_manifest(value)

    def update_stage(stage: str, **extra: Any) -> None:
        recovery_state.update(extra)
        recovery_state["stage"] = stage
        with contextlib.suppress(Exception):
            _write_alias_recovery(workspace, manifest.id, dict(recovery_state))

    def apply_latest() -> None:
        nonlocal apply_attempted, verified_digest
        apply_attempted = True
        result = StaticVisibilityGateway(workspace, config).sync_workspace_routes()
        if (isinstance(result, dict) and result.get("ok") is True
                and result.get("applied") is True and result.get("status") == "verified"):
            verified_digest = result.get("planDigest")

    def restore_previous(*, keep_desired: bool, failed_stage: str = "") -> bool:
        restored = previous.model_copy(deep=True)
        if keep_desired:
            restored.desiredAlias = alias
        try:
            if keep_desired:
                persist(restored)
            else:
                _restore_alias_manifest_and_registry(
                    workspace,
                    registry,
                    previous,
                    previous_manifest_bytes=previous_manifest_bytes,
                    had_container_row=had_container_row,
                    had_static_row=had_static_row,
                )
            if apply_attempted:
                apply_latest()
            else:
                # 新模型 should_apply=False 时已刷新 route manifest；异常回滚
                # 必须恢复旧清单文件内容（或恢复为原本不存在）。
                if previous_route_manifest_bytes is not None:
                    atomic_write_bytes(route_manifest_path, previous_route_manifest_bytes)
                else:
                    with contextlib.suppress(OSError):
                        route_manifest_path.unlink()
            _clear_alias_recovery(workspace, manifest.id)
            return True
        except Exception as rollback_exc:  # noqa: BLE001
            log.error("别名变更失败后恢复旧路由失败：%s", rollback_exc)
            with contextlib.suppress(Exception):
                from local_webpage_access.visibility_apply import _write_state, read_apply_state

                state = read_apply_state(workspace) or {}
                state.update(
                    {
                        "status": "unknown",
                        "stage": "alias_rollback_failed",
                        "error": str(rollback_exc),
                        "block_reuse": True,
                        "updated_at": now_iso(),
                    }
                )
                _write_state(workspace, state)
            _mark_alias_recovery_pending(
                workspace,
                registry,
                manifest.id,
                recovery_state,
                failed_stage=failed_stage or "compensate",
                errors=[str(rollback_exc)],
            )
            return False

    _apply_manifest_alias(manifest, config, alias)
    manifest.desiredAlias = alias
    live_verified = False
    compat_skipped = False
    verify_outcome: AliasLiveVerifyResult | None = None
    gateway_reloaded = False
    try:
        update_stage("persisting")
        persist(manifest)
        if should_apply:
            update_stage("gateway_syncing")
            apply_latest()
            gateway_reloaded = True
        else:
            refresh_workspace_route_manifest(workspace, config, registry)
        if alias is not None and skip_compat_check:
            compat_skipped = True
            update_stage("verification_event")
            registry.add_event(
                manifest.id,
                "path-alias",
                (
                    f"别名 /{alias}/ 兼容检查与活验证已跳过（--skip-compat-check）"
                    if gateway_reloaded
                    else f"别名 /{alias}/ 兼容检查已跳过（--skip-compat-check）"
                ),
            )
        elif alias is not None and gateway_reloaded:
            update_stage("verifying")
            contract = getattr(manifest, "capabilityContract", None) or {}
            verify_outcome = verify_alias_live(
                config,
                alias,
                entry_html=html if html_verified else None,
                instance_id=manifest.id,
                workspace=workspace,
                serves_ui=bool(contract.get("servesUi", True)),
            )
            live_verified = True
        update_stage("verified")
    except Exception as exc:
        failed_stage = "verify" if isinstance(exc, RecognitionError) else "persist_or_verify"
        if restore_previous(
            keep_desired=isinstance(exc, RecognitionError),
            failed_stage=failed_stage,
        ):
            release_failed_retraction("visibility alias apply/verification failed")
        raise

    if alias is not None and live_verified:
        manifest.aliasLiveVerifiedAt = now_iso()
        manifest.aliasLiveVerifiedFor = alias
    if alias is not None:
        if live_verified:
            _stamp_alias_guard(
                manifest,
                "passed(api-only)" if (verify_outcome and verify_outcome.api_only) else "passed",
            )
            if verify_outcome is not None:
                manifest.aliasProbeCoverage = verify_outcome.coverage.to_dict()
        elif compat_skipped:
            _stamp_alias_guard(manifest, "skipped(显式跳过)")
        elif html is None:
            _stamp_alias_guard(manifest, "skipped(实例未运行)")
        elif html_verified:
            _stamp_alias_guard(manifest, "passed")
    try:
        update_stage("manifest_saving")
        manifest.save(mpath)
        update_stage("event_recording")
        registry.add_event(
            manifest.id,
            "path-alias",
            f"路径别名：{current or '(无)'} → {alias or '(无)'}",
        )
    except Exception:
        if restore_previous(keep_desired=False, failed_stage="final_save_or_event"):
            release_failed_retraction("visibility alias final save failed")
        raise
    update_stage("committed")
    _clear_alias_recovery(workspace, manifest.id)
    if verified_digest and callable(release_completed_retraction):
        release_completed_retraction(
            f"alias switched cleanly: {current or '(none)'} -> {alias or '(none)'}",
            verified_digest=verified_digest,
        )
    route_url = manifest.network.routeUrl if manifest.network else None
    return PathAliasResult(
        instance_id=manifest.id,
        alias=alias,
        route_url=route_url,
        alias_entry_enabled=bool(alias and gateway_reloaded),
        gateway_reloaded=gateway_reloaded,
        unchanged=False,
        html_verified=html_verified,
        html_warnings=html_warnings,
        live_verified=live_verified,
        compat_check_skipped=compat_skipped,
        rebuild_recommended=bool(manifest.buildBaseFromAlias and alias != current),
    )


def _set_instance_path_alias_locked(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    alias: str | None,
    *,
    skip_compat_check: bool = False,
    require_desired_alias: str | None = None,
) -> PathAliasResult:
    """锁内实现：重新加载 manifest 后校验并落盘。"""
    pending_recovery = _read_alias_recovery(workspace, instance_id)
    if isinstance(pending_recovery, dict) and pending_recovery.get("pending_recovery"):
        raise RecognitionError(
            f"实例 {instance_id} 存在未完成的别名待恢复记录，拒绝覆盖；请先恢复/核对 {_alias_recovery_path(workspace, instance_id)}",
            instance_id=instance_id,
        )
    mpath = workspace.app_manifest_path(instance_id)
    manifest = InstanceManifest.load(mpath)
    previous_manifest = manifest.model_copy(deep=True)
    previous_manifest_bytes = mpath.read_bytes() if mpath.is_file() else None
    had_container_row = registry.get_container(instance_id) is not None
    had_static_row = registry.get_static_site(instance_id) is not None

    runtime = manifest.runtime
    if runtime not in (Runtime.SHARED_STATIC, Runtime.DOCKER_COMPOSE):
        raise RecognitionError(
            f"路径别名仅支持 shared-static / docker-compose 实例，当前为 {runtime.value}",
            instance_id=instance_id,
        )

    if require_desired_alias is not None:
        latest_desired = (getattr(manifest, "desiredAlias", None) or "").strip()
        if latest_desired != require_desired_alias.strip():
            route_url = manifest.network.routeUrl if manifest.network else None
            return PathAliasResult(
                instance_id=instance_id,
                alias=_current_alias(manifest),
                route_url=route_url,
                alias_entry_enabled=False,
                gateway_reloaded=False,
                unchanged=True,
                html_verified=True,
                live_verified=True,
            )

    current = _current_alias(manifest)
    if alias is None and getattr(manifest, "desiredAlias", None):
        manifest.desiredAlias = None
        with contextlib.suppress(Exception):
            manifest.save(mpath)
    if alias == current:
        if alias is not None and (getattr(manifest, "desiredAlias", None) or "").strip() != alias:
            manifest.desiredAlias = alias
            with contextlib.suppress(Exception):
                manifest.save(mpath)
        route_url = manifest.network.routeUrl if manifest.network else None
        return PathAliasResult(
            instance_id=instance_id,
            alias=current,
            route_url=route_url,
            alias_entry_enabled=False,
            gateway_reloaded=False,
            unchanged=True,
            html_verified=True,
            live_verified=True,
        )

    if alias is not None:
        # 锁内再查一次，消除 TOCTOU（BUG-167）
        from local_webpage_access.visibility_store import reserved_aliases

        # 保留账本（含本工作区/本实例自己的未核实保留与主机账本）一律不得复用。
        reserved_names = set(reserved_aliases(registry).keys())
        existing = set(registry.list_route_hosts(exclude_instance=instance_id).keys()) | reserved_names
        validate_path_alias(alias, existing_aliases=existing)
        # IMP-022（WBS-20260708 阶段4.1）：路径别名依赖 Caddy 统一入口
        # （:{staticGatewayPort} 的 import 块），builtin 多端口模式无统一入口，
        # 别名设置了也访问不到。显式拦截，不再无声写元数据造成「设置成功但访问失败」。
        # 清除别名（alias=None）在 builtin 下仍允许（清除恒安全）。
        backend = StaticGateway(workspace, config).detect_backend()
        if backend != "caddy":
            raise RecognitionError(
                f"路径别名需要 Caddy 网关统一入口，当前静态后端为 {backend}（无 "
                f":{config.staticGatewayPort} 别名入口）。请先 `lwa gateway on` 启用 "
                f"Caddy（或安装 caddy 可执行文件），或继续通过 hostPort 端口直达。",
                instance_id=instance_id,
            )

    host_port, _ = _resolve_host_port(manifest)

    # IMP-023 / IMP-055：设别名前检测入口 HTML 绝对路径资源；
    # 能证明会白屏则硬失败（对齐 IMP-022）。清除别名（alias=None）恒安全，跳过。
    # 探不到 HTML 时不拦截（无法证明），但成功路径提示「未验证入口 HTML」。
    # issue #10：结构化扫描按 /{alias}/ 前缀豁免；提示型引用只警告不拦截。
    html_verified = False
    html_warnings: tuple[str, ...] = ()
    html: str | None = None
    if alias is not None and not skip_compat_check:
        html = _fetch_entrypoint_html_for_alias_guard(
            workspace=workspace, manifest=manifest, host_port=host_port
        )
        if html is not None:
            html_verified = True
            try:
                html_warnings = reject_alias_if_absolute_spa_assets(
                    html=html, alias=alias, instance_id=instance_id
                )
            except RecognitionError as exc:
                # C.03（IMP-056 后置包）：拒绝原因保持 IMP-055 原文，其后附加
                # 导入期预检的关联 finding 线索（file/line/fix）。无 finding
                # 时错误完全原样；findings 只提供线索，不参与拒绝判定。
                # DEV-132：Vite / 别名跟随 / hostBuild 实例再附加 LWA 侧解法。
                enriched = _enrich_alias_rejection_with_findings(exc, manifest)
                raise _append_lwa_build_hint(enriched, manifest, alias) from exc
        else:
            log.warning(
                "实例 %s 设置别名 /%s/ 时探不到入口 HTML，守卫记为 skipped（不硬失败）",
                instance_id,
                alias,
            )
    elif alias is not None and skip_compat_check:
        log.info(
            "实例 %s 设置别名 /%s/ 时按 --skip-compat-check 跳过入口 HTML 守卫",
            instance_id,
            alias,
        )

    # BUG-586：活验证失败回滚需恢复「变更前」片段，快照必须在新片段写入
    # 之前捕获；回滚时再读文件拿到的已是刚写入的新片段，恢复等于没恢复。
    fragment_path = workspace.app_alias_config(instance_id)
    had_fragment = fragment_path.is_file()
    previous_fragment = fragment_path.read_text(encoding="utf-8") if had_fragment else None
    recovery_state: dict[str, Any] = {
        "stage": "prepared",
        "old_alias": current,
        "target_alias": alias,
        "had_fragment": had_fragment,
        "previous_fragment": previous_fragment,
        "previous_manifest": (
            previous_manifest_bytes.decode("utf-8")
            if previous_manifest_bytes is not None
            else None
        ),
        "had_container_row": had_container_row,
        "had_static_row": had_static_row,
        "pending_recovery": False,
    }
    _write_alias_recovery(workspace, instance_id, recovery_state)
    retraction_created = False
    if current and current != alias:
        from local_webpage_access.visibility_store import (
            _commit_reservation_release,
            reserve_alias_retraction,
            reserved_aliases,
        )

        was_reserved = current in reserved_aliases(registry)
        reservation = reserve_alias_retraction(
            registry,
            instance_id,
            current,
            reason=f"alias changed/cleared: {current} -> {alias or '(none)'}",
        )
        retraction_created = not was_reserved and reservation is not None

        def _release_failed_retraction(reason: str) -> None:
            # 旧别名仍归原实例使用，仅取消本次切换创建的临时记录。
            if not retraction_created or not reservation:
                return
            with contextlib.suppress(Exception):
                _commit_reservation_release(
                    registry, 0, "ipv4", "", current, "visibility-service",
                    f"alias change failed and rolled back; old alias retained ({reason})",
                    expected=reservation,
                )

        def _release_completed_retraction(reason: str, *, verified_digest: str) -> None:
            if not retraction_created or not reservation:
                return
            from local_webpage_access.static_gateway import _gateway_mutation_lock
            from local_webpage_access.visibility_apply import read_apply_state_strict
            from local_webpage_access.visibility_routes import RoutePlan
            from local_webpage_access.visibility_store import get_instance_state

            # 持有可见范围操作锁，按相同锁序核对本次已验证的路由，再释放临时别名。
            # 端口为零，不虚构连接数或外部映射清理证明。
            try:
                with _gateway_mutation_lock(workspace):
                    state = get_instance_state(registry, instance_id)
                    if (not state or state.get("state") != "active" or state.get("public_mode")
                            or state["identity"] != reservation["instance_identity"]):
                        return
                    if registry._fetchone(
                        "SELECT 1 FROM visibility_grants WHERE scope='public' AND "
                        "(instance_id=? OR instance_identity=?) LIMIT 1",
                        (instance_id, state["identity"]),
                    ):
                        return
                    applied = read_apply_state_strict(workspace) or {}
                    if (applied.get("block_reuse") is not False
                            or applied.get("status") != "verified"
                            or applied.get("pending_route_withdrawals")
                            or applied.get("stage") in ("rollback_failed", "rollback_unknown", "recovery_required")
                            or applied.get("applied_digest") != verified_digest):
                        return
                    raw = applied.get("applied_plan")
                    if not isinstance(raw, dict) or not isinstance(raw.get("routes"), list):
                        return
                    plan = RoutePlan.from_dict(raw)
                    if plan.workspace_id != state["workspace_id"] or plan.digest() != verified_digest:
                        return
                    for route in plan.routes:
                        if (current in route.aliases or current == route.path_prefix.strip("/")
                                or any(prefix.strip("/") == current for prefix in route.local_alias_prefixes)):
                            return
                    _commit_reservation_release(
                        registry, 0, "ipv4", "", current, "visibility-service", reason,
                        expected=reservation,
                    )
            except Exception as exc:  # noqa: BLE001 — 已改名成功，不能因保留未释放而回滚
                log.warning("不能确认旧别名 %s 已清除，保留待复核：%s", current, exc)

    else:
        def _release_failed_retraction(reason: str) -> None:  # noqa: ARG001
            return

        _release_completed_retraction = None

    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        return _set_visibility_alias_locked(
            workspace,
            config,
            registry,
            manifest,
            alias,
            current=current,
            host_port=host_port,
            html=html,
            html_verified=html_verified,
            html_warnings=html_warnings,
            skip_compat_check=skip_compat_check,
            release_failed_retraction=_release_failed_retraction,
            release_completed_retraction=_release_completed_retraction,
        )

    gateway_reloaded = False

    def _update_recovery_stage(stage: str, **extra: Any) -> None:
        # M19：同步回写本地 recovery_state，避免后续阶段/待恢复标记丢失 extras。
        recovery_state.update(extra)
        recovery_state["stage"] = stage
        with contextlib.suppress(Exception):
            _write_alias_recovery(workspace, instance_id, dict(recovery_state))

    def _compensate_legacy_alias(failed_stage: str, *, restore_gateway: bool) -> bool:
        errors: list[str] = []
        if restore_gateway:
            rollback_ok = _rollback_alias_after_failed_live_verify(
                workspace,
                config,
                instance_id,
                previous_alias=current,
                host_port=host_port,
                runtime=runtime.value,
                had_fragment=had_fragment,
                previous_fragment=previous_fragment,
            )
            if not rollback_ok:
                errors.append("gateway rollback failed")
        try:
            _restore_alias_manifest_and_registry(
                workspace,
                registry,
                previous_manifest,
                previous_manifest_bytes=previous_manifest_bytes,
                had_container_row=had_container_row,
                had_static_row=had_static_row,
            )
        except Exception as rb_exc:  # noqa: BLE001
            errors.append(f"manifest/registry restore failed: {rb_exc}")
        if errors:
            _mark_alias_recovery_pending(
                workspace,
                registry,
                instance_id,
                recovery_state,
                failed_stage=failed_stage,
                errors=errors,
            )
            return False
        _clear_alias_recovery(workspace, instance_id)
        return True

    # 运行中 + Caddy：先网关重载，成功后再活验证与落盘
    try:
        alias_entry_enabled, gateway_reloaded = _apply_gateway_alias(
            workspace,
            config,
            instance_id,
            alias,
            host_port,
            previous_alias=current,
            runtime=runtime.value,
        )
    except Exception as exc:
        if _compensate_legacy_alias("gateway_apply", restore_gateway=True):
            _release_failed_retraction("gateway reload failed")
        else:
            exc.add_note("别名网关应用失败且补偿未完成，已保留待恢复标记与旧别名资源")
        raise
    _update_recovery_stage("gateway_applied", gateway_reloaded=gateway_reloaded)

    live_verified = False
    compat_skipped = False
    verify_outcome: AliasLiveVerifyResult | None = None
    if alias is not None and skip_compat_check:
        compat_skipped = True
        try:
            registry.add_event(
                instance_id,
                "path-alias",
                (
                    f"别名 /{alias}/ 兼容检查与活验证已跳过（--skip-compat-check）"
                    if gateway_reloaded
                    else f"别名 /{alias}/ 兼容检查已跳过（--skip-compat-check）"
                ),
            )
        except Exception as exc:
            if _compensate_legacy_alias(
                "verification_event", restore_gateway=gateway_reloaded
            ):
                _release_failed_retraction("verification event failed")
            else:
                exc.add_note("别名事件记录失败且补偿未完成，已保留待恢复标记")
            raise
        _update_recovery_stage("verified_skipped")
    elif alias is not None and gateway_reloaded:
        try:
            contract = getattr(manifest, "capabilityContract", None) or {}
            verify_outcome = verify_alias_live(
                config,
                alias,
                entry_html=html if html_verified else None,
                instance_id=instance_id,
                workspace=workspace,
                serves_ui=bool(contract.get("servesUi", True)),
            )
            live_verified = True
        except Exception:
            # M19：活验证任何异常（含非 RecognitionError 运行时/网络错误）都必须
            # 走网关回滚与待恢复标记，不得把新片段/manifest 留在半应用状态。
            rollback_ok = _rollback_alias_after_failed_live_verify(
                workspace,
                config,
                instance_id,
                previous_alias=current,
                host_port=host_port,
                runtime=runtime.value,
                had_fragment=had_fragment,
                previous_fragment=previous_fragment,
            )
            if alias is not None:
                manifest.desiredAlias = alias
                with contextlib.suppress(Exception):
                    manifest.save(mpath)
            if rollback_ok:
                _clear_alias_recovery(workspace, instance_id)
                _release_failed_retraction("live verification failed")
            else:
                _mark_alias_recovery_pending(
                    workspace,
                    registry,
                    instance_id,
                    recovery_state,
                    failed_stage="verify",
                    errors=["gateway rollback failed"],
                )
            raise
        _update_recovery_stage("verified")

    _apply_manifest_alias(manifest, config, alias)
    # issue #35：期望别名独立于当前 routeHost，活验证失败回滚后仍可自动补登记。
    if alias is not None:
        manifest.desiredAlias = alias
    else:
        manifest.desiredAlias = None
    # issue #21：运行中设置且活验证通过 → 落验证标记（须在 _apply_manifest_alias
    # 之后，否则新别名会被判为「标记不匹配」而清空）。
    if alias is not None and live_verified:
        manifest.aliasLiveVerifiedAt = now_iso()
        manifest.aliasLiveVerifiedFor = alias
    if alias is not None:
        if live_verified:
            _stamp_alias_guard(
                manifest,
                "passed(api-only)" if (verify_outcome and verify_outcome.api_only) else "passed",
            )
            if verify_outcome is not None:
                manifest.aliasProbeCoverage = verify_outcome.coverage.to_dict()
        elif compat_skipped:
            # 显式跳过（--ignore-alias-guard / --skip-compat-check）与非 Caddy 的
            # skipped 区分原因，收口摘要据此输出。
            _stamp_alias_guard(manifest, "skipped(显式跳过)")
        elif html is None:
            _stamp_alias_guard(manifest, "skipped(实例未运行)")
        elif html_verified:
            _stamp_alias_guard(manifest, "passed")
    _update_recovery_stage("manifest_saving")
    try:
        manifest.save(mpath)
    except Exception as exc:
        # M19：manifest 落盘失败统一恢复网关、manifest 快照与登记子表；
        # 补偿失败保留待恢复标记，不释放旧别名资源。
        if _compensate_legacy_alias(
            "manifest_save", restore_gateway=gateway_reloaded
        ):
            _release_failed_retraction("manifest save failed")
        else:
            exc.add_note("别名 manifest 保存失败且补偿未完成，已保留待恢复标记")
        raise
    _update_recovery_stage("manifest_saved")

    # 持久化别名到对应子表：静态站点 / 容器实例（IMP-014 容器别名落 containers 表）
    try:
        _update_recovery_stage("registry_updating")
        if runtime == Runtime.DOCKER_COMPOSE and manifest.container is not None:
            registry.upsert_container(instance_id, manifest.container.model_dump())
        else:
            static_dump = manifest.static.model_dump() if manifest.static else {}
            registry.upsert_static_site(instance_id, static_dump)
        _update_recovery_stage("registry_updated")
        _update_recovery_stage("event_recording")
        registry.add_event(
            instance_id,
            "path-alias",
            f"路径别名：{current or '(无)'} → {alias or '(无)'}",
        )
    except Exception as exc:
        if _compensate_legacy_alias(
            "registry_or_event", restore_gateway=gateway_reloaded
        ):
            _release_failed_retraction("registry or event failed")
        else:
            exc.add_note("别名登记或事件失败且补偿未完成，已保留待恢复标记")
        raise
    _update_recovery_stage("committed")
    _clear_alias_recovery(workspace, instance_id)
    with contextlib.suppress(Exception):
        from local_webpage_access.visibility_routes import refresh_workspace_route_manifest

        refresh_workspace_route_manifest(workspace, config, registry)

    route_url = manifest.network.routeUrl if manifest.network else None

    return PathAliasResult(
        instance_id=instance_id,
        alias=alias,
        route_url=route_url,
        alias_entry_enabled=alias_entry_enabled,
        gateway_reloaded=gateway_reloaded,
        unchanged=False,
        html_verified=html_verified,
        html_warnings=html_warnings,
        live_verified=live_verified,
        compat_check_skipped=compat_skipped,
        rebuild_recommended=bool(manifest.buildBaseFromAlias and alias != current),
    )


def _rollback_alias_after_failed_live_verify(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    *,
    previous_alias: str | None,
    host_port: int | None,
    runtime: str | None,
    had_fragment: bool,
    previous_fragment: str | None,
) -> bool:
    """活验证失败后恢复别名片段到变更前状态；返回补偿是否完整成功。

    BUG-586：``had_fragment`` / ``previous_fragment`` 须为**写入新片段之前**
    捕获的快照；在此再读文件只能拿到刚写入的新片段，回滚无效。
    """
    gateway = StaticGateway(workspace, config)
    try:
        _rollback_alias_config(
            gateway,
            instance_id,
            previous_alias=previous_alias,
            host_port=host_port,
            had_fragment=had_fragment,
            previous_fragment=previous_fragment,
            runtime=runtime,
        )
        gateway.reload_all()
        return True
    except Exception as exc:  # noqa: BLE001 — M19 交由调用方标记待恢复
        log.warning("别名活验证失败后回滚 reload 失败：%s", exc)
        return False


def _rollback_deferred_alias_after_failed_live_verify(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    *,
    host_port: int | None,
) -> None:
    """BUG-586：deferred 活验证失败后收敛三处状态（Caddy 片段 + manifest + registry）。

    deferred 别名是实例未 running 时设置的，失败后没有「上一个别名」可回退，
    统一收敛为清除别名：manifest 别名清空、registry 对应子表同步、删除别名片段
    并 best-effort reload。

    BUG-1031 / #157 C4：**先持久化、后动网关**。旧顺序先删片段并 reload，再写
    manifest/registry，写盘失败（磁盘满/权限/SQLite 错误）会留下「片段已删、落盘仍是
    旧别名」的撕裂状态。现在落盘（manifest → registry）任一步失败都会把已写入的
    manifest 恢复为原字节并保持片段不动——三处同为「别名仍在」的一致状态，回滚失败
    只告警（调用方随后照常抛出原活验证错误），下次启动会重新验证。
    """
    manifest_path = workspace.app_manifest_path(instance_id)
    desired = (getattr(manifest, "desiredAlias", None) or "").strip() or _current_alias(manifest)
    cleared = manifest.model_copy(deep=True)
    _apply_manifest_alias(cleared, config, None)
    if desired:
        cleared.desiredAlias = desired

    original_bytes = manifest_path.read_bytes() if manifest_path.is_file() else None
    try:
        cleared.save(manifest_path)
        if cleared.runtime == Runtime.DOCKER_COMPOSE and cleared.container is not None:
            registry.upsert_container(instance_id, cleared.container.model_dump())
        else:
            static_dump = cleared.static.model_dump() if cleared.static else {}
            registry.upsert_static_site(instance_id, static_dump)
    except Exception as exc:  # noqa: BLE001 — 落盘类故障统一收敛为「保持原状」
        if original_bytes is not None:
            with contextlib.suppress(OSError):
                atomic_write_bytes(manifest_path, original_bytes)
        log.warning(
            "实例 %s 别名 deferred 活验证失败后的回滚落盘失败（%s）；"
            "已保持别名片段与 manifest/registry 原状，下次启动会重新验证",
            instance_id,
            exc,
        )
        with contextlib.suppress(Exception):
            registry.add_event(
                instance_id,
                "path-alias",
                f"别名 deferred 活验证失败，但回滚落盘失败（{str(exc)[:120]}），已保持原状",
            )
        return

    # 持久化成功后才清理网关；内存中的 manifest 同步到已落盘的状态。
    _apply_manifest_alias(manifest, config, None)
    if desired:
        manifest.desiredAlias = desired
    gateway = StaticGateway(workspace, config)
    try:
        _rollback_alias_config(
            gateway,
            instance_id,
            previous_alias=None,
            host_port=host_port,
            had_fragment=False,
            previous_fragment=None,
            runtime=manifest.runtime.value,
        )
        gateway.reload_all()
    except (GatewayError, OSError) as exc:
        log.warning("别名 deferred 活验证失败后清理网关片段/reload 失败：%s", exc)
    with contextlib.suppress(Exception):
        registry.add_event(
            instance_id,
            "path-alias",
            "别名 deferred 活验证失败，已回滚别名设置（片段/manifest/registry）",
        )


def maybe_restore_desired_alias_after_start(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
) -> bool:
    """issue #35 建议 4：部署成功后若有期望别名但未登记，自动补登记。

    BUG-662：必须重读磁盘上的 ``desiredAlias``，避免解锁前快照把用户已 clear 的别名挂回。
    """
    try:
        latest = InstanceManifest.load(workspace.app_manifest_path(instance_id))
    except Exception:  # noqa: BLE001
        latest = manifest
    desired = (getattr(latest, "desiredAlias", None) or "").strip()
    if not desired:
        return False
    if _current_alias(latest) == desired:
        return False
    try:
        set_instance_path_alias(
            workspace,
            config,
            registry,
            instance_id,
            desired,
            require_desired_alias=desired,
        )
        refreshed = InstanceManifest.load(workspace.app_manifest_path(instance_id))
        manifest.container = refreshed.container
        manifest.static = refreshed.static
        manifest.network = refreshed.network
        manifest.desiredAlias = refreshed.desiredAlias
        manifest.aliasLiveVerifiedAt = refreshed.aliasLiveVerifiedAt
        manifest.aliasLiveVerifiedFor = refreshed.aliasLiveVerifiedFor
        manifest.aliasGuardCheckedAt = refreshed.aliasGuardCheckedAt
        manifest.aliasGuardResult = refreshed.aliasGuardResult
        manifest.aliasGuardError = refreshed.aliasGuardError
        manifest.aliasProbeCoverage = refreshed.aliasProbeCoverage
        return True
    except Exception as exc:  # noqa: BLE001
        # BUG-785：补登记失败不能只 WARN 退出 0——盖章 failed(...) 落盘并回写
        # 调用方 manifest，收口摘要行与退出码（content 级 → 4）才可见。
        kind = getattr(exc, "kind", None) or "register"
        _stamp_alias_guard(latest, f"failed({kind})")
        latest.aliasGuardError = str(exc)[:300]
        latest.touch()
        with contextlib.suppress(OSError):
            latest.save(workspace.app_manifest_path(instance_id))
        with contextlib.suppress(Exception):  # noqa: BLE001 — 登记失败不阻断返回
            registry.upsert_from_manifest(latest)
        manifest.aliasGuardCheckedAt = latest.aliasGuardCheckedAt
        manifest.aliasGuardResult = latest.aliasGuardResult
        manifest.aliasGuardError = latest.aliasGuardError
        manifest.aliasProbeCoverage = latest.aliasProbeCoverage
        log.warning("实例 %s 自动补登记别名 /%s/ 失败：%s", instance_id, desired, exc)
        return False


def alias_guard_summary_line(manifest: InstanceManifest) -> str | None:
    """S2-05 收口摘要行：``别名 /<alias>/:passed | failed(<原因>) | skipped(<原因>)``。

    实例无别名时返回 ``None``（调用方不输出）。结果值中的括号原因在盖章处
    写入（如 ``failed(content)`` / ``skipped(非 Caddy 后端)``）。
    """
    alias = _current_alias(manifest)
    if not alias:
        # BUG-785：期望别名补登记失败（routeMode 仍 port）也要给出摘要行，
        # 否则用户无从感知 desiredAlias 未生效。
        desired = (getattr(manifest, "desiredAlias", None) or "").strip()
        result = (getattr(manifest, "aliasGuardResult", None) or "").strip()
        if desired and result.startswith("failed"):
            return f"别名 /{desired}/:{result}（未登记）"
        return None
    result = (getattr(manifest, "aliasGuardResult", None) or "unchecked").strip()
    return f"别名 /{alias}/:{result}"


def alias_guard_exit_code(manifest: InstanceManifest) -> int:
    """S2-05 / D2：content 级别名验证失败 → 退出码 4。

    含义「部分成功：内容已更新、别名验证失败」——与「没更新成」（1）区分，
    供脚本按退出码决策。transient 级与 skipped/passed 均保持 0。
    """
    result = (getattr(manifest, "aliasGuardResult", None) or "").strip()
    if result.startswith("failed(content"):
        return 4
    return 0


__all__ = [
    "AliasLiveVerifyResult",
    "AliasProbeCoverage",
    "PathAliasResult",
    "alias_guard_exit_code",
    "alias_guard_summary_line",
    "maybe_restore_desired_alias_after_start",
    "maybe_verify_alias_after_start",
    "path_alias_lock",
    "reject_alias_if_absolute_spa_assets",
    "set_instance_path_alias",
    "verify_alias_live",
]
