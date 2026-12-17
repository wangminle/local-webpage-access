"""W10.04：本机 Agent / MCP 可见范围只读与受信确认约束。

远程 Agent 不新增权限；本轮不改变冻结 Agent 工具契约，提供可被本机接口/工具层
复用的脱敏快照、只读预览与严格受信确认闸门。若没有任何可信本机确认通道，
只允许预览并把变更转交维护者，绝不退化为自动确认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from local_webpage_access.visibility_policy import VisibilityPolicyError

_SENSITIVE_KEY_WORDS = ("token", "secret", "password", "credential", "authorization", "cookie")
_SENSITIVE_VALUE_RE = re.compile(
    r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}|([?&](?:token|key|secret)=)[^&\s]+"
)


@dataclass(frozen=True)
class ConfirmationContext:
    """调用方声明的确认通道；所有字段缺一不可，未知来源一律拒绝。"""

    channel: str = "none"  # local_trusted / remote_agent / import_metadata / legacy_client / automation / none
    trusted_local: bool = False
    operator_kind: str = "unknown"  # maintainer / agent / automation / catalog / unknown
    token_valid: bool = False
    request_source: str = ""
    loopback: bool = False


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
        "description": (
            "可见范围默认仅本机。管理面与应用默认只允许私有范围；公网发布必须显式选择 "
            "direct/loopback 并先预览再确认。无本机可信确认通道时 Agent 只能预览并转交维护者；"
            "导入元数据、旧客户端或自动任务不能替代确认。"
        ),
    }


def validate_agent_confirmation(ctx: ConfirmationContext | dict[str, Any] | None) -> dict[str, Any]:
    """校验确认通道；返回决策字典，不抛异常（供只读能力/审计使用）。"""
    if isinstance(ctx, dict):
        ctx = ConfirmationContext(
            channel=str(ctx.get("channel") or "none"),
            trusted_local=bool(ctx.get("trusted_local") or ctx.get("trustedLocal")),
            operator_kind=str(ctx.get("operator_kind") or ctx.get("operatorKind") or "unknown"),
            token_valid=bool(ctx.get("token_valid") or ctx.get("tokenValid")),
            request_source=str(ctx.get("request_source") or ctx.get("requestSource") or ""),
            loopback=bool(ctx.get("loopback")),
        )
    if ctx is None:
        return _deny("no_confirmation_context", "缺少确认上下文")
    if ctx.channel in {"remote_agent", "import_metadata", "legacy_client", "automation"}:
        return _deny(
            "confirmation_channel_untrusted",
            f"确认通道 {ctx.channel} 不能替代本机维护者确认",
        )
    if ctx.channel != "local_trusted":
        return _deny("confirmation_channel_unavailable", "没有可信本机确认通道，只能预览并转交维护者")
    if not ctx.trusted_local or not ctx.loopback:
        return _deny("confirmation_channel_untrusted", "确认必须来自本机回环受信会话")
    if ctx.operator_kind != "maintainer":
        return _deny("operator_not_maintainer", "只有维护者可以确认可见范围变更")
    if not ctx.token_valid:
        return _deny("unauthorized", "本机确认需要有效管理令牌/会话")
    source = ctx.request_source or "127.0.0.1"
    if not _is_loopback_source(source):
        return _deny("confirmation_channel_untrusted", "确认来源必须是本机回环地址")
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
    text = (source or "").strip().lower()
    if text in {"localhost", "::1"}:
        return True
    return text.startswith("127.") or text.startswith("::ffff:127.")


def _redact_string(value: str, workspace_root: str | None) -> str:
    out = _SENSITIVE_VALUE_RE.sub(
        lambda m: (m.group(1) + "***") if m.group(1) else (m.group(2) + "***"),
        value,
    )
    if workspace_root:
        out = out.replace(workspace_root, "<workspace>")
        out = out.replace(str(workspace_root).replace("\\", "/"), "<workspace>")
    return out


def redact_visibility_payload(payload: Any, *, workspace_root: str | None = None) -> Any:
    """递归清理密钥/第三方令牌字段并隐去工作区绝对路径。"""
    if isinstance(payload, dict):
        cleaned: dict[str, Any] = {}
        for key, value in payload.items():
            lowered = str(key).lower()
            if any(word in lowered for word in _SENSITIVE_KEY_WORDS):
                cleaned[key] = "[redacted]"
            else:
                cleaned[key] = redact_visibility_payload(value, workspace_root=workspace_root)
        return cleaned
    if isinstance(payload, list):
        return [redact_visibility_payload(item, workspace_root=workspace_root) for item in payload]
    if isinstance(payload, tuple):
        return [redact_visibility_payload(item, workspace_root=workspace_root) for item in payload]
    if isinstance(payload, str):
        return _redact_string(payload, workspace_root)
    return payload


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
    from local_webpage_access.visibility_service import preview_instance_policy

    if action == "outlet":
        if not isinstance(enabled, bool):
            raise ValueError("outlet 预览需要 enabled 布尔值")
        preview = preview_outlet_change(
            workspace, registry, enabled, config=config, gateway=_gateway_for(workspace, config, gateway)
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        preview = preview_instance_policy(
            registry,
            instance_id,
            {"private": list(private or [])},
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
        )
    elif action in {"publish", "switch"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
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
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        preview = preview_revoke_public(
            registry,
            instance_id,
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
        )
    elif action == "defaults":
        preview = preview_application_default_change(
            workspace, list(private or []), config=config
        )
    elif action == "management":
        visibility = getattr(config, "visibility", None)
        if visibility is None:
            raise VisibilityPolicyError("旧工作区尚未启用可见范围新模型")
        target = {"scope": (mode or "local"), "networks": list(private or [])}
        preview = preview_management_change(
            visibility.management,
            target,
            session_source=listen_host or "127.0.0.1",
            session_kind="local",
        )
    else:
        raise ValueError(f"未知可见范围预览动作：{action}")
    return {
        "ok": True,
        "action": action,
        "mode": "preview",
        "instanceId": instance_id,
        "writesPerformed": False,
        "readOnly": True,
        "preview": redact_visibility_payload(preview, workspace_root=workspace_root),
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
    preview_digest: str | None = None,
    confirmed: bool = False,
    operation_id: str | None = None,
    gateway: Any = None,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """受信写入：必须提供本机可信维护者确认；否则拒绝并转交维护者预览。"""
    decision = validate_agent_confirmation(confirmation)
    if not decision["allowed"]:
        raise AgentVisibilityConfirmationError(decision["reason"], code=decision["code"])
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        apply_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        apply_publish,
        revoke_public_instance,
    )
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
            confirmed=confirmed,
            config=config,
            gateway=gateway_obj,
            operation_id=operation_id,
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        result = apply_policy_change(
            registry,
            instance_id,
            {"private": list(private or [])},
            gateway=gateway_obj,
            preview_digest=preview_digest,
            confirmed=confirmed,
            operation_id=operation_id,
            config=config,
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
            preview_digest=preview_digest,
            confirmed=confirmed,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        result = revoke_public_instance(
            registry,
            instance_id,
            preview_digest=preview_digest,
            confirmed=confirmed,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
        )
    elif action == "defaults":
        result = apply_application_default_change(
            workspace, list(private or []), preview_digest=preview_digest or "", config=config
        )
    elif action == "management":
        result = apply_management_change(
            workspace,
            {"scope": (mode or "local"), "networks": list(private or [])},
            preview_digest=preview_digest or "",
            confirmed=confirmed,
            session_source=listen_host or "127.0.0.1",
            session_kind="local",
        )
    else:
        raise ValueError(f"未知可见范围写入动作：{action}")
    return redact_visibility_payload(result, workspace_root=workspace_root)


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
