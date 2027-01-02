"""W10.03：可见范围管理 API（快照、预览、确认、撤回、出口与管理范围）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, status
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from local_webpage_access.errors import LwaError, PathError
from local_webpage_access.logging import get_logger
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
    parse_instance_visibility,
    workspace_visibility_revision,
)

log = get_logger("manager.visibility")


def _invalid_request_error(exc: Exception) -> bool:
    if isinstance(exc, (PathError, ValueError, TypeError, sqlite3.InterfaceError)):
        return True
    if isinstance(exc, sqlite3.ProgrammingError):
        return "binding parameter" in str(exc).lower()
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, sqlite3.InterfaceError):
        return True
    return isinstance(cause, sqlite3.ProgrammingError) and "binding parameter" in str(cause).lower()


_CONFLICT_ERROR_CODES = frozenset(
    {
        "missing_confirmation",
        "confirmation_required",
        "stale_preview",
        "blocked",
        "visibility_conflict",
        "visibility_blocked",
        "operation_in_progress",
        "port_conflict",
        "reservation_in_use",
        "review_required",
        "outlet_partial_failure",
        "management_rollback_unconfirmed",
        "CONFIG_ERROR",
    }
)


def _is_old_workspace_exception(exc: Exception) -> bool:
    """旧工作区未启用可见范围新模型/缺少表时统一映射为 old_workspace。"""
    code = str(getattr(exc, "code", "") or "")
    if code == "old_workspace":
        return True
    message = str(exc)
    if any(
        marker in message
        for marker in (
            "旧工作区",
            "未启用可见范围新模型",
            "visibility-migrate-preview",
            "visibility-migrate-apply",
        )
    ):
        return True
    if isinstance(exc, sqlite3.OperationalError):
        low = message.lower()
        if "no such table" in low or "no such column" in low:
            return True
    return False


def visibility_error_status(exc: Exception) -> int:
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        GatewayIsolationError,
    )

    if isinstance(exc, GatewayIsolationError):
        return status.HTTP_409_CONFLICT
    if isinstance(exc, GatewayApplyError):
        return status.HTTP_500_INTERNAL_SERVER_ERROR
    if _is_old_workspace_exception(exc):
        return status.HTTP_409_CONFLICT
    if str(getattr(exc, "code", "") or "") == "not_found":
        return status.HTTP_404_NOT_FOUND
    if isinstance(exc, sqlite3.OperationalError) and "no such table" in str(exc).lower():
        return status.HTTP_409_CONFLICT
    code = str(getattr(exc, "code", "") or "")
    if isinstance(exc, (VisibilityConflictError, VisibilityBlockedError)):
        return status.HTTP_409_CONFLICT
    if code in _CONFLICT_ERROR_CODES:
        return status.HTTP_409_CONFLICT
    if _invalid_request_error(exc):
        return status.HTTP_400_BAD_REQUEST
    if isinstance(exc, LwaError):
        return status.HTTP_400_BAD_REQUEST
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def visibility_error_code(exc: Exception) -> str:
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        GatewayIsolationError,
    )

    if isinstance(exc, GatewayIsolationError):
        return str(getattr(exc, "code", None) or "gateway_isolation_error")
    if isinstance(exc, GatewayApplyError):
        return str(getattr(exc, "code", None) or "gateway_apply_error")
    if _is_old_workspace_exception(exc):
        return "old_workspace"
    code = getattr(exc, "code", None)
    if code:
        return str(code)
    if isinstance(exc, VisibilityConflictError):
        return "visibility_conflict"
    if isinstance(exc, VisibilityBlockedError):
        return "visibility_blocked"
    if _invalid_request_error(exc):
        return "invalid_request"
    if isinstance(exc, sqlite3.OperationalError):
        return "old_workspace"
    return "visibility_error"


def _joined_header(headers: Any, name: str) -> str | None:
    """同名头全部值逗号合并；避免重复转发头只读首值造成来源误判。"""
    getlist = getattr(headers, "getlist", None)
    if callable(getlist):
        values = [str(item) for item in (getlist(name) or [])]
    else:
        raw = headers.get(name)
        values = [] if raw is None else [str(raw)]
    return ",".join(values) if values else None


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
        forwarded_for=_joined_header(request.headers, "x-forwarded-for"),
        forwarded_proto=_joined_header(request.headers, "x-forwarded-proto"),
        forwarded_host=_joined_header(request.headers, "x-forwarded-host"),
        forwarded=_joined_header(request.headers, "forwarded"),
        real_ip=_joined_header(request.headers, "x-real-ip"),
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


_PUBLIC_INTERNAL_MESSAGE = "服务器内部错误；请凭错误响应中的 traceId 关联服务端日志"


def _error_response(exc: Exception) -> JSONResponse:
    from local_webpage_access.redaction import redact_text
    from local_webpage_access.request_context import (
        current_trace_id,
        current_workspace_root,
        new_trace_id,
    )

    code = visibility_error_code(exc)
    http_status = visibility_error_status(exc)
    trace = current_trace_id() or new_trace_id()
    root = current_workspace_root()
    if http_status >= 500:
        log.error(
            "visibility error traceId=%s type=%s detail=%s",
            trace,
            type(exc).__name__,
            redact_text(str(exc), root),
        )
        message: Any = _PUBLIC_INTERNAL_MESSAGE
    else:
        message = redact_text(str(exc), root)
    return JSONResponse(
        status_code=http_status,
        content={
            "error": {
                "code": code,
                "message": message if isinstance(message, str) else str(exc),
                "traceId": trace,
            },
            "ok": False,
        },
        headers={"X-LWA-Trace-ID": trace},
    )


def _forbidden_public_response(message: str) -> JSONResponse:
    from local_webpage_access.redaction import redact_text
    from local_webpage_access.request_context import (
        current_trace_id,
        current_workspace_root,
        new_trace_id,
    )

    trace = current_trace_id() or new_trace_id()
    return JSONResponse(
        status_code=status.HTTP_403_FORBIDDEN,
        content={
            "error": {
                "code": "public_forbidden",
                "message": redact_text(message, current_workspace_root()),
                "traceId": trace,
            },
            "ok": False,
        },
        headers={"X-LWA-Trace-ID": trace},
    )


def _direct_error_response(
    status_code: int,
    code: str,
    message: str,
    *,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    """M8：直出错误 JSONResponse 统一带 traceId/脱敏，保留原有附加字段结构。"""
    from local_webpage_access.redaction import redact_payload, redact_text
    from local_webpage_access.request_context import (
        current_trace_id,
        current_workspace_root,
        new_trace_id,
    )

    trace = current_trace_id() or new_trace_id()
    root = current_workspace_root()
    safe_message: Any = message if status_code < 500 else _PUBLIC_INTERNAL_MESSAGE
    content: dict[str, Any] = {
        "ok": False,
        "error": {
            "code": code,
            "message": redact_text(safe_message, root)
            if isinstance(safe_message, str)
            else safe_message,
            "traceId": trace,
        },
    }
    if extra:
        cleaned = redact_payload(extra, root)
        if isinstance(cleaned, dict):
            content.update(cleaned)
    return JSONResponse(
        status_code=status_code,
        content=content,
        headers={"X-LWA-Trace-ID": trace},
    )


_MISSING = object()


def _digest_from_body(body: dict[str, Any]) -> str | None:
    values: list[str] = []
    for key in (
        "previewDigest",
        "preview_digest",
        "confirmationDigest",
        "confirmation_digest",
    ):
        value = body.get(key)
        if value is not None and value != "":
            if not isinstance(value, str):
                raise ValueError(f"{key} 必须是字符串")
            values.append(value)
    if len(set(values)) > 1:
        raise ValueError("预览摘要字段存在冲突")
    return values[0] if values else None


def _alias_value(body: dict[str, Any], camel: str, snake: str, *, default: Any = None) -> Any:
    present = []
    if camel in body and body[camel] is not None:
        present.append((camel, body[camel]))
    if snake in body and body[snake] is not None:
        present.append((snake, body[snake]))
    if not present:
        return default
    first = present[0][1]
    for _name, value in present[1:]:
        if type(value) is not type(first) or value != first:
            raise ValueError(f"{camel}/{snake} 字段存在冲突")
    return first


def _optional_revision(body: dict[str, Any]) -> int | None:
    value = _alias_value(body, "expectedRevision", "expected_revision", default=None)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expectedRevision 必须是整数")
    if value < 1:
        raise ValueError("expectedRevision 必须大于等于 1")
    return value


def _optional_operation_id(body: dict[str, Any]) -> str | None:
    value = _alias_value(body, "operationId", "operation_id", default=None)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("operationId 必须是非空字符串")
    return value.strip()


def _optional_alias(body: dict[str, Any]) -> str | None:
    value = body.get("alias")
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("alias 必须是字符串")
    if not value.strip():
        return None
    return value.strip()


def _private_value(body: dict[str, Any], *, missing_default: Any = _MISSING) -> Any:
    if "private" not in body or body.get("private") is None:
        return [] if missing_default is _MISSING else missing_default
    value = body.get("private")
    if isinstance(value, str):
        result = [value]
    elif isinstance(value, list):
        result = list(value)
    else:
        raise ValueError("private 必须是 lan/tailscale 列表")
    for item in result:
        if not isinstance(item, str):
            raise ValueError("private 必须只包含 lan/tailscale 字符串")
    return result


def _strict_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} 必须是整数")
    return value


def _current_private_scopes(registry: Any, instance_id: str) -> list[str]:
    from local_webpage_access.visibility_store import get_instance_state

    try:
        state = get_instance_state(registry, instance_id)
    except Exception:  # noqa: BLE001 — 兼容无 registry 的路由参数校验测试
        return []
    if not state:
        return []
    return list(state.get("private_scope") or [])


def _current_http_share_scopes(registry: Any, instance_id: str) -> list[str]:
    from local_webpage_access.visibility_store import get_instance_state

    try:
        state = get_instance_state(registry, instance_id)
    except Exception:  # noqa: BLE001 — 兼容无 registry 的路由参数校验测试
        return []
    if not state:
        return []
    return list(state.get("http_share_scopes") or [])


_DIGEST_KEYS = (
    "previewDigest",
    "preview_digest",
    "confirmationDigest",
    "confirmation_digest",
)
_DEFAULTS_ALLOWED_FIELDS = frozenset(
    {
        "private",
        "preview",
        "previewOnly",
        "preview_only",
        "confirmed",
        "operationId",
        "operation_id",
        "expectedRevision",
        "expected_revision",
        *_DIGEST_KEYS,
    }
)
_OUTLET_ALLOWED_FIELDS = frozenset(
    {
        "enabled",
        "preview",
        "previewOnly",
        "preview_only",
        "confirmed",
        "operationId",
        "operation_id",
        "expectedRevision",
        "expected_revision",
        *_DIGEST_KEYS,
    }
)
_MANAGEMENT_BODY_FIELDS = frozenset(
    {
        "target",
        "scope",
        "networks",
        "preview",
        "previewOnly",
        "preview_only",
        "confirmed",
        "operationId",
        "operation_id",
        "expectedRevision",
        "expected_revision",
        *_DIGEST_KEYS,
        # 兼容旧客户端发送但必须被服务端忽略的会话字段（绝不信任请求体）
        "sessionSource",
        "sessionKind",
        "session_source",
        "session_kind",
    }
)
_COMPLETE_REVIEW_ALLOWED_FIELDS = frozenset(
    {
        "reviewedBy",
        "reviewed_by",
        "note",
        "sourceIdentity",
        "source_identity",
    }
)


def _parse_defaults_body(body: dict[str, Any]) -> list[str]:
    if "public" in body:
        raise _PublicForbidden("应用默认值仅允许 lan / tailscale，禁止 public")
    if "mode" in body:
        raise ValueError("应用默认值不接受公网 mode 字段；仅允许 private（lan/tailscale）")
    unknown = sorted(set(body) - _DEFAULTS_ALLOWED_FIELDS)
    if unknown:
        raise ValueError("未知应用默认值字段：" + ", ".join(unknown))
    private = _private_value(body)
    if any(str(item) == "public" for item in private):
        raise _PublicForbidden("应用默认值仅允许 lan / tailscale，禁止 public")
    unknown_scopes = [
        item for item in private if str(item) not in ("lan", "tailscale")
    ]
    if unknown_scopes:
        raise ValueError(
            "未知私网范围："
            + ", ".join(repr(str(item)) for item in unknown_scopes)
            + "；仅允许 lan / tailscale（不接受大小写或空白变体）"
        )
    return private


class _PublicForbidden(Exception):
    """内部标记：默认值 API 显式提交 public（映射 403）。"""


def _parse_outlet_body(body: dict[str, Any], *, require_enabled: bool = True) -> bool:
    unknown = sorted(set(body) - _OUTLET_ALLOWED_FIELDS)
    if unknown:
        raise ValueError("未知出口字段：" + ", ".join(unknown))
    raw = body.get("enabled")
    if require_enabled and type(raw) is not bool:
        raise ValueError("enabled 必须是布尔值")
    if raw is not None and type(raw) is not bool:
        raise ValueError("enabled 必须是布尔值")
    return bool(raw)


def _parse_management_body(body: dict[str, Any]) -> dict[str, Any]:
    unknown = sorted(set(body) - _MANAGEMENT_BODY_FIELDS)
    if unknown:
        raise ValueError("未知管理范围字段：" + ", ".join(unknown))
    has_target = "target" in body and body.get("target") is not None
    top_shape = [key for key in ("scope", "networks") if key in body]
    if has_target and top_shape:
        raise ValueError(
            "target 与顶层 scope/networks 不能同时使用：" + ", ".join(top_shape)
        )
    if has_target:
        target = body.get("target")
        if not isinstance(target, dict):
            raise ValueError("target 必须是对象")
        unknown_target = sorted(set(target) - {"scope", "networks"})
        if unknown_target:
            raise ValueError("target 包含未知字段：" + ", ".join(unknown_target))
        return dict(target)
    return {key: body[key] for key in top_shape}


def _is_public_forbidden(exc: Exception) -> bool:
    return isinstance(exc, _PublicForbidden)


_PUBLIC_FIELD_MAP = {
    "mode": "mode",
    "protocol": "protocol",
    "listenHost": "listen_host",
    "listen_host": "listen_host",
    "listenPort": "listen_port",
    "listen_port": "listen_port",
    "addressFamily": "address_family",
    "address_family": "address_family",
}
_PUBLIC_GROUP_ALLOWED = frozenset(_PUBLIC_FIELD_MAP)
_PUBLIC_TOP_FIELDS = frozenset(
    {
        "mode",
        "protocol",
        "listenHost",
        "listen_host",
        "listenPort",
        "listen_port",
        "addressFamily",
        "address_family",
        "public",
        "publicBinding",
        "binding",
    }
)
_INSTANCE_ALLOWED_FIELDS = frozenset(
    {
        *_PUBLIC_TOP_FIELDS,
        "private",
        "lanNetworks",
        "lan_networks",
        "httpShareScopes",
        "http_share_scopes",
        "requested",
        "alias",
        "preview",
        "previewDigest",
        "preview_digest",
        "confirmationDigest",
        "confirmation_digest",
        "confirmed",
        "expectedRevision",
        "expected_revision",
        "operationId",
        "operation_id",
    }
)
_REVOKE_ALLOWED_FIELDS = frozenset(
    {
        "preview",
        "previewOnly",
        "preview_only",
        "previewDigest",
        "preview_digest",
        "confirmationDigest",
        "confirmation_digest",
        "confirmed",
        "expectedRevision",
        "expected_revision",
        "operationId",
        "operation_id",
        "alias",
    }
)


def _merge_public_group(groups: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for label, group in groups:
        if not isinstance(group, dict):
            raise ValueError(f"{label} 必须是对象")
        unknown = sorted(set(group) - _PUBLIC_GROUP_ALLOWED)
        if unknown:
            raise ValueError(f"{label} 包含未知字段：{', '.join(unknown)}")
        for raw_key, value in group.items():
            key = _PUBLIC_FIELD_MAP[raw_key]
            if key in merged and (type(merged[key]) is not type(value) or merged[key] != value):
                raise ValueError(f"公网配置字段冲突：{key}")
            merged[key] = value
    return merged


def _current_instance_public_binding(registry: Any, instance_id: str) -> dict[str, Any] | None:
    """读取实例当前活动（或撤回中）公网绑定；用于缺省 public 时保留既有授权。"""
    from local_webpage_access.visibility_service import _current_public_binding
    from local_webpage_access.visibility_store import get_instance_state

    try:
        state = get_instance_state(registry, instance_id)
    except Exception:  # noqa: BLE001
        return None
    if not state:
        return None
    identity = state.get("identity") or state.get("instance_identity")
    if not identity:
        return None
    try:
        binding = _current_public_binding(registry, instance_id, str(identity))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(binding, dict) or not binding.get("mode"):
        return None
    return dict(binding)


def _parse_instance_payload(
    body: dict[str, Any], registry: Any, instance_id: str
) -> tuple[
    InstanceVisibilityPolicy,
    tuple[str, str, int, str | None] | None,
    bool,
    dict[str, Any] | None,
]:
    """统一解析实例可见范围请求：单一结构、拒绝冲突/未知/不完整公网配置。

    返回 ``(policy, binding_tuple, explicit_public, preserved_binding)``。
    未显式提供 public/公网字段时保留实例既有公网授权（不静默撤回）；
    显式 ``public=false`` 或 ``requested.public=null`` 才清空。
    """
    unknown = sorted(set(body) - _INSTANCE_ALLOWED_FIELDS)
    if unknown:
        raise ValueError("未知可见范围字段：" + ", ".join(unknown))
    # 元数据字段类型提前校验（即使预览也要拒绝非法类型）。
    _optional_revision(body)
    _optional_operation_id(body)
    _optional_alias(body)
    _digest_from_body(body)

    current_binding = _current_instance_public_binding(registry, instance_id)
    preserved_binding: dict[str, Any] | None = None

    requested_present = "requested" in body and body.get("requested") is not None
    if requested_present:
        shape_keys = sorted(
            set(body)
            & (
                _PUBLIC_TOP_FIELDS
                | {
                    "private",
                    "lanNetworks",
                    "lan_networks",
                    "httpShareScopes",
                    "http_share_scopes",
                }
            )
        )
        if shape_keys:
            raise ValueError(
                "requested 与顶层策略字段不能同时使用：" + ", ".join(shape_keys)
            )
        raw = body["requested"]
        if not isinstance(raw, dict):
            raise ValueError("requested 必须是可见范围策略对象")
        requested = dict(raw)
        if "lan_networks" in requested:
            if "lanNetworks" in requested and requested["lanNetworks"] != requested["lan_networks"]:
                raise ValueError("lanNetworks/lan_networks 字段存在冲突")
            requested["lanNetworks"] = requested.pop("lan_networks")
        if "http_share_scopes" in requested:
            if (
                "httpShareScopes" in requested
                and requested["httpShareScopes"] != requested["http_share_scopes"]
            ):
                raise ValueError("httpShareScopes/http_share_scopes 字段存在冲突")
            requested["httpShareScopes"] = requested.pop("http_share_scopes")
        share_provided = "httpShareScopes" in requested
        raw_share = requested.get("httpShareScopes", _MISSING)
        binding: tuple[str, str, int, str | None] | None = None
        if "private" not in requested or requested.get("private") is None:
            requested["private"] = _current_private_scopes(registry, instance_id)
        requested["httpShareScopes"] = _resolve_payload_http_share(
            requested["private"],
            current=_current_http_share_scopes(registry, instance_id),
            requested=raw_share,
            provided=share_provided,
        )
        explicit_public = False
        raw_public = requested.get("public", _MISSING)
        if raw_public is False or raw_public is None:
            requested.pop("public", None)
            explicit_public = False
        elif raw_public is not _MISSING:
            pub_raw = raw_public
            if not isinstance(pub_raw, dict):
                raise ValueError("requested.public 必须是对象")
            merged = _merge_public_group([("requested.public", pub_raw)])
            cleaned: dict[str, Any] = {}
            if "mode" in pub_raw:
                cleaned["mode"] = pub_raw["mode"]
            if "protocol" in pub_raw:
                cleaned["protocol"] = pub_raw["protocol"]
            if "listen_host" in merged or "listen_port" in merged or "address_family" in merged:
                binding = _finalize_public_binding(merged, source="requested.public")
            requested["public"] = cleaned
            explicit_public = True
        elif current_binding is not None:
            # 缺省 public：保留现有公网方式与绑定，绝不随私网变更静默撤回。
            requested["public"] = {
                "mode": current_binding["mode"],
                "protocol": current_binding.get("protocol") or "http",
            }
            preserved_binding = dict(current_binding)
        policy = parse_instance_visibility(requested)
        if policy.public is not None and binding is None and preserved_binding is None:
            raise ValueError(
                "requested.public 公网配置不完整：必须同时提供 listenHost 与 listenPort"
            )
        return policy, binding, bool(explicit_public and policy.public is not None), preserved_binding

    private_arg = _private_value(body, missing_default=None)
    if private_arg is None:
        target_private = _current_private_scopes(registry, instance_id)
    else:
        target_private = list(private_arg)

    if "httpShareScopes" in body and "http_share_scopes" in body:
        if body["httpShareScopes"] != body["http_share_scopes"]:
            raise ValueError("httpShareScopes/http_share_scopes 字段存在冲突")
    share_provided = "httpShareScopes" in body or "http_share_scopes" in body
    raw_share = (
        body["httpShareScopes"]
        if "httpShareScopes" in body
        else body.get("http_share_scopes", _MISSING)
    )
    target_http_share = _resolve_payload_http_share(
        target_private,
        current=_current_http_share_scopes(registry, instance_id),
        requested=raw_share,
        provided=share_provided,
    )

    lan_override: dict[str, Any] = {}
    if "lanNetworks" in body and "lan_networks" in body:
        if body["lanNetworks"] != body["lan_networks"]:
            raise ValueError("lanNetworks/lan_networks 字段存在冲突")
    if "lanNetworks" in body:
        lan_override["lanNetworks"] = body["lanNetworks"]
    elif "lan_networks" in body:
        lan_override["lanNetworks"] = body["lan_networks"]

    public_value = body.get("public", _MISSING)
    if public_value is not _MISSING and public_value is not None and not isinstance(
        public_value, (dict, bool)
    ):
        raise ValueError("public 必须是对象或布尔值")
    binding: tuple[str, str, int, str | None] | None = None
    public_policy: dict[str, Any] | None = None

    provided_public_keys = {
        key
        for key in (
            "mode",
            "protocol",
            "listenHost",
            "listen_host",
            "listenPort",
            "listen_port",
            "addressFamily",
            "address_family",
            "publicBinding",
            "binding",
        )
        if key in body and body.get(key) is not None
    }
    explicit_clear_public = public_value is False or (
        "public" in body and public_value is None
    )
    if explicit_clear_public:
        conflict_keys = sorted(provided_public_keys)
        if conflict_keys:
            raise ValueError(
                "public=false/null 与公网配置字段不能同时使用：" + ", ".join(conflict_keys)
            )
    else:
        groups: list[tuple[str, dict[str, Any]]] = []
        public_declared = public_value is True or isinstance(public_value, dict)
        if isinstance(public_value, dict):
            groups.append(("public", public_value))
        for key, label in (("publicBinding", "publicBinding"), ("binding", "binding")):
            if key in body and body.get(key) is not None:
                if not isinstance(body[key], dict):
                    raise ValueError(f"{label} 必须是对象")
                groups.append((label, body[key]))
                public_declared = True
        top_group = {
            key: body[key]
            for key in (
                "mode",
                "protocol",
                "listenHost",
                "listen_host",
                "listenPort",
                "listen_port",
                "addressFamily",
                "address_family",
            )
            if key in body and body.get(key) is not None
        }
        if top_group:
            groups.append(("top-level", top_group))
            public_declared = True
        if public_declared:
            merged = _merge_public_group(groups)
            binding = _finalize_public_binding(merged, source="public")
            public_policy = {
                "mode": binding[0],
                "protocol": "http",
            }
        elif current_binding is not None:
            public_policy = {
                "mode": current_binding["mode"],
                "protocol": current_binding.get("protocol") or "http",
            }
            preserved_binding = dict(current_binding)

    policy_data: dict[str, Any] = {
        "private": target_private,
        "httpShareScopes": target_http_share,
        "public": public_policy,
        **lan_override,
    }
    policy = parse_instance_visibility(policy_data)
    return policy, binding, bool(public_policy is not None and binding is not None), preserved_binding


def _resolve_payload_http_share(
    private: Any,
    *,
    current: list[str],
    requested: Any,
    provided: bool,
) -> list[str]:
    from local_webpage_access.visibility_policy import resolve_http_share_scopes

    try:
        private_list = list(private or [])
    except TypeError:
        private_list = []
    return list(
        resolve_http_share_scopes(
            private_list,
            current=current,
            requested=None if requested is _MISSING else requested,
            requested_provided=provided,
        )
    )


def _finalize_public_binding(
    merged: dict[str, Any], *, source: str
) -> tuple[str, str, int, str | None]:
    from local_webpage_access.visibility_policy import (
        validate_listen_target,
        validate_public_mode,
    )

    mode = merged.get("mode")
    if not mode:
        raise ValueError(f"{source} 公网配置缺少 mode（direct / loopback）")
    mode = validate_public_mode(mode)
    protocol = merged.get("protocol", "http")
    if protocol is None:
        protocol = "http"
    if protocol != "http":
        raise ValueError("专用公网入口仅支持 http；HTTPS 请使用 loopback")
    host = merged.get("listen_host")
    port = merged.get("listen_port")
    family = merged.get("address_family")
    if host is None or port is None:
        raise ValueError(
            f"{source} 公网配置不完整：必须同时提供 listenHost 与 listenPort"
        )
    if not isinstance(host, str) or not host.strip():
        raise ValueError("listenHost 必须是非空字符串")
    if isinstance(port, bool) or not isinstance(port, int):
        raise ValueError("listenPort 必须是整数端口")
    if family is not None and not isinstance(family, str):
        raise ValueError("addressFamily 必须是 ipv4 / ipv6")
    family_value, host_value, port_value = validate_listen_target(
        mode, host, port, family
    )
    return mode, host_value, port_value, family_value


def register_visibility_routes(app: Any, api: Any) -> None:
    """在 SPA catch-all 前注册 /api/visibility/*；来源/令牌沿用统一管理面守卫。"""
    from local_webpage_access.visibility_manager import (
        apply_management_change,
        management_tls_requirements,
        parse_management_policy,
        preview_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        apply_publish,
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

    def _state(*, strict: bool = False):
        ws = app.state.workspace
        # 策略写入/预览必须从磁盘重新读取配置；配置损坏时阻断而不是回退旧内存快照。
        if strict:
            from local_webpage_access.config import load_config

            try:
                config = load_config(ws)
                if config.visibility is None and getattr(app.state.config, "visibility", None) is not None:
                    raise LwaError("工作区配置或可见范围策略缺失，请先恢复配置", code="CONFIG_ERROR")
            except AttributeError:
                # 仅兼容测试注入的无 config_path 假工作区；真实配置损坏仍按 ConfigError 阻断。
                if hasattr(ws, "config_path"):
                    raise
                config = app.state.config
            return ws, config, app.state.registry
        try:
            from local_webpage_access.config import load_config

            config = load_config(ws)
        except Exception:  # noqa: BLE001 — 只读诊断保留旧内存对象
            config = app.state.config
        registry = app.state.registry
        return ws, config, registry

    def _commit_instance(ws, expected_config, action, *args, **kwargs):
        # 解析请求后可能排队等待其他写操作，必须在持锁后复核网关所依据的配置。
        from local_webpage_access.visibility_service import visibility_operation_lock

        with visibility_operation_lock(ws):
            _, current, _ = _state(strict=True)
            if current != expected_config:
                raise VisibilityConflictError("工作区配置已变更，请重新预览")
            return action(*args, **kwargs)

    async def _body(request: Request) -> dict[str, Any]:
        try:
            data = await request.json()
        except Exception as exc:  # noqa: BLE001
            raise ValueError(f"请求体必须是合法 JSON：{exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return data

    def _require_new_workspace(config: Any) -> None:
        if getattr(config, "visibility", None) is None:
            exc = VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型；请先运行 "
                "`lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
            exc.code = "old_workspace"  # type: ignore[attr-defined]
            raise exc

    def _require_workspace_revision(config: Any, expected_revision: int | None) -> None:
        if expected_revision is None:
            return
        if workspace_visibility_revision(config) != expected_revision:
            exc = VisibilityConflictError("工作区可见范围已变更，请重新预览")
            exc.code = "stale_preview"  # type: ignore[attr-defined]
            raise exc

    def _verified_snapshot(
        ws: Any, config: Any, registry: Any, *, instance_id: str | None = None
    ) -> dict[str, Any]:
        from local_webpage_access.visibility_service import visibility_operation_lock
        from local_webpage_access.visibility_status import build_visibility_probes

        def _collect() -> dict[str, Any]:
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

        run_dir = getattr(ws, "run", None)
        if run_dir is not None and Path(run_dir).is_dir():
            try:
                with visibility_operation_lock(ws, timeout=5.0):
                    return _collect()
            except (VisibilityPolicyError, OSError):
                # 锁超时或只读/测试工作区目录降级无锁读取，避免阻断诊断快照。
                return _collect()
        return _collect()

    _read_errors = (
        LwaError,
        VisibilityPolicyError,
        ValueError,
        TypeError,
        sqlite3.InterfaceError,
        sqlite3.ProgrammingError,
        sqlite3.OperationalError,
    )

    @app.get("/api/visibility", dependencies=[api], tags=["visibility"])
    def get_visibility_snapshot(instance_id: str | None = None) -> Any:
        try:
            ws, config, registry = _state()
            return {
                "ok": True,
                **_verified_snapshot(ws, config, registry, instance_id=instance_id),
            }
        except _read_errors as exc:
            from local_webpage_access.visibility_status import transient_runtime_error

            if (visibility_error_code(exc) == "gateway_apply_error" and exc.__cause__
                    and transient_runtime_error(exc.__cause__)):
                return _direct_error_response(
                    503,
                    "gateway_read_unavailable",
                    "网关运行证据读取暂时中断",
                )
            return _error_response(exc)

    @app.get("/api/visibility/doctor", dependencies=[api], tags=["visibility"])
    def get_visibility_doctor() -> Any:
        try:
            ws, config, registry = _state()
            return {"ok": True, **visibility_doctor_checks(ws, config=config, registry=registry)}
        except _read_errors as exc:
            return _error_response(exc)

    @app.get("/api/visibility/port-migration", dependencies=[api], tags=["visibility"])
    @app.get("/api/port-migration/preview", dependencies=[api], tags=["visibility"])
    def get_visibility_port_migration() -> Any:
        """P07.03：只读端口容量/迁移预览（不写配置、账本或监听）。"""
        try:
            ws, config, _registry = _state()
            from local_webpage_access.port_migration import preview_port_migration

            result = preview_port_migration(ws, config)
            return {"ok": not bool(result.get("blockers")), **result}
        except _read_errors as exc:
            return _error_response(exc)

    @app.get("/api/visibility/outlet", dependencies=[api], tags=["visibility"])
    def get_visibility_outlet() -> Any:
        try:
            ws, config, registry = _state()
            snapshot = _verified_snapshot(ws, config, registry)
            outlet = snapshot.get("outlet")
            if not isinstance(outlet, dict):
                # 旧工作区未启用新模型：只读接口保持 200 的安全空出口描述，
                # 不因旧模型而返回 409；所有写/预览端点仍统一返回 old_workspace。
                outlet = {
                    "enabled": False,
                    "dependencies": [],
                    "empty": True,
                    "capability": None,
                    "publicListening": False,
                    "publicListeningStatus": "not_enabled",
                }
            return {
                "ok": True,
                "model": snapshot.get("model"),
                "legacy": snapshot.get("model") == "legacy",
                **outlet,
                "listeners": snapshot.get("listeners"),
                "gateway": snapshot.get("gateway"),
            }
        except _read_errors as exc:
            return _error_response(exc)

    @app.get("/api/visibility/instances/{instance_id}", dependencies=[api], tags=["visibility"])
    def get_instance_visibility(instance_id: str) -> Any:
        try:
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
                "model": snapshot.get("model"),
                **entry,
                "recentOperations": snapshot.get("recentOperations"),
                "recentOperationsStatus": snapshot.get("recentOperationsStatus"),
            }
        except _read_errors as exc:
            return _error_response(exc)

    @app.post(
        "/api/visibility/instances/{instance_id}/preview",
        dependencies=[api],
        tags=["visibility"],
    )
    async def preview_visibility_instance(instance_id: str, request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state(strict=True)
            target, binding, explicit_public, preserved_binding = _parse_instance_payload(
                body, registry, instance_id
            )
            expected_revision = _optional_revision(body)
            alias = _optional_alias(body)
            _require_new_workspace(config)
            if explicit_public and target.public is not None:
                assert binding is not None
                mode, host, port, family = binding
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
                    http_share_scopes=list(target.httpShareScopes),
                    config=config,
                    gateway=_api_gateway(ws, config),
                    alias=alias,
                    expected_revision=expected_revision,
                )
            else:
                preview = await run_in_threadpool(
                    preview_instance_policy,
                    registry,
                    instance_id,
                    target,
                    config=config,
                    public_binding=preserved_binding,
                    gateway=_api_gateway(ws, config),
                    alias=alias,
                    expected_revision=expected_revision,
                )
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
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
            ws, config, registry = _state(strict=True)
            digest = _digest_from_body(body)
            target, binding, explicit_public, preserved_binding = _parse_instance_payload(
                body, registry, instance_id
            )
            expected_revision = _optional_revision(body)
            operation_id = _optional_operation_id(body)
            alias = _optional_alias(body)
            _require_new_workspace(config)
            gateway = _api_gateway(ws, config)
            if explicit_public and target.public is not None:
                assert binding is not None
                mode, host, port, family = binding
                result = await run_in_threadpool(
                    _commit_instance, ws, config,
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
                    http_share_scopes=list(target.httpShareScopes),
                    preview_digest=digest,
                    confirmed=body.get("confirmed") is True,
                    gateway=gateway,
                    config=config,
                    expected_revision=expected_revision,
                    operation_id=operation_id,
                    alias=alias,
                )
            else:
                result = await run_in_threadpool(
                    _commit_instance, ws, config,
                    apply_policy_change,
                    registry,
                    instance_id,
                    target,
                    gateway=gateway,
                    preview_digest=digest,
                    expected_revision=expected_revision,
                    confirmed=body.get("confirmed") is True,
                    public_binding=preserved_binding,
                    operation_id=operation_id,
                    config=config,
                    alias=alias,
                )
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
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
            sqlite3.OperationalError,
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
            unknown = sorted(set(body) - _REVOKE_ALLOWED_FIELDS)
            if unknown:
                raise ValueError("未知撤回字段：" + ", ".join(unknown))
            ws, config, registry = _state(strict=True)
            expected_revision = _optional_revision(body)
            operation_id = _optional_operation_id(body)
            digest = _digest_from_body(body)
            alias = _optional_alias(body)
            _require_new_workspace(config)
            gateway = _api_gateway(ws, config)
            if body.get("preview") or body.get("previewOnly") or body.get("preview_only"):
                preview = await run_in_threadpool(
                    preview_revoke_public,
                    registry,
                    instance_id,
                    config=config,
                    gateway=gateway,
                    expected_revision=expected_revision,
                    alias=alias,
                )
                return {"ok": True, "preview": preview}
            result = await run_in_threadpool(
                _commit_instance, ws, config,
                revoke_public_instance,
                registry,
                instance_id,
                preview_digest=digest,
                confirmed=body.get("confirmed") is True,
                gateway=gateway,
                config=config,
                expected_revision=expected_revision,
                operation_id=operation_id,
                alias=alias,
            )
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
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
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post(
        "/api/visibility/instances/{instance_id}/complete-review",
        dependencies=[api],
        tags=["visibility"],
    )
    async def complete_visibility_instance_review(instance_id: str, request: Request) -> Any:
        try:
            from local_webpage_access.visibility_service import complete_instance_review

            body = await _body(request)
            unknown = sorted(set(body) - _COMPLETE_REVIEW_ALLOWED_FIELDS)
            if unknown:
                raise ValueError("未知复核字段：" + ", ".join(unknown))
            ws, config, registry = _state(strict=True)
            _require_new_workspace(config)
            reviewed_by = _alias_value(body, "reviewedBy", "reviewed_by", default=None)
            if not isinstance(reviewed_by, str) or not reviewed_by.strip():
                raise ValueError("complete-review 必须提供 reviewedBy（复核人）")
            note = body.get("note", "")
            if note is None:
                note = ""
            if not isinstance(note, str):
                raise ValueError("note 必须是字符串")
            source_identity = _alias_value(
                body, "sourceIdentity", "source_identity", default=None
            )
            if source_identity is not None and not isinstance(source_identity, str):
                raise ValueError("sourceIdentity 必须是字符串")
            result = await run_in_threadpool(
                complete_instance_review,
                registry,
                instance_id,
                reviewed_by=reviewed_by.strip(),
                note=note,
                source_identity=source_identity.strip() if isinstance(source_identity, str) and source_identity.strip() else None,
            )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/outlet/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_outlet(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state(strict=True)
            enabled = _parse_outlet_body(body)
            _optional_operation_id(body)
            _digest_from_body(body)
            expected_revision = _optional_revision(body)
            _require_new_workspace(config)
            _require_workspace_revision(config, expected_revision)
            preview = await run_in_threadpool(
                preview_outlet_change,
                ws,
                registry,
                enabled,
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
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/outlet/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_outlet(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state(strict=True)
            enabled = _parse_outlet_body(body)
            operation_id = _optional_operation_id(body)
            digest = _digest_from_body(body)
            expected_revision = _optional_revision(body)
            _require_new_workspace(config)
            result = await run_in_threadpool(
                apply_outlet_change,
                ws,
                registry,
                enabled,
                preview_digest=digest,
                confirmed=body.get("confirmed") is True,
                config=config,
                gateway=_api_gateway(ws, config),
                operation_id=operation_id,
                expected_revision=expected_revision,
            )
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
            except Exception:  # noqa: BLE001
                pass
            failed = result.get("failed") if isinstance(result, dict) else None
            if failed or (isinstance(result, dict) and result.get("possiblyPublic")):
                message = "停用公网出口未能完全清理部分入口；相关授权保持待处理状态，请重试或人工核实"
                return _direct_error_response(
                    status.HTTP_409_CONFLICT,
                    "outlet_partial_failure",
                    message,
                    extra=dict(result) if isinstance(result, dict) else None,
                )
            return {"ok": True, **result}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/defaults/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_defaults(request: Request) -> Any:
        from local_webpage_access.visibility_manager import preview_application_default_change

        try:
            body = await _body(request)
            ws, config, _ = _state(strict=True)
            private = _parse_defaults_body(body)
            if body.get("private") is None:
                private = list(config.visibility.applicationDefault.private)
            _optional_operation_id(body)
            _digest_from_body(body)
            expected_revision = _optional_revision(body)
            _require_new_workspace(config)
            _require_workspace_revision(config, expected_revision)
            preview = await run_in_threadpool(
                preview_application_default_change, ws, private, config=config
            )
            return {"ok": True, "preview": preview}
        except _PublicForbidden as exc:
            return _forbidden_public_response(str(exc))
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/defaults/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_defaults(request: Request) -> Any:
        from local_webpage_access.visibility_manager import apply_application_default_change

        try:
            body = await _body(request)
            ws, config, registry = _state(strict=True)
            private = _parse_defaults_body(body)
            if body.get("private") is None:
                private = list(config.visibility.applicationDefault.private)
            operation_id = _optional_operation_id(body)
            digest = _digest_from_body(body)
            expected_revision = _optional_revision(body)
            _require_new_workspace(config)
            result = await run_in_threadpool(
                apply_application_default_change,
                ws,
                private,
                preview_digest=digest or "",
                config=config,
                operation_id=operation_id,
                registry=registry,
                expected_revision=expected_revision,
                confirmed=body.get("confirmed") is True,
            )
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
            except Exception:  # noqa: BLE001
                pass
            return {"ok": True, **result}
        except _PublicForbidden as exc:
            return _forbidden_public_response(str(exc))
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/management/preview", dependencies=[api], tags=["visibility"])
    async def preview_visibility_management(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, _ = _state(strict=True)
            _optional_operation_id(body)
            _digest_from_body(body)
            expected_revision = _optional_revision(body)
            session_source, session_kind = request_session(request)
            _require_new_workspace(config)
            target_raw = _parse_management_body(body)
            _require_workspace_revision(config, expected_revision)
            recovery_url = f"http://127.0.0.1:{config.managerPort}/"
            preview = await run_in_threadpool(
                preview_management_change,
                config.visibility.management,
                target_raw,
                session_source=session_source,
                session_kind=session_kind,
                entry_host=request_entry_host(request),
                local_recovery_url=recovery_url,
                local_recovery_available=bool(getattr(config, "managerEnabled", True)),
                workspace=ws,
            )
            # 用目标管理范围计算传输要求，不能用当前 local 的就绪状态确认远程入口。
            target = parse_management_policy(preview["target"])
            policy = config.visibility.model_copy(update={"management": target})
            requirements = await run_in_threadpool(
                management_tls_requirements, ws, config.model_copy(update={"visibility": policy})
            )
            requirements.pop("rootCertPath", None)
            preview["managementTransport"] = requirements
            preview["blocked"] = not requirements["ready"]
            preview["blockedReasons"] = requirements["reasons"]
            return {"ok": True, "preview": preview}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/management/apply", dependencies=[api], tags=["visibility"])
    async def apply_visibility_management(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, registry = _state(strict=True)
            operation_id = _optional_operation_id(body)
            digest = _digest_from_body(body)
            expected_revision = _optional_revision(body)
            session_source, session_kind = request_session(request)
            target_raw = _parse_management_body(body)
            _require_new_workspace(config)
            # 探测会经新入口回到当前服务，不能占住处理健康请求的事件循环。
            result = await run_in_threadpool(
                apply_management_change,
                ws,
                target_raw,
                preview_digest=digest or "",
                confirmed=body.get("confirmed") is True,
                session_source=session_source,
                session_kind=session_kind,
                entry_host=request_entry_host(request),
                gateway=_api_gateway(ws, config),
                operation_id=operation_id,
                registry=registry,
                expected_revision=expected_revision,
            )
            # 让当前长驻管理进程立即使用新策略（同步 visibility 与 gateway_tls）。
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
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
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/preflight", dependencies=[api], tags=["visibility"])
    async def visibility_preflight(request: Request) -> Any:
        from local_webpage_access.visibility_publish import preflight_public_checks

        try:
            body = await _body(request)
            allowed = {"instanceId", "instance_id", "protocol", "mode", "observations"}
            unknown = sorted(set(body) - allowed)
            if unknown:
                raise ValueError("未知公开前检查字段：" + ", ".join(unknown))
            ws, config, _ = _state(strict=True)
            instance_id = str(body.get("instanceId") or body.get("instance_id") or "")
            if not instance_id:
                raise ValueError("缺少 instanceId")
            _require_new_workspace(config)
            protocol = body.get("protocol") or "http"
            mode = body.get("mode") or "direct"
            if not isinstance(protocol, str) or not isinstance(mode, str):
                raise ValueError("protocol / mode 必须是字符串")
            observations = body.get("observations")
            if observations is not None and not isinstance(observations, dict):
                raise ValueError("observations 必须是对象")
            checks = await run_in_threadpool(
                preflight_public_checks,
                ws,
                instance_id,
                protocol=protocol,
                mode=mode,
                observations=observations,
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
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)


    @app.post("/api/visibility/reservations/release", dependencies=[api], tags=["visibility"])
    async def release_visibility_reservation(request: Request) -> Any:
        try:
            from local_webpage_access.visibility_store import release_reservation

            body = await _body(request)
            allowed = {
                "port",
                "addressFamily",
                "address_family",
                "listenHost",
                "listen_host",
                "alias",
                "confirmed",
                "confirmedBy",
                "confirmed_by",
                "reason",
                "releaseReason",
                "release_reason",
                "activeConnections",
                "active_connections",
                "backendClear",
                "backend_clear",
                "externalMapping",
                "external_mapping",
                "evidence",
            }
            unknown = sorted(set(body) - allowed)
            if unknown:
                raise ValueError("未知释放参数：" + ", ".join(unknown))
            ws, config, registry = _state(strict=True)
            _require_new_workspace(config)
            port_raw = body.get("port", 0)
            port_value = 0 if port_raw is None else _strict_int(port_raw, "port")
            if port_value != 0 and not 1 <= port_value <= 65535:
                raise ValueError("port 必须在 1–65535 之间（或 0 表示别名保留）")
            address_family = _alias_value(
                body, "addressFamily", "address_family", default="ipv4"
            )
            if not isinstance(address_family, str):
                raise ValueError("addressFamily 必须是 ipv4 / ipv6")
            listen_host = _alias_value(body, "listenHost", "listen_host", default="")
            if not isinstance(listen_host, str):
                raise ValueError("listenHost 必须是字符串")
            alias = _optional_alias(body)
            confirmed_by = _alias_value(body, "confirmedBy", "confirmed_by", default=None)
            if confirmed_by is not None and not isinstance(confirmed_by, str):
                raise ValueError("confirmedBy 必须是字符串")
            reason = _alias_value(body, "reason", "release_reason", default="")
            if "releaseReason" in body and body.get("releaseReason") is not None:
                if reason not in ("", None) and reason != body.get("releaseReason"):
                    raise ValueError("reason/releaseReason 字段存在冲突")
                reason = body.get("releaseReason")
            if reason is None:
                reason = ""
            if not isinstance(reason, str):
                raise ValueError("reason 必须是字符串")
            evidence_raw = body.get("evidence")
            if evidence_raw is not None and not isinstance(evidence_raw, dict):
                raise ValueError("evidence 必须是对象")
            evidence_body = evidence_raw if isinstance(evidence_raw, dict) else {}
            active_connections = evidence_body.get(
                "activeConnections",
                evidence_body.get("active_connections", body.get("activeConnections")),
            )
            if "active_connections" in body and active_connections is None:
                active_connections = body.get("active_connections")
            if active_connections is not None:
                active_connections = _strict_int(active_connections, "activeConnections")
            backend_clear = evidence_body.get(
                "backendClear",
                evidence_body.get(
                    "backend_clear",
                    body.get("backendClear", body.get("backend_clear")),
                ),
            )
            if backend_clear is not None and not isinstance(backend_clear, bool):
                raise ValueError("backendClear 必须是布尔值")
            external_mapping = evidence_body.get(
                "externalMapping",
                evidence_body.get(
                    "external_mapping",
                    body.get("externalMapping", body.get("external_mapping")),
                ),
            )
            if external_mapping is not None and not isinstance(external_mapping, (str, bool)):
                raise ValueError("externalMapping 必须是字符串或布尔值")
            evidence = {
                "active_connections": active_connections,
                "backend_clear": backend_clear is True,
                "external_mapping": external_mapping,
            }
            reservation = await run_in_threadpool(
                release_reservation,
                registry,
                port=port_value,
                address_family=address_family,
                listen_host=listen_host,
                alias=alias,
                verified_clear=body.get("confirmed") is True,
                confirmed_by=confirmed_by,
                release_reason=reason,
                release_evidence=evidence,
                workspace=ws,
                config=config,
                gateway=_api_gateway(ws, config),
            )
            return {"ok": True, "reservation": reservation}
        except (
            LwaError,
            VisibilityPolicyError,
            ValueError,
            TypeError,
            sqlite3.InterfaceError,
            sqlite3.ProgrammingError,
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)

    @app.post("/api/visibility/recover", dependencies=[api], tags=["visibility"])
    @app.post("/api/visibility/recover-blocked", dependencies=[api], tags=["visibility"])
    async def recover_visibility_blocked_gateway(request: Request) -> Any:
        try:
            body = await _body(request)
            ws, config, _ = _state(strict=True)
            _require_new_workspace(config)
            allowed_recover = {"confirmed", "confirmedBy", "confirmed_by", "reason"}
            unknown_recover = sorted(set(body) - allowed_recover)
            if unknown_recover:
                raise ValueError("未知恢复参数：" + ", ".join(unknown_recover))
            if "reason" in body and body.get("reason") is not None and not isinstance(body.get("reason"), str):
                raise ValueError("reason 必须是字符串")
            granted_by = body.get("confirmedBy", body.get("confirmed_by"))
            if granted_by is not None and not isinstance(granted_by, str):
                raise ValueError("confirmedBy 必须是字符串")
            gateway = _api_gateway(ws, config)
            if body.get("confirmed") is not True:
                raise LwaError(
                    "受保护恢复必须在请求中显式确认 confirmed=true",
                    code="missing_confirmation",
                )
            result = await run_in_threadpool(
                gateway.recover_blocked_routes,
                confirmed_by=str(granted_by or ""),
                reason=str(body.get("reason") or ""),
            )
            try:
                from local_webpage_access.manager_api import refresh_visibility_runtime_state

                refresh_visibility_runtime_state(app, ws)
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
            sqlite3.OperationalError,
        ) as exc:
            return _error_response(exc)


__all__ = [
    "register_visibility_routes",
    "request_session",
    "visibility_error_code",
    "visibility_error_status",
]
