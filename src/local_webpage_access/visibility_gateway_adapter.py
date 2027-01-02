"""将 W02 可见范围服务适配到 W04 真实路由清单应用与核实。"""

from __future__ import annotations

import contextlib
import socket
import ssl
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from local_webpage_access.config import load_config
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_apply import (
    _authorization_key,
    apply_route_plan,
    listener_closed,
    listener_socket_state,
    read_apply_state,
    recover_blocked_plan,
    rollback_intersection,
)
from local_webpage_access.visibility_routes import (
    RouteEntry,
    RoutePlan,
    compile_workspace_routes_from_state,
    instance_route_target_issue,
    load_route_manifest,
    route_response_marker,
    validate_route_plan,
)


def _route_matches_pending_withdrawal(
    route: RouteEntry, entry: dict[str, Any]
) -> bool:
    """判断路由是否属于待撤回但仍残留在磁盘 manifest 的候选静态站点。

    同时覆盖本机静态路由（``serve == "static"``，核对 ``listen_port``）与
    指向该候选后端的反代路由（``serve == "proxy"``，核对 ``upstream_port``），
    避免残留预写 manifest 通过 LAN/Tailscale/公网反代路由逃逸过滤。
    """
    instance_id = str(entry.get("instance_id") or "")
    if not instance_id or str(route.instance_id or "") != instance_id:
        return False
    if route.scope == "management":
        return False
    route_port_raw = (
        route.upstream_port if route.serve == "proxy" else route.listen_port
    )
    try:
        route_port = int(route_port_raw) if route_port_raw is not None else None
    except (TypeError, ValueError):
        route_port = None
    host_port = entry.get("host_port")
    try:
        candidate_port = int(host_port) if host_port is not None else None
    except (TypeError, ValueError):
        candidate_port = None
    if candidate_port is not None and route_port != candidate_port:
        return False
    previous_enabled = bool(entry.get("previous_static_enabled", False))
    previous_port_raw = entry.get("previous_host_port")
    try:
        previous_port = (
            int(previous_port_raw) if previous_port_raw is not None else None
        )
    except (TypeError, ValueError):
        previous_port = None
    if previous_enabled and route_port is not None and previous_port == route_port:
        # 原本就合法启用的同端口站点不是本次失败产生的候选路由。
        return False
    return True


def filter_pending_candidate_routes(
    workspace: Any,
    plan: RoutePlan,
    *,
    local_static_overrides: dict[str, dict[str, Any]] | None = None,
) -> RoutePlan:
    """只读过滤待撤回候选静态路由（供适配器、网络刷新与冷启动统一调用）。

    BUG-1695/1699/1701/1702/1712：编译与过滤过程严格只读，绝不因单次读取异常导致
    清单缺项而删除 ``pending_route_withdrawals``；同时严格区分状态文件不存在与
    读取/解析失败（fail-closed），已有状态文件无法读取时立即抛错中止应用。
    """
    from local_webpage_access.visibility_apply import read_apply_state_strict

    state = read_apply_state_strict(workspace) or {}
    raw = state.get("pending_route_withdrawals")
    if not isinstance(raw, list) or not raw:
        return plan
    entries = [dict(item) for item in raw if isinstance(item, dict)]
    if not entries:
        return plan
    filtered_routes: list[RouteEntry] = []
    removed_any = False
    for route in plan.routes:
        if not any(_route_matches_pending_withdrawal(route, entry) for entry in entries):
            filtered_routes.append(route)
            continue
        override = (
            local_static_overrides.get(str(route.instance_id or ""))
            if local_static_overrides and route.instance_id
            else None
        )
        if override is not None:
            try:
                override_port = int(override.get("listenPort") or 0)
            except (TypeError, ValueError):
                override_port = 0
            override_root = str(override.get("root") or "")
            route_port = (
                int(route.upstream_port)
                if route.serve == "proxy" and route.upstream_port is not None
                else int(route.listen_port)
            )
            if override_port == route_port and (
                route.serve == "proxy"
                or not override_root
                or override_root == str(route.root or "")
            ):
                filtered_routes.append(route)
                continue
        removed_any = True
    if not removed_any:
        return plan
    return RoutePlan(
        workspace_id=plan.workspace_id,
        routes=tuple(sorted(filtered_routes, key=RouteEntry.route_key)),
        policy_revision=plan.policy_revision,
        warnings=plan.warnings,
    )


class StaticVisibilityGateway:
    """绑定工作区 StaticGateway 的可见范围网关适配器。"""

    # 显式能力声明：生产网关依赖真实 Caddy，测试替身不得被误判。
    supports_visibility_gateway = True
    requires_caddy_binary = True
    gateway_backend = "caddy"
    is_test_double = False

    def __init__(self, workspace: Any, config: Any | None = None) -> None:
        self.ws = workspace
        self.config = config or load_config(workspace)
        self.static = StaticGateway(workspace, self.config)
        self._previous: dict[str, RoutePlan | None] = {}
        self._applied: dict[str, RoutePlan] = {}
        self._apply_errors: dict[str, Exception] = {}

    @staticmethod
    def _route_matches_pending_withdrawal(
        route: RouteEntry, entry: dict[str, Any]
    ) -> bool:
        return _route_matches_pending_withdrawal(route, entry)

    def _application_plan_without_pending_candidates(
        self,
        plan: RoutePlan,
        *,
        local_static_overrides: dict[str, dict[str, Any]] | None = None,
    ) -> RoutePlan:
        return filter_pending_candidate_routes(
            self.ws, plan, local_static_overrides=local_static_overrides
        )

    def _build_plan(self, plan: dict[str, Any]) -> RoutePlan:
        reg = Registry(self.ws.db_path)
        reg.open()
        try:
            target = plan.get("target_policy") or {}
            binding = plan.get("target_binding")
            public_policy = target.get("public")
            if public_policy:
                override_public: dict[str, Any] | None = {
                    "mode": public_policy.get("mode"),
                    "protocol": public_policy.get("protocol") or "http",
                    "addressFamily": (binding or {}).get("address_family"),
                    "listenHost": (binding or {}).get("listen_host"),
                    "listenPort": (binding or {}).get("listen_port"),
                }
            else:
                # 目标策略没有公网授权时必须显式清空，不能退回保留旧公网授权。
                override_public = None
            compile_kwargs: dict[str, Any] = {
                "override_instance_id": plan.get("instance_id"),
                "override_private": list(target.get("private") or []),
                "override_public": override_public,
                "override_route_version": int(plan.get("route_version") or 0),
                "override_alias": plan.get("alias"),
            }
            if "http_share_candidates" in plan:
                compile_kwargs["confirmed_share_ports"] = {
                    (item["scope"], item["listen_host"]): item["listen_port"]
                    for item in plan["http_share_candidates"]
                }
            if "httpShareScopes" in target:
                compile_kwargs["override_http_share"] = list(
                    target.get("httpShareScopes") or []
                )
            # 目标策略未显式给出 lanNetworks（None）时必须沿用已持久化的实例
            # LAN 网段；传 None 会被编译器当作“覆盖为空并回退自动探测网段”，
            # 导致发布公网/撤回阶段把既有 LAN allowed_sources 改窄或放大。
            if target.get("lanNetworks") is not None:
                compile_kwargs["override_lan_networks"] = target.get("lanNetworks")
            compiled = compile_workspace_routes_from_state(
                self.ws,
                self.config,
                reg,
                **compile_kwargs,
            )
            return self._application_plan_without_pending_candidates(compiled)
        finally:
            reg.close()

    def _refresh_config(self, config_loader: Callable[[Any], Any] | None = None) -> Any:
        cfg_path = getattr(self.ws, "config_path", None)
        if cfg_path is not None and not Path(cfg_path).is_file():
            return self.config
        loader = config_loader or load_config
        fresh = loader(self.ws)
        self.config = fresh
        with contextlib.suppress(Exception):
            self.static.config = fresh
        return fresh

    def _compile_latest_workspace(
        self,
        *,
        local_static_overrides: dict[str, dict[str, Any]] | None = None,
        config_loader: Callable[[Any], Any] | None = None,
        pass_overrides_keyword: bool = True,
    ) -> RoutePlan:
        fresh = self._refresh_config(config_loader)
        reg = Registry(self.ws.db_path)
        reg.open()
        try:
            if pass_overrides_keyword or local_static_overrides is not None:
                compiled = compile_workspace_routes_from_state(
                    self.ws,
                    fresh,
                    reg,
                    local_static_overrides=local_static_overrides,
                )
            else:
                compiled = compile_workspace_routes_from_state(self.ws, fresh, reg)
            return self._application_plan_without_pending_candidates(
                compiled, local_static_overrides=local_static_overrides
            )
        finally:
            reg.close()

    def _compile_operation_plan(self, plan: dict[str, Any]) -> RoutePlan:
        from local_webpage_access.visibility_policy import (
            visibility_authorization_digest,
        )
        from local_webpage_access.visibility_routes import ShareCandidateChanged

        fresh = self._refresh_config()
        expected_digest = plan.get("expected_config_digest")
        if expected_digest is not None and visibility_authorization_digest(
            fresh
        ) != str(expected_digest):
            raise ShareCandidateChanged("工作区可见范围配置已变更，请重新预览")
        return self._build_plan(plan)

    def _apply_with_authoritative_reload(
        self,
        compile_plan: Callable[[], RoutePlan],
        *,
        include_management: bool,
        allow_stopped_backend: bool = False,
        max_attempts: int = 3,
    ) -> tuple[RoutePlan, dict[str, Any]]:
        """在网关锁内复核权威计划；并发变化时按最新状态重编并有限重试。

        所有工作区路由应用入口统一走本方法，避免静态启用回滚撤下候选路由后，
        其他入口把锁外编译的过期计划重新写进网关。
        """
        from local_webpage_access.visibility_apply import GatewayApplyError

        route_plan = compile_plan()
        attempts = max(1, max_attempts)
        for attempt in range(attempts):
            try:
                result = self._apply_with_probes(
                    route_plan,
                    include_management=include_management,
                    allow_stopped_backend=allow_stopped_backend,
                    reload_plan=compile_plan,
                )
                return route_plan, result
            except GatewayApplyError as exc:
                if (
                    getattr(exc, "stage", None) == "stale_plan"
                    and attempt + 1 < attempts
                ):
                    route_plan = compile_plan()
                    continue
                raise
        raise AssertionError("unreachable")

    @staticmethod
    def _target_probes(
        route_plan: RoutePlan,
        *,
        include_management: bool = True,
        allow_stopped_backend: bool = False,
    ) -> list[dict[str, Any]]:
        probes: list[dict[str, Any]] = []
        seen: set[str] = set()
        for route in route_plan.routes:
            if route.scope == "management" and not include_management:
                continue
            host = route.listen_host.strip("[]")
            host_text = f"[{host}]" if ":" in host else host
            if route.scope == "management":
                paths = ["/api/health"]
            else:
                paths = [f"/{alias}/" for alias in route.aliases] or ["/"]
            for path in paths:
                url = f"{route.protocol}://{host_text}:{int(route.listen_port)}{path}"
                if url in seen:
                    continue
                seen.add(url)
                probe: dict[str, Any] = {
                    "url": url,
                    "expected_status": 200,
                    "instance_id": route.instance_id,
                    "instance_identity": route.instance_identity,
                    "scope": route.scope,
                }
                if (
                    route.scope != "management"
                    and route.serve == "proxy"
                    and route.upstream_port
                ):
                    # 上游信息总是携带，回滚核实据此判定后端停机；是否放宽由标志决定。
                    probe["backend_upstream_host"] = route.upstream_host or "127.0.0.1"
                    probe["backend_upstream_port"] = int(route.upstream_port)
                    if allow_stopped_backend:
                        probe["allow_stopped_backend"] = True
                if route.scope == "private" and route.excludes_self():
                    # 本机不是获准客户端，必须实际收到拒绝，并另行检查回环上游。
                    probe["expected_status"] = 403
                    probe["accepted_statuses"] = [403]
                    probe["upstream_url"] = f"http://127.0.0.1:{route.upstream_port}/"
                elif route.scope == "management":
                    # 经新管理入口、以期望 Host 访问健康端点；必须得到管理服务的
                    # 正常响应（状态 200 且 JSON ok=true），502/连接失败均不得核实。
                    probe["expect_json_ok"] = True
                    probe["accepted_statuses"] = [200]
                else:
                    # 应用可能需要登录（401/403）或根路径仅提供 API（404）；只要得到
                    # 上游 <500 的 HTTP 响应即证明路由可达，不把合法应用状态判为失败。
                    probe["accept_any_status"] = True
                    if route.hosts:
                        host_header = str(route.hosts[0])
                        if ":" in host_header and not host_header.startswith("["):
                            host_header = f"[{host_header}]"
                        probe["headers"] = {
                            "Host": f"{host_header}:{int(route.listen_port)}"
                        }
                if not (route.scope == "private" and route.excludes_self()):
                    # 要求网关返回该路由的稳定身份响应头，避免同端口上的无关服务
                    # 被误认为目标入口。
                    probe["expected_headers"] = {
                        "X-LWA-Route-Marker": route_response_marker(route)
                    }
                probes.append(probe)
        return probes

    @staticmethod
    def _backend_upstream_listening(host: str, port: int) -> bool:
        try:
            with socket.create_connection((host or "127.0.0.1", int(port)), timeout=0.15):
                return True
        except OSError:
            return False

    def _run_target_probe_detail(self, probe: dict[str, Any]) -> dict[str, Any]:
        """M15：分开记录路由匹配、后端可用与目标响应；返回结构化核实结果。"""
        import http.client
        import json
        import urllib.parse

        from local_webpage_access.visibility_apply import _default_probe

        url = str(probe.get("url") or "")
        is_https = url.lower().startswith("https://")
        expect_json_ok = bool(probe.get("expect_json_ok"))
        allow_stopped = bool(probe.get("allow_stopped_backend"))
        backend_port = probe.get("backend_upstream_port")
        backend_host = str(probe.get("backend_upstream_host") or "127.0.0.1")
        detail: dict[str, Any] = {
            "url": url,
            "ok": False,
            "statusCode": None,
            "statusOk": False,
            "routeMatched": False,
            "routeVerified": False,
            "backendConfigured": bool(backend_port),
            "backendAvailable": None,
            "backendVerified": None,
            "certificateValidity": None,
            "certificateTrust": None,
            "reason": "",
        }
        if not is_https and not expect_json_ok and not probe.get("upstream_url") and not allow_stopped:
            ok = bool(_default_probe(probe))
            detail["ok"] = ok
            detail["routeMatched"] = ok
            detail["routeVerified"] = ok
            if backend_port:
                detail["backendAvailable"] = ok
                detail["backendVerified"] = ok
            detail["reason"] = "" if ok else "default_probe_failed"
            return detail
        # 直接核实指定入口，不能经环境代理或沿重定向跳到另一个健康服务。
        parsed = urllib.parse.urlsplit(url)
        if not parsed.hostname or parsed.scheme not in {"http", "https"}:
            detail["reason"] = "invalid_target_url"
            return detail
        try:
            if is_https:
                from local_webpage_access.static_gateway import caddy_root_cert_path

                context = ssl.create_default_context(cafile=str(caddy_root_cert_path(self.ws)))
                conn = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=3, context=context)
            else:
                conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=3)
            with contextlib.ExitStack() as stack:
                stack.callback(conn.close)
                headers = dict(probe.get("headers") or {})
                if expect_json_ok and is_https and probe.get("scope") == "management":
                    from local_webpage_access.visibility_manager import management_probe

                    headers["Authorization"] = stack.enter_context(
                        management_probe(self.ws, headers.get("Host", parsed.netloc))
                    )
                conn.request("GET", parsed.path or "/", headers=headers)
                with conn.getresponse() as response:
                    from local_webpage_access.visibility_apply import _probe_status_ok

                    status_code = int(response.status)
                    detail["statusCode"] = status_code
                    if not is_https and 300 <= status_code < 400:
                        location = str(response.getheader("Location") or "").strip().lower()
                        if location.startswith("https://"):
                            detail["reason"] = "insecure_redirect_to_https"
                            return detail
                    status_ok = _probe_status_ok(probe, status_code)
                    detail["statusOk"] = status_ok
                    expected_headers = {
                        str(k).lower(): str(v)
                        for k, v in dict(probe.get("expected_headers") or {}).items()
                    }

                    def _route_headers_match() -> bool:
                        get_all = getattr(response, "get_all", None)
                        if not callable(get_all):
                            get_all = getattr(getattr(response, "headers", None), "get_all", None)
                        for header_name, expected_value in expected_headers.items():
                            # M15：必须按同名头全部取值校验，重复/冲突头不得被首个值掩盖。
                            values = get_all(header_name) if callable(get_all) else None
                            if not isinstance(values, (list, tuple)):
                                single = response.getheader(header_name)
                                values = [single] if single is not None else []
                            if len(values) != 1 or str(values[0]).strip() != expected_value.strip():
                                return False
                        return True

                    route_headers_ok = bool(_route_headers_match())
                    detail["routeMatched"] = route_headers_ok
                    if not status_ok:
                        # 网关恢复同步时：若上游实例后端本就未运行，Caddy 命中反代
                        # 路由后会返回 502/503/504。M15：停机只豁免后端可用，
                        # 仍必须先核实独立路由证据（稳定路由标记匹配），缺失/错配
                        # 一律报告未核实，不能把无关网关的 502 当作路由成功。
                        if (
                            allow_stopped
                            # 应 403 的请求走到反代说明来源限制未生效，不能豁免。
                            and int(probe.get("expected_status") or 200) != 403
                            and status_code in (502, 503, 504)
                            and expected_headers
                            and route_headers_ok
                            and backend_port
                        ):
                            backend_up = (
                                self._backend_upstream_listening(
                                    backend_host, int(backend_port)
                                )
                                if backend_port
                                else False
                            )
                            detail["routeVerified"] = True
                            detail["backendAvailable"] = bool(backend_up)
                            detail["backendVerified"] = bool(backend_up)
                            if not backend_up:
                                detail["ok"] = True
                                detail["reason"] = "backend_stopped_exempted"
                                return detail
                            detail["reason"] = "backend_unavailable"
                            return detail
                        detail["routeVerified"] = route_headers_ok and status_ok
                        if backend_port and allow_stopped and route_headers_ok:
                            backend_up = self._backend_upstream_listening(
                                backend_host, int(backend_port)
                            )
                            detail["backendAvailable"] = bool(backend_up)
                            detail["backendVerified"] = bool(backend_up)
                        detail["reason"] = (
                            "route_marker_mismatch"
                            if not route_headers_ok and expected_headers
                            else "status_not_ok"
                        )
                        return detail
                    if not route_headers_ok:
                        detail["routeVerified"] = False
                        detail["reason"] = "route_marker_mismatch"
                        if backend_port:
                            detail["backendAvailable"] = False
                            detail["backendVerified"] = False
                        return detail
                    detail["routeVerified"] = True
                    if backend_port:
                        # 目标返回成功状态即证明路由与后端均已响应。
                        detail["backendAvailable"] = True
                        detail["backendVerified"] = True
                    limit = 65536 if expect_json_ok else 4096
                    data = response.read(limit + 1)
                    if (
                        expect_json_ok
                        and response.length is not None
                        and int(response.length) > limit
                    ):
                        detail["reason"] = "json_length_mismatch"
                        return detail
            if expect_json_ok:
                if len(data) > limit:
                    detail["reason"] = "response_too_large"
                    return detail
                payload = json.loads(data.decode("utf-8"))
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    detail["reason"] = "json_not_ok"
                    return detail
            if probe.get("upstream_url"):
                if allow_stopped and backend_port:
                    backend_up = self._backend_upstream_listening(
                        backend_host, int(backend_port)
                    )
                    if not backend_up:
                        detail["backendAvailable"] = False
                        detail["backendVerified"] = False
                        detail["ok"] = True
                        detail["reason"] = "backend_stopped_exempted"
                        return detail
                backend_ok = bool(
                    _default_probe({"url": probe["upstream_url"], "accept_any_status": True})
                )
                detail["backendAvailable"] = backend_ok
                detail["backendVerified"] = backend_ok
                if not backend_ok:
                    detail["reason"] = "backend_probe_failed"
                    return detail
            text = data.decode("utf-8", "replace")
            marker = probe.get("marker")
            if marker and str(marker) not in text:
                detail["reason"] = "marker_missing"
                return detail
            forbidden = probe.get("forbidden_marker")
            if forbidden and str(forbidden) in text:
                detail["reason"] = "forbidden_marker_present"
                return detail
            detail["ok"] = True
            return detail
        except (TimeoutError, socket.timeout):
            # 超时不得判为核实通过；Tailscale IPv6 自连失败由 apply_route_plan
            # 隔离移除该路由，其余入口按核实失败处理。
            detail["reason"] = "timeout"
            return detail
        except ssl.SSLCertVerificationError as exc:
            detail["certificateTrust"] = {"checked": True, "ok": False, "reason": str(exc)}
            detail["reason"] = "tls_trust_failed"
            return detail
        except (OSError, ValueError, http.client.HTTPException) as exc:
            detail["reason"] = f"probe_error: {exc}"
            return detail

    def _run_target_probe(self, probe: dict[str, Any]) -> bool:
        detail = self._run_target_probe_detail(probe)
        # 分开记录，便于诊断区分「路由未核实 / 后端不可用 / 证书不可信」。
        probe["probeResult"] = detail
        probe["routeMatched"] = detail.get("routeMatched")
        probe["routeVerified"] = detail.get("routeVerified")
        probe["backendAvailable"] = detail.get("backendAvailable")
        probe["backendVerified"] = detail.get("backendVerified")
        probe["statusCode"] = detail.get("statusCode")
        results = getattr(self, "_last_target_probe_results", None)
        if not isinstance(results, dict):
            results = {}
            self._last_target_probe_results = results
        results[str(probe.get("url") or "")] = detail
        return bool(detail.get("ok"))

    def _apply_with_probes(
        self,
        route_plan: RoutePlan,
        *,
        include_management: bool = True,
        allow_stopped_backend: bool = False,
        reload_plan: Callable[[], RoutePlan] | None = None,
    ) -> dict[str, Any]:
        return apply_route_plan(
            self.static,
            route_plan,
            reload_plan=reload_plan,
            target_probes=self._target_probes(
                route_plan,
                include_management=include_management,
                allow_stopped_backend=allow_stopped_backend,
            ),
            probe_runner=self._run_target_probe,
        )

    def sync_workspace_routes(
        self, *, local_static_overrides: dict[str, dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """按磁盘最新配置与 registry 状态重新编译并应用整个工作区路由清单。

        通过 ``reload_plan`` 在网关锁内复核最新权威状态，杜绝并发同步把已撤回的
        过期候选路由重新应用到网关；无外部 override 时遇到锁内并发变更自动按最新
        权威状态重编重试（最多 2 次），带 override 或持续漂移则拒绝应用。

        配置冲突/校验/reload/探针失败等 ``VisibilityPolicyError`` 在网关适配边界
        转换为 :class:`GatewayError`（LwaError 家族），并保留阶段与回滚诊断，避免
        只捕获 GatewayError / LwaError 的调用方漏接异常或输出 traceback。
        """
        from local_webpage_access.errors import GatewayError
        from local_webpage_access.visibility_policy import VisibilityPolicyError

        def _compile_latest() -> RoutePlan:
            return self._compile_latest_workspace(
                local_static_overrides=local_static_overrides
            )

        max_attempts = 1 if local_static_overrides else 3
        try:
            route_plan, result = self._apply_with_authoritative_reload(
                _compile_latest,
                include_management=False,
                allow_stopped_backend=True,
                max_attempts=max_attempts,
            )
        except GatewayError:
            raise
        except VisibilityPolicyError as exc:
            raise GatewayError(
                str(exc),
                stage=getattr(exc, "stage", None),
                detail=getattr(exc, "detail", None),
                rolled_back=getattr(exc, "rolled_back", None),
                diagnostics=getattr(exc, "diagnostics", None),
            ) from exc
        return {
            "applied": True,
            "planDigest": result.get("digest") or route_plan.digest(),
            **result,
        }

    def recover_blocked_routes(self, *, confirmed_by: str, reason: str) -> dict[str, Any]:
        """受保护恢复 block_reuse：锁内复核当前权威授权与上次已应用路由的交集。"""
        from local_webpage_access.visibility_apply import GatewayApplyError

        def _compile_recovery_target() -> RoutePlan:
            fresh = load_config(self.ws)
            self.config = fresh
            with contextlib.suppress(Exception):
                self.static.config = fresh
            reg = Registry(self.ws.db_path)
            reg.open()
            try:
                fresh_plan = compile_workspace_routes_from_state(self.ws, fresh, reg)
            finally:
                reg.close()
            fresh_plan = self._application_plan_without_pending_candidates(fresh_plan)
            previous = self._safe_previous_plan()
            if previous is None:
                raise GatewayApplyError(
                    "缺少已应用路由记录，无法确定受保护恢复交集",
                    stage="recovery_no_baseline",
                    diagnostics={"state": read_apply_state(self.ws)},
                )
            allowed = {_authorization_key(route) for route in previous.routes}
            kept = tuple(
                sorted(
                    (
                        route
                        for route in fresh_plan.routes
                        if _authorization_key(route) in allowed
                    ),
                    key=RouteEntry.route_key,
                )
            )
            plan = RoutePlan(
                workspace_id=fresh_plan.workspace_id,
                routes=kept,
                policy_revision=fresh_plan.policy_revision,
            )
            validate_route_plan(plan)
            return plan

        target = _compile_recovery_target()
        result: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                result = recover_blocked_plan(
                    self.static,
                    target,
                    confirmed_by=confirmed_by,
                    reason=reason,
                    reload_plan=_compile_recovery_target,
                    runtime_config_loader=self._load_runtime_configuration,
                    target_probes=self._target_probes(target, include_management=False),
                    probe_runner=self._run_target_probe,
                )
                break
            except GatewayApplyError as exc:
                if getattr(exc, "stage", None) == "stale_plan" and attempt + 1 < 3:
                    target = _compile_recovery_target()
                    continue
                raise
        if result is None:
            raise GatewayApplyError(
                "受保护恢复计划在等待网关锁期间持续变化，未能完成恢复",
                stage="stale_plan",
            )
        # BUG-1710：受保护恢复已核实通过后，逐条核验待撤回记录：仅当磁盘 manifest
        # 可正常读取且明确不再启用该候选端口、且已核实计划中不含该路由时才解除记录，
        # 打破“启动前要求清 pending、清理又依赖启动成功”的循环死锁。
        if result.get("ok") and result.get("status") == "verified":
            self._reconcile_resolved_pending_withdrawals(target)
        state = read_apply_state(self.ws) or {}
        return {
            "applied": True,
            "planDigest": result.get("digest") or target.digest(),
            "recovered": True,
            "confirmedBy": state.get("recovery_confirmed_by"),
            "reason": state.get("recovery_reason"),
            "targetDigest": target.digest(),
            **result,
        }

    def _reconcile_resolved_pending_withdrawals(self, verified_plan: RoutePlan) -> None:
        """在受保护恢复核实通过后，仅清理已确证磁盘已恢复且路由已撤回的 pending 项。"""
        from local_webpage_access.hosting import _clear_pending_route_withdrawal

        _clear_pending_route_withdrawal(self.ws, None, expected_digest=verified_plan.digest())

    def port_conflict(
        self,
        *,
        instance_id: str,
        address_family: str,
        listen_host: str,
        listen_port: int,
    ) -> str | None:
        """公网端口冲突核实：本机绑定能力 + 工作区 Caddy 归属；冲突返回原因。"""
        del instance_id, address_family
        host = str(listen_host or "").strip().strip("[]")
        try:
            port = int(listen_port or 0)
        except (TypeError, ValueError):
            return "监听端口非法"
        if not host or port <= 0:
            return "监听地址/端口缺失"
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        sock = socket.socket(family, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
        except OSError as exc:
            return f"本机监听地址 {host}:{port} 不可用或端口已被占用：{exc}"
        finally:
            with contextlib.suppress(OSError):
                sock.close()
        try:
            if self.static._admin_alive():
                owner = self.static.inspect_caddy_owner()
                if not isinstance(owner, dict) or (
                    owner.get("owner") != "lwa_service_user"
                    or not owner.get("workspace_match", False)
                ):
                    return "网关 Caddy 归属未知或不属于当前工作区，拒绝发布"
        except Exception as exc:  # noqa: BLE001 — 归属无法核实时必须拒绝复用端口
            return f"无法核实网关 Caddy 归属，拒绝发布：{exc}"
        return None

    def _safe_previous_plan(self) -> RoutePlan | None:
        """仅认可 apply state 中带有效摘要的上次已应用计划，绝不回退取证清单（BUG-1705）。"""
        state = read_apply_state(self.ws) or {}
        raw = state.get("applied_plan")
        applied_digest = state.get("applied_digest")
        if not isinstance(raw, dict) or not isinstance(applied_digest, str) or not applied_digest:
            return None
        try:
            plan = RoutePlan.from_dict(raw)
        except Exception:  # noqa: BLE001
            return None
        if plan.digest() != applied_digest:
            return None
        return plan

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        op_id = str(plan.get("operation_id") or "")
        self._previous[op_id] = self._safe_previous_plan()
        errors = getattr(self, "_apply_errors", None)
        if errors is None:
            errors = self._apply_errors = {}
        errors.pop(op_id, None)
        try:
            route_plan, result = self._apply_with_authoritative_reload(
                lambda: self._compile_operation_plan(plan),
                include_management=False,
            )
        except Exception as exc:  # noqa: BLE001 — 保留失败阶段供显式回滚核实
            errors[op_id] = exc
            raise
        # 若应用阶段隔离移除了不可核实的 Tailscale IPv6 入口，以实际写入的
        # applied_plan 为准，避免 verify_visibility 对比原完整清单摘要而误判失败。
        applied_raw = (read_apply_state(self.ws) or {}).get("applied_plan")
        if isinstance(applied_raw, dict):
            try:
                route_plan = RoutePlan.from_dict(applied_raw)
            except Exception:  # noqa: BLE001
                pass
        self._applied[op_id] = route_plan
        return {"applied": True, **result}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        op_id = str(plan.get("operation_id") or "")
        route_plan = self._applied.get(op_id)
        state = read_apply_state(self.ws) or {}
        ok = (
            route_plan is not None and result.get("ok") is True
            and state.get("status") == "verified" and not state.get("block_reuse")
            and state.get("applied_digest") == route_plan.digest()
        )
        if route_plan is not None and any(route.scope != "management" for route in route_plan.routes):
            ok = ok and result.get("targetsVerified") is True
        if route_plan is not None and ok:
            target = plan.get("target_policy") or {}
            binding = plan.get("target_binding") or {}
            instance_id = str(plan.get("instance_id") or "")
            instance_identity = str(plan.get("instance_identity") or "")
            public = target.get("public")
            expects_target_routes = bool(public) or bool(
                [scope for scope in (target.get("private") or []) if scope in ("lan", "tailscale")]
            )
            target_missing_or_bad = False
            manifest_target_info: dict[str, Any] | None = None
            if expects_target_routes:
                issue, target_info = instance_route_target_issue(self.ws, instance_id)
                manifest_target_info = target_info
                if issue:
                    target_missing_or_bad = True
                    ok = False
            if ok and public:
                mode = str(public.get("mode") or binding.get("mode") or "")
                protocol = str(public.get("protocol") or binding.get("protocol") or "http")
                listen_host = str(binding.get("listen_host") or "")
                listen_port = int(binding.get("listen_port") or 0)
                family = str(binding.get("address_family") or "")
                matched = [
                    route
                    for route in route_plan.routes
                    if route.scope == "public"
                    and route.access_mode == mode
                    and str(route.instance_id or "") == instance_id
                    and (not instance_identity or route.instance_identity == instance_identity)
                    and (not listen_host or route.listen_host == listen_host)
                    and (not listen_port or int(route.listen_port) == listen_port)
                    and (not protocol or route.protocol == protocol)
                    and (not family or route.address_family == family)
                ]
                if len(matched) != 1:
                    ok = False
                elif manifest_target_info and manifest_target_info.get("host_port"):
                    if int(matched[0].upstream_port or 0) != int(
                        manifest_target_info["host_port"]
                    ):
                        ok = False
            if ok:
                from local_webpage_access.config import tls_enabled

                expected_share = set(target.get("httpShareScopes") or [])
                adapter_config = getattr(self, "config", None)
                tls_internal = bool(
                    adapter_config is not None and tls_enabled(adapter_config)
                )
                enforce_share = tls_internal and "httpShareScopes" in target
                for scope in target.get("private") or []:
                    if scope not in ("lan", "tailscale"):
                        continue
                    candidates = [
                        route
                        for route in route_plan.routes
                        if route.scope == "private"
                        and route.access_mode == scope
                        and str(route.instance_id or "") == instance_id
                        and (not instance_identity or route.instance_identity == instance_identity)
                    ]
                    if not candidates:
                        ok = False
                        break
                    if tls_internal and not any(
                        route.protocol == "https" for route in candidates
                    ):
                        # 内部 HTTPS 下仅剩 HTTP 分享路由不能代替 HTTPS 主入口。
                        ok = False
                        break
                    if enforce_share:
                        http_routes = [
                            route for route in candidates if route.protocol == "http"
                        ]
                        if scope in expected_share and not http_routes:
                            ok = False
                            break
                        if scope not in expected_share and http_routes:
                            ok = False
                            break
                    if scope == "lan" and target.get("lanNetworks") is not None:
                        from local_webpage_access.visibility_policy import normalize_lan_networks

                        try:
                            expected_sources = tuple(
                                normalize_lan_networks(list(target["lanNetworks"]))
                            )
                        except (TypeError, ValueError):
                            ok = False
                            break
                        if any(
                            tuple(route.allowed_sources) != expected_sources
                            for route in candidates
                        ):
                            ok = False
                            break
                    if manifest_target_info and manifest_target_info.get("host_port"):
                        if not all(
                            route.serve == "static"
                            or int(route.upstream_port or 0)
                            == int(manifest_target_info["host_port"])
                            for route in candidates
                        ):
                            ok = False
                            break
            if not target_missing_or_bad and ok and instance_id:
                # 目标实例若无法解析出任何路由（例如 manifest 缺失导致被静默跳过），
                # 即使其他实例路由核实通过也不得报告成功。
                if expects_target_routes and not any(
                    str(route.instance_id or "") == instance_id
                    for route in route_plan.routes
                ):
                    ok = False
        return {"ok": ok, "verified": ok}

    def _management_entries(self, route_plan: RoutePlan) -> list[dict[str, Any]]:
        return [
            {
                "scope": route.scope,
                "accessMode": route.access_mode,
                "listenHost": route.listen_host,
                "listenPort": route.listen_port,
                "protocol": route.protocol,
                "tls": route.tls,
                "tlsNames": list(route.tls_names),
                "upstreamPort": route.upstream_port,
                "allowedSources": list(route.allowed_sources),
            }
            for route in route_plan.routes
            if route.scope == "management"
        ]

    @staticmethod
    def _probe_tls_certificate(
        host: str,
        port: int,
        timeout: float = 3.0,
        *,
        root_cert_path: Path | None = None,
        workspace: Any | None = None,
    ) -> dict[str, Any]:
        from local_webpage_access.visibility_manager import (
            inspect_certificate,
            normalize_certificate_name,
        )

        base: dict[str, Any] = {
            "ok": False,
            "reachable": False,
            "sans": [],
            "hostnameMatch": False,
            "sanMatch": False,
            "validity": {
                "valid": False,
                "expired": False,
                "notYetValid": False,
                "reason": None,
            },
            "trust": {
                "checked": False,
                "ok": None,
                "reason": None,
            },
            "certificate": None,
            "reason": "",
        }
        # B08：显式传入 workspace 时不得吞掉根证书路径解析异常；无法取得
        # 根证书即判 trust.ok=False / ok=False，绝不跳过信任校验伪装成功。
        if root_cert_path is None and workspace is not None:
            try:
                from local_webpage_access.static_gateway import caddy_root_cert_path

                root_cert_path = caddy_root_cert_path(workspace)
            except Exception as exc:  # noqa: BLE001
                reason = f"无法获取本地根证书路径：{exc}"
                base["trust"] = {"checked": True, "ok": False, "reason": reason}
                base["reason"] = reason
                return base
        root_path: Path | None = None
        verifying = root_cert_path is not None
        if root_cert_path is not None:
            root_path = Path(root_cert_path)
            if not root_path.is_file():
                reason = "本地根证书不存在"
                base["trust"] = {"checked": True, "ok": False, "reason": reason}
                base["reason"] = reason
                return base
            # 单次握手同时完成本地根信任链校验与证书取证，避免先 CERT_NONE
            # 再建第二次连接验链带来的双连接 TOCTOU。
            try:
                ctx = ssl.create_default_context(cafile=str(root_path))
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_REQUIRED
            except (OSError, ssl.SSLError, ValueError) as exc:
                reason = f"本地根证书无法加载：{exc}"
                base["trust"] = {"checked": True, "ok": False, "reason": reason}
                base["reason"] = reason
                return base
        else:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        try:
            with socket.create_connection((host, int(port)), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=host) as tls:
                    der = tls.getpeercert(binary_form=True)
        except ssl.SSLCertVerificationError as exc:
            reason = f"证书不受本地根信任：{exc}"
            base["reachable"] = True
            if verifying:
                base["trust"] = {"checked": True, "ok": False, "reason": reason}
            base["reason"] = reason
            return base
        except OSError as exc:
            base["reason"] = f"TLS 连接失败：{exc}"
            if verifying:
                base["trust"] = {
                    "checked": True,
                    "ok": False,
                    "reason": f"本地信任核实连接失败：{exc}",
                }
            return base
        if not der:
            base["reason"] = "未取得服务器证书"
            if verifying:
                base["trust"] = {"checked": True, "ok": False, "reason": "未取得服务器证书"}
            return base
        base["reachable"] = True
        if verifying:
            base["trust"] = {"checked": True, "ok": True, "reason": None}
        pem = ssl.DER_cert_to_PEM_cert(der)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False, encoding="utf-8") as fh:
                fh.write(pem)
                tmp_path = Path(fh.name)
            info = inspect_certificate(tmp_path)
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
        if info.get("status") != "ok":
            base["certificate"] = info
            base["reason"] = info.get("reason") or "证书不可解析"
            return base
        base["certificate"] = info
        sans = [str(item) for item in info.get("sans") or []]
        base["sans"] = sans
        normalized = {normalize_certificate_name(item) for item in sans}
        host_text = normalize_certificate_name(host)
        san_match = host_text in normalized
        base["sanMatch"] = san_match
        base["hostnameMatch"] = san_match
        validity = info.get("validity") if isinstance(info.get("validity"), dict) else {}
        base["validity"] = dict(validity)
        if not validity.get("valid"):
            base["reason"] = str(validity.get("reason") or "证书有效期无法确认")
            return base
        if not san_match:
            base["reason"] = f"证书 SAN 未覆盖管理监听地址 {host}"
            return base
        if base["trust"].get("checked") and base["trust"].get("ok") is not True:
            base["reason"] = str(base["trust"].get("reason") or "证书不受本地根信任")
            return base
        base["ok"] = True
        return base

    _listener_closed = staticmethod(listener_closed)

    def _load_runtime_configuration(self) -> Any:
        from local_webpage_access.visibility_apply import _load_runtime_config

        return _load_runtime_config(self.static)

    def verify_retracted_listener(
        self, binding: dict[str, Any], *, attempts: int = 8, delay: float = 0.1
    ) -> bool:
        """核实撤旧后旧监听端口确实关闭。

        先看本机 socket 是否明确拒绝；若超时/不可达（例如 Tailscale IPv6 自连
        超时），再读取 Caddy admin 运行配置确认旧监听已从所有 server.listen 移除。
        运行配置仍含旧监听时绝不判为已撤销。
        """
        from local_webpage_access.visibility_apply import _runtime_listener_present

        host = str(binding.get("listen_host") or "").strip("[]")
        try:
            port = int(binding.get("listen_port") or 0)
        except (TypeError, ValueError):
            return False
        if not host or port <= 0:
            return False
        for attempt in range(max(1, attempts)):
            if self._listener_closed(host, port):
                return True
            socket_state = listener_socket_state(host, port)
            if socket_state == "closed":
                return True
            runtime: Any = None
            runtime_loaded = False
            try:
                runtime = self._load_runtime_configuration()
                runtime_loaded = runtime is not None
            except Exception:  # noqa: BLE001 — 无法读取运行配置时退回 socket 严格判定
                runtime_loaded = False
            if runtime_loaded:
                present = _runtime_listener_present(runtime, host, port)
                if present is True:
                    # 运行配置仍保留旧监听：明确未完成撤回。
                    pass
                elif present is False and socket_state != "open":
                    return True
            if attempt + 1 < attempts:
                time.sleep(delay)
        return False

    def apply_management_route(self, *, target_policy: Any = None) -> dict[str, Any]:
        """按磁盘最新管理范围应用工作区路由，并核实新入口/证书/旧入口清理。"""
        from local_webpage_access.visibility_apply import GatewayApplyError

        previous_plan = self._safe_previous_plan()

        def _management_scope() -> str:
            fresh = self.config
            return str(
                getattr(
                    getattr(getattr(fresh, "visibility", None), "management", None),
                    "scope",
                    "local",
                )
            )

        def _load_disk_config(ws: Any) -> Any:
            # 管理入口沿用历史语义：每次按磁盘最新配置重编（动态查 config 模块以
            # 兼容测试对 config.load_config 的替换）。
            from local_webpage_access.config import load_config as disk_load_config

            return disk_load_config(ws)

        def _compile_latest() -> RoutePlan:
            return self._compile_latest_workspace(
                config_loader=_load_disk_config,
                pass_overrides_keyword=False,
            )

        route_plan = _compile_latest()
        target_scope = _management_scope()
        entries = self._management_entries(route_plan)
        if target_scope in ("lan", "tailscale") and not any(
            item["accessMode"] == target_scope for item in entries
        ):
            warnings = list(route_plan.warnings)
            raise GatewayApplyError(
                "无法生成远程管理入口路由（缺少本机网络证据/内部 HTTPS/证书配置）",
                stage="validate",
                detail="; ".join(warnings) or "no_management_route",
            )
        try:
            for attempt in range(3):
                try:
                    applied = self._apply_with_probes(
                        route_plan,
                        include_management=True,
                        reload_plan=_compile_latest,
                    )
                    break
                except GatewayApplyError as exc:
                    if (
                        getattr(exc, "stage", None) == "stale_plan"
                        and attempt + 1 < 3
                    ):
                        route_plan = _compile_latest()
                        target_scope = _management_scope()
                        entries = self._management_entries(route_plan)
                        if target_scope in ("lan", "tailscale") and not any(
                            item["accessMode"] == target_scope for item in entries
                        ):
                            warnings = list(route_plan.warnings)
                            raise GatewayApplyError(
                                "无法生成远程管理入口路由（缺少本机网络证据/内部 HTTPS/证书配置）",
                                stage="validate",
                                detail="; ".join(warnings) or "no_management_route",
                            ) from exc
                        continue
                    raise
            else:
                raise GatewayApplyError("管理入口路由多次并发变化，未能完成应用", stage="stale_plan")
            # IPv6 隔离后，证书、旧入口清理及返回值必须基于实际生效的清单。
            if applied.get("digest") and applied["digest"] != route_plan.digest():
                effective = load_route_manifest(self.ws)
                if effective is None or effective.digest() != applied["digest"]:
                    raise GatewayApplyError("无法确认已生效的管理入口清单", stage="runtime_mismatch")
                route_plan = effective
                entries = self._management_entries(route_plan)
        except Exception as exc:  # noqa: BLE001 — 管理入口应用/健康探测失败必须显式返回未核实
            diagnostics = getattr(exc, "diagnostics", {}) or {}
            return {
                "applied": False,
                "planDigest": route_plan.digest(),
                "managementEntries": entries,
                "newEntryVerified": False,
                "newEntryVerification": "failed",
                "reason": str(exc),
                "certificates": [],
                "oldEntryCleanup": "not_checked",
                "applyResult": {
                    "ok": False,
                    "error": str(exc),
                    "diagnostics": diagnostics,
                    "probesRun": int(diagnostics.get("probesRun") or 0),
                },
            }
        cert_results: list[dict[str, Any]] = []
        verified = bool(applied.get("ok"))
        failure_reason = "" if verified else "路由运行核实失败"
        if target_scope in ("lan", "tailscale") and not any(
            item["accessMode"] == target_scope for item in entries
        ):
            verified = False
            failure_reason = "隔离失效地址后没有可核实的远程管理入口"
        for item in entries:
            if item.get("protocol") == "https":
                cert: dict[str, Any] = {}
                for attempt in range(8):
                    try:
                        cert = self._probe_tls_certificate(
                            item["listenHost"],
                            int(item["listenPort"]),
                            workspace=self.ws,
                        )
                    except TypeError:
                        # 兼容测试/外部替换为仅接收 (host, port) 的探针函数。
                        cert = self._probe_tls_certificate(
                            item["listenHost"], int(item["listenPort"])
                        )
                    if cert.get("ok"):
                        break
                    time.sleep(0.15 * (attempt + 1))
                cert_results.append({"host": item["listenHost"], "port": item["listenPort"], **cert})
                if not cert.get("ok"):
                    verified = False
                    failure_reason = str(cert.get("reason") or "管理入口 TLS 证书核实失败")
        old_entries = self._management_entries(previous_plan) if previous_plan is not None else []
        new_keys = {(item["listenHost"], int(item["listenPort"])) for item in entries}
        stale = [
            item
            for item in old_entries
            if (item["listenHost"], int(item["listenPort"])) not in new_keys
        ]
        old_cleanup = "not_required"
        if stale:
            still_open = [
                f"{item['listenHost']}:{item['listenPort']}"
                for item in stale
                if not self._listener_closed(item["listenHost"], int(item["listenPort"]))
            ]
            if still_open:
                old_cleanup = "still_reachable:" + ",".join(still_open)
                verified = False
                failure_reason = f"旧管理入口仍在监听：{','.join(still_open)}"
            else:
                old_cleanup = "verified_removed"
        else:
            old_cleanup = "verified_removed" if previous_plan is not None else "not_required"
        return {
            "applied": bool(applied.get("ok")),
            "planDigest": route_plan.digest(),
            "managementEntries": entries,
            "newEntryVerified": verified,
            "newEntryVerification": "verified" if verified else "failed",
            "reason": failure_reason,
            "certificates": cert_results,
            "warnings": list(route_plan.warnings),
            "oldEntryCleanup": old_cleanup,
            "applyResult": applied,
        }

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        """安全回滚：只回滚到旧清单与当前已应用清单的授权交集，并显式返回核实结果。

        绝不整份重放旧清单（会复活已撤回/已切换的旧入口）；无法确认安全回滚
        已核实时必须抛错，绝不能返回空操作让服务层误释放新端口保留。
        """
        from local_webpage_access.visibility_apply import GatewayApplyError

        op_id = str(plan.get("operation_id") or "")
        errors = getattr(self, "_apply_errors", None)
        if errors is None:
            errors = self._apply_errors = {}
        apply_error = errors.pop(op_id, None)
        previous = self._previous.pop(op_id, None)
        applied = self._applied.pop(op_id, None)
        state = read_apply_state(self.ws) or {}
        if state.get("block_reuse") or state.get("status") == "unknown":
            raise GatewayApplyError(
                "上次路由回滚结果未知，不能释放新端口保留",
                stage="rollback_unknown",
                diagnostics={"state": state},
            )
        if apply_error is not None:
            if getattr(apply_error, "rolled_back", None) is True:
                return {
                    "ok": True,
                    "verified": True,
                    "rolledBack": True,
                    "operation_id": op_id,
                }
            if (
                getattr(apply_error, "stage", "") == "validate"
                and state.get("status") == "failed"
                and not state.get("block_reuse")
            ):
                return {
                    "ok": True,
                    "verified": True,
                    "rolledBack": True,
                    "operation_id": op_id,
                }
            raise GatewayApplyError(
                "路由应用失败后缺少已核实的回滚结果",
                stage="rollback_unknown",
                diagnostics={"error": str(apply_error), "state": state},
            )
        if applied is None:
            # 没有已应用记录时无法证明新端口/路由已安全撤销；保持保留。
            raise GatewayApplyError(
                "缺少可核实的已应用路由记录，回滚状态未知",
                stage="rollback_unknown",
                diagnostics={"state": state},
            )

        target_instance_id = str(plan.get("instance_id") or "")

        def _compile_current_safe_plan() -> RoutePlan:
            current = self._compile_latest_workspace()
            base_plan = rollback_intersection(
                previous, applied, applied.workspace_id
            )
            allowed_current = {_authorization_key(route) for route in current.routes}
            prev_keys = {
                _authorization_key(route)
                for route in (previous.routes if previous is not None else ())
            }
            applied_keys = {_authorization_key(route) for route in applied.routes}
            if target_instance_id:
                rollback_targets = {target_instance_id}
            else:
                rollback_targets = {
                    str(route.instance_id or "")
                    for route in applied.routes
                    if route.instance_id and _authorization_key(route) not in prev_keys
                } | {
                    str(route.instance_id or "")
                    for route in (previous.routes if previous is not None else ())
                    if route.instance_id and _authorization_key(route) not in applied_keys
                }

            kept_by_key: dict[tuple[Any, ...], RouteEntry] = {}
            # 1) 目标实例走 previous ∩ applied ∩ current，只回退目标变更且绝不复活
            #    任何在当前权威清单中已消失（停机/撤销/manifest 缺失）的路由（BUG-1714）。
            for route in base_plan.routes:
                iid = str(route.instance_id or "")
                if iid and iid not in rollback_targets:
                    continue
                key = _authorization_key(route)
                if key in allowed_current:
                    kept_by_key[key] = route
            # 2) 非目标实例及管理路由以锁内最新权威计划 current 为准（BUG-1704/1714：
            #    不误删并发刚启动的其他实例，也绝不复活并发已停止或缺失 manifest 的实例）。
            for route in current.routes:
                iid = str(route.instance_id or "")
                if iid and iid in rollback_targets:
                    continue
                kept_by_key[_authorization_key(route)] = route

            kept = tuple(sorted(kept_by_key.values(), key=RouteEntry.route_key))
            return RoutePlan(
                workspace_id=base_plan.workspace_id,
                routes=kept,
                policy_revision=base_plan.policy_revision,
                warnings=base_plan.warnings,
            )

        safe_plan = _compile_current_safe_plan()
        # 无路由需要撤回：仅当运行态已核实为当前已应用清单（或已核实回滚到同一交集）时
        # 才可返回成功的空操作；否则仍需重新应用安全交集并由运行态核实结果决定。
        if safe_plan.digest() == applied.digest() and plan.get("removed"):
            # 新计划已经缩减授权时，相同的安全交集只证明新状态仍在运行，
            # 不能据此宣称旧状态已恢复；DB 的 revoking 授权继续保持待处理。
            return {
                "ok": False,
                "verified": False,
                "rolledBack": False,
                "operation_id": op_id,
                "planDigest": safe_plan.digest(),
            }
        if (
            safe_plan.digest() == applied.digest()
            and state.get("status") == "verified"
            and state.get("applied_digest") == safe_plan.digest()
        ):
            return {
                "ok": True,
                "verified": True,
                "rolledBack": True,
                "operation_id": op_id,
                "planDigest": safe_plan.digest(),
            }
        result: dict[str, Any] | None = None
        for attempt in range(3):
            try:
                result = apply_route_plan(
                    self.static,
                    safe_plan,
                    reload_plan=_compile_current_safe_plan,
                )
                break
            except GatewayApplyError as exc:
                if (
                    getattr(exc, "stage", None) == "stale_plan"
                    and attempt + 1 < 3
                ):
                    safe_plan = _compile_current_safe_plan()
                    continue
                raise
        if result is None:
            raise GatewayApplyError(
                "安全回滚计划在等待网关锁期间持续变化，未能完成回滚",
                stage="stale_plan",
            )
        return {
            "ok": bool(result.get("ok")),
            "verified": bool(result.get("ok")) and result.get("status") == "verified",
            "rolledBack": True,
            "operation_id": op_id,
            "planDigest": safe_plan.digest(),
        }

__all__ = ["StaticVisibilityGateway", "filter_pending_candidate_routes"]
