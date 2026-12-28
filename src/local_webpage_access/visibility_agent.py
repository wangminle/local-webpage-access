"""W10.04：本机 Agent / MCP 可见范围只读与受信确认约束。

远程 Agent 不新增权限；本轮不改变冻结 Agent 工具契约，提供可被本机接口/工具层
复用的脱敏快照、只读预览与严格受信确认闸门。若没有任何可信本机确认通道，
只允许预览并把变更转交维护者，绝不退化为自动确认。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

from local_webpage_access.visibility_policy import VisibilityPolicyError

@dataclass(frozen=True)
class ConfirmationContext:
    """调用方声明的确认通道；所有字段缺一不可，未知来源一律拒绝。"""

    channel: str = "none"  # local_trusted / remote_agent / import_metadata / legacy_client / automation / none
    trusted_local: bool = False
    operator_kind: str = "unknown"  # maintainer / agent / automation / catalog / unknown
    token_valid: bool = False
    request_source: str = ""
    loopback: bool = False


#: Agent 预览确认摘要一次性登记（TTL + 成功应用后消费），防止相同摘要无限重放。
_PREVIEW_TTL_SECONDS = 600
_PREVIEW_LOCK = threading.Lock()
_PREVIEW_GRANTS: dict[str, tuple[float, str]] = {}
_CONSUMED_PREVIEWS: set[str] = set()


def _preview_scope(workspace: Any, workspace_root: str | None = None) -> str:
    if workspace_root:
        return str(workspace_root)
    return str(getattr(workspace, "root", "") or "")


def _register_preview_grant(scope: str, digest: str | None) -> float | None:
    if not digest:
        return None
    expires = time.time() + _PREVIEW_TTL_SECONDS
    with _PREVIEW_LOCK:
        _CONSUMED_PREVIEWS.discard(digest)
        _PREVIEW_GRANTS[digest] = (expires, scope)
        if len(_PREVIEW_GRANTS) > 2048:
            now = time.time()
            for key, (exp, _scope) in list(_PREVIEW_GRANTS.items()):
                if exp <= now:
                    _PREVIEW_GRANTS.pop(key, None)
    return expires


def _assert_preview_grant(scope: str, digest: str | None) -> None:
    if not digest:
        raise AgentVisibilityConfirmationError(
            "缺少预览确认摘要（preview_digest）；请先调用可见范围预览",
            code="missing_confirmation",
        )
    now = time.time()
    with _PREVIEW_LOCK:
        grant = _PREVIEW_GRANTS.get(digest)
        consumed = digest in _CONSUMED_PREVIEWS
    if consumed:
        raise AgentVisibilityConfirmationError(
            "该预览确认摘要已使用，不能重放；请重新预览后再确认",
            code="stale_preview",
        )
    if grant is None or grant[1] != scope:
        raise AgentVisibilityConfirmationError(
            "预览确认摘要不是由本工作区 Agent 预览签发，或已失效；请先调用预览",
            code="stale_preview",
        )
    if grant[0] <= now:
        raise AgentVisibilityConfirmationError(
            "预览确认摘要已过期；请重新预览后再确认",
            code="stale_preview",
        )


def _consume_preview_grant(digest: str) -> None:
    if not digest:
        return
    with _PREVIEW_LOCK:
        _PREVIEW_GRANTS.pop(digest, None)
        _CONSUMED_PREVIEWS.add(digest)
        if len(_CONSUMED_PREVIEWS) > 4096:
            _CONSUMED_PREVIEWS.clear()


class AgentVisibilityConfirmationError(VisibilityPolicyError):
    """缺少可信本机维护者确认通道；写入被拒绝，只可转交预览。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code
        self.handoff_to_maintainer = True


def agent_visibility_capabilities() -> dict[str, Any]:
    """面向 Agent/MCP 的可见范围能力描述（脱敏、只读与确认约束）。"""
    return {
        "model": "visibility-v1",
        "readSnapshot": True,
        "preview": True,
        "write": "requires_trusted_local_maintainer_confirmation",
        "remoteAgentWrite": False,
        "previewOnlyWithoutTrustedConfirmation": True,
        "previewTtlSeconds": _PREVIEW_TTL_SECONDS,
        "previewSingleUse": True,
        "handoffToMaintainerWhenNoTrustedChannel": True,
        "managementPublicOption": False,
        "applicationDefaultPublicOption": False,
        "importPublicRejected": True,
        "confirmationChannelsAccepted": ["local_trusted"],
        "confirmationChannelsRejected": [
            "remote_agent",
            "import_metadata",
            "legacy_client",
            "automation",
            "none",
        ],
        "snapshotEndpoint": "/api/agent/v1/visibility",
        "previewEndpoint": "/api/agent/v1/visibility/preview",
        "description": (
            "可见范围默认仅本机。管理面与应用默认只允许私有范围；公网发布必须显式选择 "
            "direct/loopback 并先预览再确认。无本机可信确认通道时 Agent 只能预览并转交维护者；"
            "导入元数据、旧客户端或自动任务不能替代确认。"
        ),
    }


def validate_agent_confirmation(ctx: ConfirmationContext | dict[str, Any] | None) -> dict[str, Any]:
    """校验确认通道；返回决策字典，不抛异常（供只读能力/审计使用）。"""
    if isinstance(ctx, dict):
        return _deny(
            "invalid_confirmation_context",
            "不接受调用方自报的确认字典；确认上下文必须由本机受信会话在服务端构造",
        )
    if ctx is None:
        return _deny("no_confirmation_context", "缺少确认上下文")
    if not isinstance(ctx, ConfirmationContext):
        return _deny("invalid_confirmation_context", "确认上下文类型无效")
    if ctx.channel in {"remote_agent", "import_metadata", "legacy_client", "automation"}:
        return _deny(
            "confirmation_channel_untrusted",
            f"确认通道 {ctx.channel} 不能替代本机维护者确认",
        )
    if ctx.channel != "local_trusted":
        return _deny("confirmation_channel_unavailable", "没有可信本机确认通道，只能预览并转交维护者")
    if type(ctx.trusted_local) is not bool or type(ctx.loopback) is not bool or type(ctx.token_valid) is not bool:
        return _deny("invalid_confirmation_context", "确认字段必须是严格布尔值")
    if not ctx.trusted_local or not ctx.loopback:
        return _deny("confirmation_channel_untrusted", "确认必须来自本机回环受信会话")
    if ctx.operator_kind != "maintainer":
        return _deny("operator_not_maintainer", "只有维护者可以确认可见范围变更")
    if ctx.token_valid is not True:
        return _deny("unauthorized", "本机确认需要有效管理令牌/会话")
    if not isinstance(ctx.request_source, str) or not ctx.request_source.strip():
        return _deny("missing_request_source", "确认上下文必须提供有效的本机回环来源 IP")
    if not _is_loopback_source(ctx.request_source):
        return _deny("confirmation_channel_untrusted", "确认来源必须是有效本机回环 IP")
    return {
        "allowed": True,
        "reason": "ok",
        "code": "ok",
        "handoffToMaintainer": False,
        "writeAllowed": True,
    }


def _deny(code: str, message: str) -> dict[str, Any]:
    return {
        "allowed": False,
        "reason": message,
        "code": code,
        "handoffToMaintainer": True,
        "writeAllowed": False,
    }


def _is_loopback_source(source: str) -> bool:
    """仅接受合法 IP 字面量且为回环地址；拒绝主机名、前缀伪造或缺失来源。"""
    import ipaddress

    raw = str(source or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]") and ":" in raw:
        raw = raw[1:-1]
    if "%" in raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def redact_visibility_payload(payload: Any, *, workspace_root: str | None = None) -> Any:
    """递归清理密钥/第三方令牌字段并隐去工作区绝对路径（共用完整脱敏器）。"""
    from local_webpage_access.visibility_status import _redact_payload

    return _redact_payload(payload, workspace_root=workspace_root)


def redacted_visibility_snapshot(
    workspace: Any,
    config: Any,
    registry: Any,
) -> dict[str, Any]:
    """Agent/MCP 只读脱敏状态：不读取密钥，不泄露工作区绝对路径。"""
    from local_webpage_access.visibility_status import (
        build_visibility_probes,
        collect_visibility_snapshot,
    )

    probes = build_visibility_probes(workspace, config, registry, include_platform=True)
    snapshot = collect_visibility_snapshot(
        workspace,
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
    )
    root = str(getattr(workspace, "root", "") or "")
    redacted = redact_visibility_payload(snapshot, workspace_root=root or None)
    redacted["ok"] = True
    redacted["capabilities"] = agent_visibility_capabilities()
    redacted["redaction"] = {"applied": True, "secretsIncluded": False}
    return redacted


def _gateway_for(workspace: Any, config: Any, gateway: Any) -> Any:
    if gateway is not None:
        return gateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    return StaticVisibilityGateway(workspace, config)


def _workspace_root(workspace: Any, workspace_root: str | None) -> str | None:
    if workspace_root:
        return str(workspace_root)
    root = str(getattr(workspace, "root", "") or "")
    return root or None


def _instance_target_policy(
    registry: Any,
    instance_id: str,
    *,
    private: list[str] | None,
    lan_networks: list[str] | None,
    preserve_public: bool,
    http_share_scopes: list[str] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """构造 set-private 目标策略：保留未提供的字段与既有公网绑定。"""
    from local_webpage_access.visibility_policy import (
        InstanceVisibilityPolicy,
        PublicGrant,
        resolve_http_share_scopes,
    )
    from local_webpage_access.visibility_store import get_instance_state, list_grants

    state = get_instance_state(registry, instance_id) or {}
    target_private = (
        list(private) if private is not None else list(state.get("private_scope") or [])
    )
    target_http_share = resolve_http_share_scopes(
        target_private,
        current=list(state.get("http_share_scopes") or []),
        requested=http_share_scopes,
        requested_provided=http_share_scopes is not None,
    )
    data: dict[str, Any] = {
        "private": target_private,
        "httpShareScopes": target_http_share,
        "public": None,
    }
    if lan_networks is not None:
        data["lanNetworks"] = list(lan_networks)
    elif state.get("lan_networks") is not None:
        data["lanNetworks"] = list(state.get("lan_networks") or [])
    public_binding: dict[str, Any] | None = None
    if preserve_public and state.get("public_mode"):
        grants = [
            grant
            for grant in list_grants(registry, instance_id=instance_id)
            if grant.get("scope") == "public"
            and grant.get("status") in ("pending", "active")
            and grant.get("instance_identity") == state.get("identity")
        ]
        if grants:
            grants.sort(
                key=lambda g: (0 if g.get("status") == "active" else 1, str(g.get("grant_id") or ""))
            )
            grant = grants[0]
            host = grant.get("listen_host")
            port = grant.get("listen_port")
            mode = grant.get("public_mode")
            family = grant.get("address_family")
            if mode and host and port:
                data["public"] = PublicGrant(
                    mode=mode,
                    protocol=grant.get("protocol") or "http",
                    addressFamily=family,
                    listenHost=host,
                    listenPort=int(port),
                )
                public_binding = {
                    "mode": mode,
                    "protocol": grant.get("protocol") or "http",
                    "address_family": family,
                    "listen_host": host,
                    "listen_port": int(port),
                }
    return InstanceVisibilityPolicy.model_validate(data), public_binding


def agent_visibility_preview(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    action: str,
    instance_id: str | None = None,
    private: list[str] | None = None,
    mode: str | None = None,
    listen_host: str | None = None,
    listen_port: int | None = None,
    address_family: str | None = None,
    enabled: bool | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    alias: str | None = None,
    expected_revision: int | None = None,
    session_source: str | None = None,
    session_kind: str | None = None,
    entry_host: str | None = None,
    gateway: Any = None,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """只读预览：与 CLI/API 共用服务层规则，不写入配置、授权或路由。"""
    from local_webpage_access.visibility_manager import (
        preview_application_default_change,
        preview_management_change,
    )
    from local_webpage_access.visibility_publish import (
        preview_outlet_change,
        preview_publish,
        preview_revoke_public,
    )
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import preview_instance_policy

    ws_root = _workspace_root(workspace, workspace_root)
    selected_instance: str | None = instance_id
    if action == "outlet":
        if not isinstance(enabled, bool):
            raise ValueError("outlet 预览需要 enabled 布尔值")
        preview = preview_outlet_change(
            workspace, registry, enabled, config=config, gateway=_gateway_for(workspace, config, gateway)
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        target, binding = _instance_target_policy(
            registry,
            instance_id,
            private=private,
            lan_networks=lan_networks,
            preserve_public=True,
            http_share_scopes=http_share_scopes,
        )
        if target.public is not None:
            grant = target.public
            preview = preview_publish(
                workspace,
                registry,
                instance_id,
                mode=grant.mode,
                listen_host=grant.listenHost or "",
                listen_port=int(grant.listenPort or 0),
                address_family=grant.addressFamily,
                private=list(target.private),
                lan_networks=target.lanNetworks,
                http_share_scopes=list(target.httpShareScopes),
                config=config,
                gateway=_gateway_for(workspace, config, gateway),
                alias=alias,
                expected_revision=expected_revision,
            )
        else:
            preview = preview_instance_policy(
                registry,
                instance_id,
                target,
                config=config,
                gateway=_gateway_for(workspace, config, gateway),
                alias=alias,
                expected_revision=expected_revision,
            )
    elif action in {"publish", "switch"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        if not mode or not listen_host or listen_port is None:
            raise ValueError("公网发布必须显式选择 mode（direct/loopback）与监听地址/端口")
        preview = preview_publish(
            workspace,
            registry,
            instance_id,
            mode=mode,
            listen_host=listen_host,
            listen_port=listen_port,
            address_family=address_family,
            private=private,
            lan_networks=lan_networks,
            http_share_scopes=http_share_scopes,
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
            alias=alias,
            expected_revision=expected_revision,
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        preview = preview_revoke_public(
            registry,
            instance_id,
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
            expected_revision=expected_revision,
            alias=alias,
        )
    elif action == "defaults":
        if private is None:
            raise ValueError("defaults 预览必须显式提供 private（可为空列表）")
        preview = preview_application_default_change(
            workspace, list(private), config=config
        )
    elif action == "management":
        visibility = getattr(config, "visibility", None)
        if visibility is None:
            raise VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换"
            )
        target = {"scope": (mode or "local"), "networks": list(private or [])}
        preview = preview_management_change(
            visibility.management,
            target,
            session_source=session_source or "127.0.0.1",
            session_kind=session_kind or "local",
            entry_host=entry_host,
            local_recovery_url=f"http://127.0.0.1:{getattr(config, 'managerPort', 17800)}/",
            local_recovery_available=bool(getattr(config, "managerEnabled", True)),
            workspace=workspace,
            config=config,
        )
    else:
        raise ValueError(f"未知可见范围预览动作：{action}")
    digest = preview.get("confirmation_digest") or preview.get("confirmationDigest")
    expires = _register_preview_grant(_preview_scope(workspace, ws_root), digest)
    return {
        "ok": True,
        "action": action,
        "mode": "preview",
        "instanceId": selected_instance,
        "writesPerformed": False,
        "readOnly": True,
        "preview": redact_visibility_payload(preview, workspace_root=ws_root),
        "confirmationExpiresAt": expires,
        "capabilities": agent_visibility_capabilities(),
    }


def agent_visibility_apply(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    action: str,
    confirmation: ConfirmationContext | dict[str, Any] | None,
    instance_id: str | None = None,
    private: list[str] | None = None,
    mode: str | None = None,
    listen_host: str | None = None,
    listen_port: int | None = None,
    address_family: str | None = None,
    enabled: bool | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    alias: str | None = None,
    expected_revision: int | None = None,
    session_source: str | None = None,
    session_kind: str | None = None,
    entry_host: str | None = None,
    preview_digest: str | None = None,
    confirmed: bool = False,
    operation_id: str | None = None,
    gateway: Any = None,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """受信写入：必须提供本机可信维护者确认与未过期未消费的预览摘要。"""
    decision = validate_agent_confirmation(confirmation)
    if not decision["allowed"]:
        raise AgentVisibilityConfirmationError(decision["reason"], code=decision["code"])
    if confirmed is not True:
        raise AgentVisibilityConfirmationError(
            "写入可见范围变更必须显式 confirmed=true", code="missing_confirmation"
        )
    ws_root = _workspace_root(workspace, workspace_root)
    scope = _preview_scope(workspace, ws_root)
    _assert_preview_grant(scope, preview_digest)
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        apply_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        apply_publish,
        revoke_public_instance,
    )
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import apply_policy_change

    gateway_obj = _gateway_for(workspace, config, gateway)
    if action == "outlet":
        if not isinstance(enabled, bool):
            raise ValueError("outlet 写入需要 enabled 布尔值")
        result = apply_outlet_change(
            workspace,
            registry,
            enabled,
            preview_digest=preview_digest,
            confirmed=True,
            config=config,
            gateway=gateway_obj,
            operation_id=operation_id,
            expected_revision=expected_revision,
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        target, binding = _instance_target_policy(
            registry,
            instance_id,
            private=private,
            lan_networks=lan_networks,
            preserve_public=True,
            http_share_scopes=http_share_scopes,
        )
        if target.public is not None:
            grant = target.public
            result = apply_publish(
                workspace,
                registry,
                instance_id,
                mode=grant.mode,
                listen_host=grant.listenHost or "",
                listen_port=int(grant.listenPort or 0),
                address_family=grant.addressFamily,
                private=list(target.private),
                lan_networks=target.lanNetworks,
                http_share_scopes=list(target.httpShareScopes),
                preview_digest=preview_digest,
                confirmed=True,
                gateway=gateway_obj,
                config=config,
                expected_revision=expected_revision,
                operation_id=operation_id,
                alias=alias,
            )
        else:
            result = apply_policy_change(
                registry,
                instance_id,
                target,
                gateway=gateway_obj,
                preview_digest=preview_digest,
                confirmed=True,
                operation_id=operation_id,
                config=config,
                expected_revision=expected_revision,
                alias=alias,
            )
    elif action in {"publish", "switch"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        if not mode or not listen_host or listen_port is None:
            raise ValueError("公网发布必须显式选择 mode（direct/loopback）与监听地址/端口")
        result = apply_publish(
            workspace,
            registry,
            instance_id,
            mode=mode,
            listen_host=listen_host,
            listen_port=listen_port,
            address_family=address_family,
            private=private,
            lan_networks=lan_networks,
            http_share_scopes=http_share_scopes,
            preview_digest=preview_digest,
            confirmed=True,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
            alias=alias,
            expected_revision=expected_revision,
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        result = revoke_public_instance(
            registry,
            instance_id,
            preview_digest=preview_digest,
            confirmed=True,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
            expected_revision=expected_revision,
            alias=alias,
        )
    elif action == "defaults":
        if private is None:
            raise ValueError("defaults 写入必须显式提供 private（可为空列表）")
        result = apply_application_default_change(
            workspace,
            list(private),
            preview_digest=preview_digest or "",
            config=config,
            operation_id=operation_id,
            registry=registry,
            expected_revision=expected_revision,
        )
    elif action == "management":
        if getattr(config, "visibility", None) is None:
            raise VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换"
            )
        result = apply_management_change(
            workspace,
            {"scope": (mode or "local"), "networks": list(private or [])},
            preview_digest=preview_digest or "",
            confirmed=True,
            session_source=session_source or "127.0.0.1",
            session_kind=session_kind or "local",
            entry_host=entry_host,
            gateway=gateway_obj,
            operation_id=operation_id,
            registry=registry,
            expected_revision=expected_revision,
        )
    else:
        raise ValueError(f"未知可见范围写入动作：{action}")
    _consume_preview_grant(str(preview_digest))
    return redact_visibility_payload(result, workspace_root=ws_root)


__all__ = [
    "AgentVisibilityConfirmationError",
    "ConfirmationContext",
    "agent_visibility_apply",
    "agent_visibility_capabilities",
    "agent_visibility_preview",
    "redact_visibility_payload",
    "redacted_visibility_snapshot",
    "validate_agent_confirmation",
]
