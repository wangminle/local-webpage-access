"""W10.03：可见范围管理 API（快照、预览、确认、撤回、出口与管理范围）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from local_webpage_access.errors import LwaError, PathError
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
    parse_instance_visibility,
)


def _invalid_request_error(exc: Exception) -> bool:
    if isinstance(exc, (PathError, ValueError, TypeError, sqlite3.InterfaceError)):
        return True
    if isinstance(exc, sqlite3.ProgrammingError):
        return "binding parameter" in str(exc).lower()
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, sqlite3.InterfaceError):
        return True
    return isinstance(cause, sqlite3.ProgrammingError) and "binding parameter" in str(cause).lower()


def visibility_error_status(exc: Exception) -> int:
    if isinstance(exc, VisibilityConflictError):
        return status.HTTP_409_CONFLICT
    if isinstance(exc, VisibilityBlockedError):
        return status.HTTP_409_CONFLICT
    if _invalid_request_error(exc):
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def visibility_error_code(exc: Exception) -> str:
    code = getattr(exc, "code", None)
    if code:
        return str(code)
    if isinstance(exc, VisibilityConflictError):
        return "visibility_conflict"
    if isinstance(exc, VisibilityBlockedError):
        return "visibility_blocked"
    if _invalid_request_error(exc):
        return "invalid_request"
    return "visibility_error"


def request_session(request: Request) -> tuple[str, str]:
    """由服务端核验上下文推导当前管理会话的 (来源 IP, 类别)。

    优先使用管理面守卫中间件写入 ``request.state`` 的已核验决定，保证预览与
    确认提交使用同一服务端身份；绝不信任请求体自报的 sessionSource/sessionKind。
    """
    decision = getattr(getattr(request, "state", None), "manager_decision", None)
    if decision is not None:
        source = str(getattr(decision, "source_ip", "") or "")
        kind = str(getattr(decision, "source_kind", "") or "")
        if kind not in ("local", "lan", "tailscale"):
            kind = "local" if getattr(decision, "local_session", False) else "lan"
        if source:
            return source, kind
    from local_webpage_access.visibility_manager import (
        ManagerRequestContext,
        _effective_source,
        _in_tailscale,
    )

    ctx = ManagerRequestContext(
        client_host=request.client.host if request.client is not None else "",
        forwarded_for=request.headers.get("x-forwarded-for"),
        forwarded_proto=request.headers.get("x-forwarded-proto"),
        forwarded_host=request.headers.get("x-forwarded-host"),
        forwarded=request.headers.get("forwarded"),
        real_ip=request.headers.get("x-real-ip"),
    )
    source, via_gateway, local_peer = _effective_source(ctx)
    if local_peer and not via_gateway:
        return source, "local"
    return source, ("tailscale" if _in_tailscale(source) else "lan")


def request_entry_host(request: Request) -> str | None:
    """返回守卫已核实的管理入口 Host（服务端上下文，不信任请求体）。"""
    state_host = getattr(getattr(request, "state", None), "manager_entry_host", None)
    raw = str(state_host or request.headers.get("host") or "").strip()
    if not raw:
        return None
    from local_webpage_access.visibility_manager import _normalize_entry_host

    return _normalize_entry_host(raw)


def _api_gateway(workspace: Any, config: Any) -> Any:
    """网关适配器工厂（测试可替换）。"""
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    return StaticVisibilityGateway(workspace, config)


def _error_response(exc: Exception) -> JSONResponse:
    code = visibility_error_code(exc)
    http_status = visibility_error_status(exc)
    return JSONResponse(
        status_code=http_status,
        content={"error": {"code": code, "message": str(exc)}, "ok": False},
    )


def _forbidden_public_response(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "error": {"code": "public_forbidden", "message": message},
            "ok": False,
        },
    )


def _digest_from_body(body: dict[str, Any]) -> str | None:
    for key in (
        "previewDigest",
        "preview_digest",
        "confirmationDigest",
        "confirmation_digest",
    ):
        value = body.get(key)
        if value:
            return str(value)
    return None


def _private_value(body: dict[str, Any]) -> list[Any]:
    value = body.get("private")
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return list(value)
    raise ValueError("private 必须是 lan/tailscale 列表")


def register_visibility_routes(app: Any, api: Any) -> None:
    """在 SPA catch-all 前注册 /api/visibility/*；来源/令牌沿用统一管理面守卫。"""
    from local_webpage_access.visibility_manager import (
        apply_management_change,
        preview_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        apply_publish,
        outlet_status,
        preview_outlet_change,
        preview_publish,
        preview_revoke_public,
        revoke_public_instance,
    )
    from local_webpage_access.visibility_service import (
        apply_policy_change,
        preview_instance_policy,
    )
    from local_webpage_access.visibility_status import (
        collect_visibility_snapshot,
        visibility_doctor_checks,
    )

    def _state():
        ws = app.state.workspace
        # 策略写入后立即重读配置文件，避免长驻管理进程继续使用旧策略快照。
        try:
            from local_webpage_access.config import load_config

            config = load_config(ws)
        except Exception:  # noqa: BLE001 — 配置损坏时保留旧内存对象供错误路径诊断
            config = app.state.config
        registry = app.state.registry
        return ws, config, registry

    async def _body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"请求体必须是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _verified_snapshot(
        ws: Any, config: Any, registry: Any, *, instance_id: str | None = None
    ) -> dict[str, Any]:
        from local_webpage_access.visibility_status import build_visibility_probes

        probes = build_visibility_probes(ws, config, registry, include_platform=True)
        return collect_visibility_snapshot(
            ws,
            config,
            registry,
            runtime_loader=probes.get("runtime_loader"),
            listener_checker=probes.get("listener_checker"),
            host_ports=probes.get("host_ports"),
            host_port_checker=probes.get("host_port_checker"),
            gateway_running=probes.get("gateway_running"),
            docker_checker=probes.get("docker_checker"),
            wsl_checker=probes.get("wsl_checker"),
            auto_detect_gateway=False,
            instance_id=instance_id,
        )

    @app.get("/api/visibility", dependencies=[api], tags=["visibility"])
    def get_visibility_snapshot(instance_id: str | None = None) -> dict[str, Any]:
        ws, config, registry = _state()
        return {
            "ok": True,
            **_verified_snapshot(ws, config, registry, instance_id=instance_id),
        }

    @app.get("/api/visibility/doctor", dependencies=[api], tags=["visibility"])
    def get_visibility_doctor() -> dict[str, Any]:
        ws, config, registry = _state()
        return {"ok": True, **visibility_doctor_checks(ws, config=config, registry=registry)}

    @app.get("/api/visibility/outlet", dependencies=[api], tags=["visibility"])
    def get_visibility_outlet() -> Any:
        ws, config, registry = _state()
        try:
            snapshot = _verified_snapshot(ws, config, registry)
            outlet = snapshot.get("outlet") or outlet_status(registry, config)
            return {
                "ok": True,
                **outlet,
                "listeners": snapshot.get("listeners"),
                "gateway": snapshot.get("gateway"),
            }
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.get("/api/visibility/instances/{instance_id}", dependencies=[api], tags=["visibility"])
    def get_instance_visibility(instance_id: str) -> dict[str, Any]:
        ws, config, registry = _state()
        snapshot = _verified_snapshot(ws, config, registry, instance_id=instance_id)
        entry = (snapshot.get("instances") or {}).get(instance_id)
        if entry is None:
            raise HTTPException(
                status_code=404,
                detail={"error": {"code": "not_found", "message": f"实例 {instance_id} 不存在"}},
            )
        return {
            "ok": True,
            **entry,
            "recentOperations": snapshot.get("recentOperations"),
            "recentOperationsStatus": snapshot.get("recentOperationsStatus"),
        }

    def _target_from_body(body: dict[str, Any]) -> InstanceVisibilityPolicy:
        if "requested" in body and body["requested"] is not None:
            return parse_instance_visibility(body["requested"])
        lan_override = (
            {"lanNetworks": body["lanNetworks"]} if "lanNetworks" in body else {}
        )
        if "mode" in body and body.get("mode") is not None:
            public = {"mode": body["mode"], "protocol": body.get("protocol", "http")}
            return InstanceVisibilityPolicy(
                private=_private_value(body), public=public, **lan_override
            )
        public = body.get("public")
        if isinstance(public, dict) and "mode" in public and "listenHost" not in public:
            public = {"mode": public.get("mode"), "protocol": public.get("protocol", "http")}
        elif isinstance(public, dict) and public.get("mode") and (
            public.get("listenHost") is not None or public.get("listen_host") is not None
        ):
            public = {"mode": public.get("mode"), "protocol": public.get("protocol", "http")}
        return InstanceVisibilityPolicy(
            private=_private_value(body), public=public, **lan_override
        )

    def _public_args(body: dict[str, Any], policy: InstanceVisibilityPolicy) -> tuple[str, str, int, str | None]:
        binding = body.get("publicBinding") or body.get("binding") or {}
        if not isinstance(binding, dict):
            binding = {}
        public_body = body.get("public") if isinstance(body.get("public"), dict) else {}
        mode = (
            binding.get("mode")
            or public_body.get("mode")
            or body.get("mode")
            or (policy.public.mode if policy.public is not None else None)
        )
        listen_host = (
            binding.get("listenHost")
            or binding.get("listen_host")
            or public_body.get("listenHost")
            or public_body.get("listen_host")
            or body.get("listenHost")
            or body.get("listen_host")
        )
        listen_port = binding.get(
            "listenPort",
            binding.get(
                "listen_port",
                public_body.get(
                    "listenPort",
                    public_body.get(
                        "listen_port",
                        body.get("listenPort", body.get("listen_port")),
                    ),
                ),
            ),
        )
        family = (
            binding.get("addressFamily")
            or binding.get("address_family")
            or public_body.get("addressFamily")
            or public_body.get("address_family")
            or body.get("addressFamily")
            or body.get("address_family")
        )
        if not mode:
            raise ValueError("公网接入必须显式选择 mode（direct / loopback）")
        if not listen_host or not listen_port:
            raise ValueError("公网接入必须显式提供 listenHost 与 listenPort")
        if isinstance(listen_port, bool) or not isinstance(listen_port, int):
            raise ValueError("listenPort 必须是整数端口")
        return str(mode), str(listen_host), listen_port, (str(family) if family else None)

    @app.post(
        "/api/visibility/instances/{instance_id}/preview",
        dependencies=[api],
        tags=["visibility"],
    )
    async def preview_visibility_instance(instance_id: str, request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state()
            target = _target_from_body(body)
            if target.public is not None:
                mode, host, port, family = _public_args(body, target)
                preview = await run_in_threadpool(
                    preview_publish,
                    ws,
                    registry,
                    instance_id,
                    mode=mode,
                    listen_host=host,
                    listen_port=port,
                    address_family=family,
                    private=list(target.private),
                    lan_networks=target.lanNetworks,
                    config=config,
                    gateway=_api_gateway(ws, config),
                    alias=body.get("alias"),
                )
            else:
                preview = await run_in_threadpool(
                    preview_instance_policy,
                    registry,
                    instance_id,
                    target,
                    config=config,
                    gateway=_api_gateway(ws, config),
                    alias=body.get("alias"),
                )
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post(
        "/api/visibility/instances/{instance_id}/apply",
        dependencies=[api],
        tags=["visibility"],
    )
    async def apply_visibility_instance(instance_id: str, request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state()
            digest = _digest_from_body(body)
            target = _target_from_body(body)
            gateway = _api_gateway(ws, config)
            if target.public is not None:
                mode, host, port, family = _public_args(body, target)
                result = await run_in_threadpool(
                    apply_publish,
                    ws,
                    registry,
                    instance_id,
                    mode=mode,
                    listen_host=host,
                    listen_port=port,
                    address_family=family,
                    private=list(target.private),
                    lan_networks=target.lanNetworks,
                    preview_digest=digest,
                    confirmed=body.get("confirmed") is True,
                    gateway=gateway,
                    config=config,
                    expected_revision=body.get("expectedRevision", body.get("expected_revision")),
                    operation_id=body.get("operationId", body.get("operation_id")),
                    alias=body.get("alias"),
                )
            else:
                result = await run_in_threadpool(
                    apply_policy_change,
                    registry,
                    instance_id,
                    target,
                    gateway=gateway,
                    preview_digest=digest,
                    expected_revision=body.get("expectedRevision", body.get("expected_revision")),
                    confirmed=body.get("confirmed") is True,
                    operation_id=body.get("operationId", body.get("operation_id")),
                    config=config,
                    alias=body.get("alias"),
                )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post(
        "/api/visibility/instances/{instance_id}/revoke",
        dependencies=[api],
        tags=["visibility"],
    )
    async def revoke_visibility_instance(instance_id: str, request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state()
            gateway = _api_gateway(ws, config)
            if body.get("preview") or body.get("previewOnly") or body.get("preview_only"):
                preview = await run_in_threadpool(
                    preview_revoke_public,
                    registry,
                    instance_id,
                    config=config,
                    gateway=gateway,
                )
                return {"ok": True, "preview": preview}
            digest = _digest_from_body(body)
            result = await run_in_threadpool(
                revoke_public_instance,
                registry,
                instance_id,
                preview_digest=digest,
                confirmed=body.get("confirmed") is True,
                gateway=gateway,
                config=config,
                expected_revision=body.get("expectedRevision", body.get("expected_revision")),
                operation_id=body.get("operationId", body.get("operation_id")),
            )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/outlet/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_outlet(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state()
            if "enabled" not in body or not isinstance(body.get("enabled"), bool):
                raise ValueError("enabled 必须是布尔值")
            preview = await run_in_threadpool(
                preview_outlet_change,
                ws,
                registry,
                bool(body["enabled"]),
                config=config,
                gateway=_api_gateway(ws, config),
            )
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/outlet/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_outlet(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state()
            if "enabled" not in body or not isinstance(body.get("enabled"), bool):
                raise ValueError("enabled 必须是布尔值")
            result = await run_in_threadpool(
                apply_outlet_change,
                ws,
                registry,
                bool(body["enabled"]),
                preview_digest=_digest_from_body(body),
                confirmed=body.get("confirmed") is True,
                config=config,
                gateway=_api_gateway(ws, config),
            )
            failed = result.get("failed") if isinstance(result, dict) else None
            if failed or (isinstance(result, dict) and result.get("possiblyPublic")):
                message = "停用公网出口未能完全清理部分入口；相关授权保持待处理状态，请重试或人工核实"
                return JSONResponse(
                    status_code=status.HTTP_409_CONFLICT,
                    content={
                        "ok": False,
                        "error": {"code": "outlet_partial_failure", "message": message},
                        **result,
                    },
                )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/defaults/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_defaults(request: Request) -> Any:
        from local_webpage_access.visibility_manager import preview_application_default_change

        try:
            body = await _body(request)
            ws, config, _ = _state()
            private = _private_value(body)
            if any(str(item) not in ("lan", "tailscale") for item in private):
                return _forbidden_public_response("应用默认值仅允许 lan / tailscale，禁止 public")
            preview = await run_in_threadpool(
                preview_application_default_change, ws, private, config=config
            )
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/defaults/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_defaults(request: Request) -> Any:
        from local_webpage_access.visibility_manager import apply_application_default_change

        try:
            body = await _body(request)
            ws, config, _ = _state()
            private = _private_value(body)
            if any(str(item) not in ("lan", "tailscale") for item in private):
                return _forbidden_public_response("应用默认值仅允许 lan / tailscale，禁止 public")
            result = await run_in_threadpool(
                apply_application_default_change,
                ws,
                private,
                preview_digest=_digest_from_body(body) or "",
                config=config,
            )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/management/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_management(request: Request) -> Any:
        try:
            body = await _body(request)
            _, config, _ = _state()
            session_source, session_kind = request_session(request)
            if getattr(config, "visibility", None) is None:
                raise VisibilityBlockedError("旧工作区尚未启用可见范围新模型")
            preview = await run_in_threadpool(
                preview_management_change,
                config.visibility.management,
                body.get("target") or body,
                session_source=session_source,
                session_kind=session_kind,
                entry_host=request_entry_host(request),
            )
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/management/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_management(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, _ = _state()
            session_source, session_kind = request_session(request)
            # 探测会经新入口回到当前服务，不能占住处理健康请求的事件循环。
            result = await run_in_threadpool(
                apply_management_change, ws,
                body.get("target") or {k: v for k, v in body.items() if k in ("scope", "networks")},
                preview_digest=_digest_from_body(body) or "",
                confirmed=body.get("confirmed") is True,
                session_source=session_source,
                session_kind=session_kind,
                entry_host=request_entry_host(request),
                gateway=_api_gateway(ws, config),
            )
            # 让当前长驻管理进程立即使用新策略（下一次请求守卫也按磁盘刷新）。
            try:
                from local_webpage_access.config import load_config

                app.state.config = load_config(ws)
                st = Path(ws.config_path).stat()
                app.state._visibility_config_stamp = (st.st_mtime_ns, st.st_size)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/preflight", dependencies=[api], tags=["visibility"])
    async def visibility_preflight(request: Request) -> Any:
        from local_webpage_access.visibility_publish import preflight_public_checks

        try:
            body = await _body(request)
            ws, _, _ = _state()
            instance_id = str(body.get("instanceId") or body.get("instance_id") or "")
            if not instance_id:
                raise ValueError("缺少 instanceId")
            checks = await run_in_threadpool(
                preflight_public_checks,
                ws,
                instance_id,
                protocol=str(body.get("protocol") or "http"),
                mode=str(body.get("mode") or "direct"),
                observations=body.get("observations") if isinstance(body.get("observations"), dict) else None,
            )
            return {
                "ok": True,
                "checks": checks,
                "allPassed": all(item["status"] == "pass" for item in checks),
            }
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)


    @app.post("/api/visibility/reservations/release", dependencies=[api], tags=["visibility"])
    async def release_visibility_reservation(request: Request) -> Any:
        try:
            from local_webpage_access.visibility_store import release_reservation

            body = await _body(request)
            _, _, registry = _state()
            evidence_raw = body.get("evidence") if isinstance(body.get("evidence"), dict) else {}
            evidence = {
                "active_connections": evidence_raw.get(
                    "activeConnections",
                    evidence_raw.get("active_connections", body.get("activeConnections")),
                ),
                "backend_clear": evidence_raw.get(
                    "backendClear",
                    evidence_raw.get(
                        "backend_clear",
                        body.get("backendClear", body.get("backend_clear")),
                    ),
                ),
                "external_mapping": evidence_raw.get(
                    "externalMapping",
                    evidence_raw.get(
                        "external_mapping",
                        body.get("externalMapping", body.get("external_mapping")),
                    ),
                ),
            }
            reservation = await run_in_threadpool(
                release_reservation,
                registry,
                port=int(body.get("port") or 0),
                address_family=str(
                    body.get("addressFamily") or body.get("address_family") or "ipv4"
                ),
                listen_host=str(
                    body.get("listenHost") or body.get("listen_host") or ""
                ),
                alias=body.get("alias"),
                verified_clear=body.get("confirmed") is True,
                confirmed_by=body.get("confirmedBy") or body.get("confirmed_by"),
                release_reason=body.get("reason") or body.get("releaseReason") or "",
                release_evidence=evidence,
            )
            return {"ok": True, "reservation": reservation}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/recover", dependencies=[api], tags=["visibility"])
    @app.post("/api/visibility/recover-blocked", dependencies=[api], tags=["visibility"])
    async def recover_visibility_blocked_gateway(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, _ = _state()
            gateway = _api_gateway(ws, config)
            if body.get("confirmed") is not True:
                raise LwaError(
                    "受保护恢复必须在请求中显式确认 confirmed=true",
                    code="missing_confirmation",
                )
            result = await run_in_threadpool(
                gateway.recover_blocked_routes,
                confirmed_by=str(
                    body.get("confirmedBy") or body.get("confirmed_by") or ""
                ),
                reason=str(body.get("reason") or ""),
            )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
        ) as exc:
            return _error_response(exc)


__all__ = [
    "register_visibility_routes",
    "request_session",
    "visibility_error_code",
    "visibility_error_status",
]