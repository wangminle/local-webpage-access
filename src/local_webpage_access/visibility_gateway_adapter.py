"""将 W02 可见范围服务适配到 W04 真实路由清单应用与核实。"""

from __future__ import annotations

import contextlib
import socket
import ssl
import tempfile
import time
from pathlib import Path
from typing import Any

from local_webpage_access.config import load_config
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_apply import (
    apply_route_plan,
    listener_closed,
    read_apply_state,
    rollback_intersection,
)
from local_webpage_access.visibility_routes import (
    RoutePlan,
    compile_workspace_routes_from_state,
    load_route_manifest,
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
            return compile_workspace_routes_from_state(
                self.ws,
                self.config,
                reg,
                override_instance_id=plan.get("instance_id"),
                override_private=list(target.get("private") or []),
                override_public=override_public,
                override_route_version=int(plan.get("route_version") or 0),
                override_alias=plan.get("alias"),
            )
        finally:
            reg.close()

    @staticmethod
    def _target_probes(
        route_plan: RoutePlan, *, include_management: bool = True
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
                if route.scope == "private" and route.excludes_self():
                    # 本机不是获准客户端，必须实际收到拒绝，并另行检查回环上游。
                    probe["expected_status"] = 403
                    probe["upstream_url"] = f"http://127.0.0.1:{route.upstream_port}/"
                if route.scope == "management":
                    # 经新管理入口、以期望 Host 访问健康端点；必须得到管理服务的
                    # 正常响应（状态 200 且 JSON ok=true），502/连接失败均不得核实。
                    probe["expect_json_ok"] = True
                    if route.hosts:
                        host_header = str(route.hosts[0])
                        if ":" in host_header and not host_header.startswith("["):
                            host_header = f"[{host_header}]"
                        probe["headers"] = {
                            "Host": f"{host_header}:{int(route.listen_port)}"
                        }
                probes.append(probe)
        return probes

    def _run_target_probe(self, probe: dict[str, Any]) -> bool:
        import json
        import http.client
        import urllib.parse

        from local_webpage_access.visibility_apply import _default_probe

        url = str(probe.get("url") or "")
        is_https = url.lower().startswith("https://")
        expect_json_ok = bool(probe.get("expect_json_ok"))
        if not is_https and not expect_json_ok and not probe.get("upstream_url"):
            return _default_probe(probe)
        # 直接核实指定入口，不能经环境代理或沿重定向跳到另一个健康服务。
        parsed = urllib.parse.urlsplit(url)
        if not parsed.hostname or parsed.scheme not in {"http", "https"}:
            return False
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
                    if response.status != int(probe.get("expected_status", 200)):
                        return False
                    limit = 65536 if expect_json_ok else 4096
                    data = response.read(limit + 1)
                    if expect_json_ok and response.length:
                        return False
            if expect_json_ok:
                if len(data) > limit:
                    return False
                payload = json.loads(data.decode("utf-8"))
                if not isinstance(payload, dict) or payload.get("ok") is not True:
                    return False
            if probe.get("upstream_url"):
                return _default_probe({"url": probe["upstream_url"]})
            marker = probe.get("marker")
            return not marker or str(marker) in data.decode("utf-8", "replace")
        except (OSError, ValueError, http.client.HTTPException):
            return False

    def _apply_with_probes(
        self, route_plan: RoutePlan, *, include_management: bool = True
    ) -> dict[str, Any]:
        return apply_route_plan(
            self.static,
            route_plan,
            target_probes=self._target_probes(
                route_plan, include_management=include_management
            ),
            probe_runner=self._run_target_probe,
        )

    def sync_workspace_routes(self) -> dict[str, Any]:
        """按磁盘最新配置与 registry 状态重新编译并应用整个工作区路由清单。"""
        fresh = load_config(self.ws)
        self.config = fresh
        with contextlib.suppress(Exception):
            self.static.config = fresh
        reg = Registry(self.ws.db_path)
        reg.open()
        try:
            route_plan = compile_workspace_routes_from_state(self.ws, fresh, reg)
        finally:
            reg.close()
        result = self._apply_with_probes(route_plan, include_management=False)
        return {"applied": True, "planDigest": route_plan.digest(), **result}

    def _safe_previous_plan(self) -> RoutePlan | None:
        state = read_apply_state(self.ws) or {}
        raw = state.get("applied_plan")
        if isinstance(raw, dict):
            try:
                return RoutePlan.from_dict(raw)
            except Exception:  # noqa: BLE001
                pass
        return load_route_manifest(self.ws)

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        op_id = str(plan.get("operation_id") or "")
        self._previous[op_id] = self._safe_previous_plan()
        errors = getattr(self, "_apply_errors", None)
        if errors is None:
            errors = self._apply_errors = {}
        errors.pop(op_id, None)
        route_plan = self._build_plan(plan)
        try:
            result = self._apply_with_probes(route_plan, include_management=False)
        except Exception as exc:  # noqa: BLE001 — 保留失败阶段供显式回滚核实
            errors[op_id] = exc
            raise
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
    def _probe_tls_certificate(host: str, port: int, timeout: float = 3.0) -> dict[str, Any]:
        from local_webpage_access.visibility_manager import inspect_certificate

        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            with socket.create_connection((host, int(port)), timeout=timeout) as raw:
                with ctx.wrap_socket(raw, server_hostname=host) as tls:
                    der = tls.getpeercert(binary_form=True)
        except OSError as exc:
            return {"ok": False, "reason": f"TLS 连接失败：{exc}", "sans": []}
        if not der:
            return {"ok": False, "reason": "未取得服务器证书", "sans": []}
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
            return {"ok": False, "reason": info.get("reason") or "证书不可解析", "sans": info.get("sans") or []}
        sans = [str(item) for item in info.get("sans") or []]
        normalized = {item.strip().strip("[]").lower() for item in sans}
        if host.strip().strip("[]").lower() not in normalized:
            return {
                "ok": False,
                "reason": f"证书 SAN 未覆盖管理监听地址 {host}",
                "sans": sans,
                "certificate": info,
            }
        return {"ok": True, "sans": sans, "certificate": info}

    _listener_closed = staticmethod(listener_closed)

    def verify_retracted_listener(
        self, binding: dict[str, Any], *, attempts: int = 8, delay: float = 0.1
    ) -> bool:
        """核实撤旧后旧监听端口确实关闭（拒绝连接），避免仅凭配置推断。"""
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
            if attempt + 1 < attempts:
                time.sleep(delay)
        return False

    def apply_management_route(self, *, target_policy: Any = None) -> dict[str, Any]:
        """按磁盘最新管理范围应用工作区路由，并核实新入口/证书/旧入口清理。"""
        from local_webpage_access.config import load_config
        from local_webpage_access.visibility_apply import GatewayApplyError

        fresh = load_config(self.ws)
        self.config = fresh
        with contextlib.suppress(Exception):
            self.static.config = fresh
        previous_plan = self._safe_previous_plan()
        reg = Registry(self.ws.db_path)
        reg.open()
        try:
            route_plan = compile_workspace_routes_from_state(self.ws, fresh, reg)
        finally:
            reg.close()
        target_scope = getattr(getattr(getattr(fresh, "visibility", None), "management", None), "scope", "local")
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
            applied = self._apply_with_probes(route_plan, include_management=True)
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
        for item in entries:
            if item.get("protocol") == "https":
                cert: dict[str, Any] = {}
                for attempt in range(8):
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
        safe_plan = rollback_intersection(previous, applied, applied.workspace_id)
        # 无路由需要撤回：仅当运行态已核实为当前已应用清单（或已核实回滚到同一交集）时
        # 才可返回成功的空操作；否则仍需重新应用安全交集并由运行态核实结果决定。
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
        result = apply_route_plan(self.static, safe_plan)
        return {
            "ok": bool(result.get("ok")),
            "verified": bool(result.get("ok")) and result.get("status") == "verified",
            "rolledBack": True,
            "operation_id": op_id,
            "planDigest": safe_plan.digest(),
        }

__all__ = ["StaticVisibilityGateway"]
