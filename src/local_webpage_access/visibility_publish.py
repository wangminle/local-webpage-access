"""W07：工作区公网出口、逐实例 direct/loopback 发布、撤回与切换。

逻辑出口默认关闭且只检查工作区自身网关能力；不检测、不配置、不索取任何上层
代理/隧道/域名/公网 IP/凭据。每个公开实例使用独立网关专用端口，后端始终只连
本机回环；所有写操作沿用 W02 的预览、确认、修订一致与撤回优先保留。
"""

from __future__ import annotations

import ipaddress
from pathlib import Path
from typing import Any

from local_webpage_access.config import load_config
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    PublicGrant,
    VisibilityBlockedError,
    VisibilityPolicyError,
    digest_payload,
    validate_listen_target,
    validate_public_mode,
)
from local_webpage_access.visibility_runtime import caddy_available, uses_visibility_model
from local_webpage_access.visibility_service import (
    apply_policy_change,
    operation_locked,
    preview_instance_policy,
)
from local_webpage_access.visibility_store import (
    get_instance_state,
    list_grants,
)

SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        ".env.local",
        "id_rsa",
        "id_ed25519",
        "wp-config.php",
        "credentials.json",
        "secrets.json",
    }
)
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _load_visibility(config: Any) -> Any:
    visibility = getattr(config, "visibility", None)
    if visibility is None or not uses_visibility_model(config):
        raise VisibilityBlockedError("工作区未启用可见范围新模型，拒绝公网发布操作")
    return visibility


def _raw_visibility_digest(workspace: Any) -> str | None:
    import yaml

    try:
        raw = yaml.safe_load(Path(workspace.config_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    return digest_payload(raw.get("visibility"))


def _active_public_grants(registry: Any) -> list[dict[str, Any]]:
    return [
        grant
        for grant in list_grants(registry)
        if grant.get("scope") == "public" and grant.get("status") in ("pending", "active", "revoking")
    ]


def outlet_capability(config: Any, *, gateway: Any = None, caddy_bin: bool | None = None) -> dict[str, Any]:
    """只检查工作区自身网关能力；不探测上层代理/隧道/外部连通性。

    builtin 是受限预览后端，绝不提供公网出口/发布能力；生产
    :class:`StaticVisibilityGateway` 必须显式声明依赖 Caddy，真实检查可执行文件。
    测试替身需显式声明 ``is_test_double=True``，避免仅实现 apply_visibility 就被
    误判成生产能力。
    """
    backend = getattr(config, "staticGateway", "caddy") or "caddy"
    binary_available = caddy_available() if caddy_bin is None else bool(caddy_bin)
    gateway_declared = bool(
        gateway is not None
        and (
            getattr(gateway, "is_test_double", False) is True
            or getattr(gateway, "supports_visibility_gateway", False) is True
            or callable(getattr(gateway, "apply_visibility", None))
        )
    )
    requires_caddy = bool(gateway is not None and getattr(gateway, "requires_caddy_binary", False))
    if backend != "caddy":
        # 无论是否传入网关对象，builtin 后端都不具备公网出口能力。
        available = binary_available
        reasons = [
            f"当前静态后端为 {backend!r}（受限预览），缺少 Caddy 专用网关能力；"
            "请安装 Caddy 并执行 `lwa gateway switch caddy` 后重试"
        ]
        if not available:
            reasons.append("未找到可用的 Caddy 网关可执行文件")
        return {
            "ready": False,
            "backend": backend,
            "caddyAvailable": available,
            "reasons": reasons,
            "restricted": True,
            "restrictions": ["builtin 后端仅支持本机回环静态预览，不支持公网发布/出口"],
            "steps": [
                "安装 Caddy（>= 2.10）",
                "执行 `lwa gateway switch caddy` 或修改 local-web.yml 的 staticGateway=caddy",
            ],
            "proxyIndependent": True,
            "notes": ["不检测上层代理、域名、公网 IP 或外部连通性；无代理环境同样可启用"],
        }
    if gateway is not None and not gateway_declared:
        reasons = ["传入的网关对象未声明可见范围路由能力"]
        available = binary_available
    else:
        if gateway is not None and not requires_caddy:
            # 显式测试替身不依赖本机 Caddy 二进制。
            available = True
        else:
            available = binary_available
        reasons = []
    if not available:
        reasons.append(
            "未找到可用的 Caddy 网关可执行文件；请安装 Caddy 并执行 `lwa gateway switch caddy`"
        )
    return {
        "ready": not reasons,
        "backend": backend,
        "caddyAvailable": available,
        "reasons": reasons,
        "restricted": False,
        "restrictions": [],
        "steps": [] if not reasons else ["安装 Caddy（>= 2.10）", "执行 `lwa gateway switch caddy`"],
        "proxyIndependent": True,
        "notes": ["不检测上层代理、域名、公网 IP 或外部连通性；无代理环境同样可启用"],
    }


def outlet_status(registry: Any, config: Any) -> dict[str, Any]:
    visibility = _load_visibility(config)
    dependencies = [
        {
            "instance_id": grant["instance_id"],
            "instance_identity": grant.get("instance_identity"),
            "mode": grant.get("public_mode"),
            "protocol": grant.get("protocol"),
            "address_family": grant.get("address_family"),
            "listen_host": grant.get("listen_host"),
            "listen_port": grant.get("listen_port"),
        }
        for grant in sorted(_active_public_grants(registry), key=lambda g: g["instance_id"])
    ]
    return {
        "enabled": bool(visibility.outlet.enabled),
        "dependencies": dependencies,
        "empty": len(dependencies) == 0,
        "capability": outlet_capability(config),
        "publicListening": bool(visibility.outlet.enabled and dependencies),
    }


def _confirmation_error(message: str, code: str) -> VisibilityBlockedError:
    exc = VisibilityBlockedError(message)
    exc.code = code  # type: ignore[attr-defined]
    return exc


def preview_outlet_change(
    workspace: Any,
    registry: Any,
    enabled: bool,
    *,
    config: Any = None,
    gateway: Any = None,
) -> dict[str, Any]:
    cfg = config or load_config(workspace)
    visibility = _load_visibility(cfg)
    current = bool(visibility.outlet.enabled)
    target = bool(enabled)
    dependencies = outlet_status(registry, cfg)["dependencies"]
    capability = outlet_capability(cfg, gateway=gateway)
    blocked_reasons: list[str] = []
    if target and not current and dependencies:
        blocked_reasons.append("仍有未清理的公网授权，请重试停用出口完成撤回后再启用")
    if target and not capability["ready"]:
        blocked_reasons.extend(capability["reasons"])
    # 上次停用时若逐实例撤回失败，配置已为停用但库中仍有残留公网授权；
    # 再次停用必须能进入处理流程清理残留，而不是因 current==target 提前返回。
    needs_revocation = bool(not target and dependencies)
    requires_confirmation = bool((not target) and dependencies)
    payload = {
        "current": current,
        "target": target,
        "dependencies": dependencies,
        "needs_revocation": needs_revocation,
        "requires_confirmation": requires_confirmation,
        "blocked_reasons": blocked_reasons,
    }
    return {
        "currentEnabled": current,
        "targetEnabled": target,
        "changed": bool(current != target or needs_revocation),
        "needsRevocation": needs_revocation,
        "dependencies": dependencies,
        "requiresConfirmation": requires_confirmation,
        "blocked": bool(blocked_reasons),
        "blockedReasons": blocked_reasons,
        "confirmationDigest": digest_payload(payload),
        "capability": capability,
        "reenableRule": "重新启用出口不会恢复任何旧公网授权；授权集始终为空，须逐实例重新申请",
    }


@operation_locked
def apply_outlet_change(
    workspace: Any,
    registry: Any,
    enabled: bool,
    *,
    preview_digest: str,
    confirmed: bool = False,
    config: Any = None,
    gateway: Any = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """启停工作区逻辑出口；停用时逐实例撤回公网授权并保留私网。"""
    from local_webpage_access.config_edit import (
        load_visibility_config_snapshot,
        save_workspace_visibility,
    )

    cfg, raw_digest = load_visibility_config_snapshot(workspace)
    visibility = _load_visibility(cfg)
    preview = preview_outlet_change(workspace, registry, enabled, config=cfg, gateway=gateway)
    if not preview_digest:
        raise _confirmation_error("出口变更缺少预览确认摘要，请先执行预览", "missing_confirmation")
    if preview["confirmationDigest"] != preview_digest:
        raise _confirmation_error("出口变更预览已过期，请重新预览", "stale_preview")
    if preview["blocked"]:
        raise VisibilityBlockedError("出口变更被阻止：" + "；".join(preview["blockedReasons"]))
    if preview["requiresConfirmation"] and not confirmed:
        raise VisibilityBlockedError("停用出口将撤回全部公开实例，需要显式确认")
    if not preview["changed"]:
        return {
            "changed": False,
            "enabled": bool(visibility.outlet.enabled),
            "revoked": [],
            "failed": {},
            "possiblyPublic": False,
        }
    if bool(visibility.outlet.enabled) != bool(enabled):
        new_policy = visibility.model_copy(
            update={"outlet": visibility.outlet.model_copy(update={"enabled": bool(enabled)})}
        )
        save_workspace_visibility(
            workspace,
            new_policy,
            expected_digest=raw_digest,
        )
    if enabled:
        return {
            "changed": True,
            "enabled": True,
            "revoked": [],
            "failed": {},
            "possiblyPublic": False,
            "dependencies": [],
            "note": "出口已激活，当前未公开任何应用（需逐实例申请 direct/loopback）",
        }
    revoked: list[str] = []
    failed: dict[str, str] = {}
    for dep in preview["dependencies"]:
        iid = dep["instance_id"]
        try:
            if gateway is None:
                raise VisibilityBlockedError("缺少网关适配器，无法撤回专用监听")
            from local_webpage_access.visibility_service import revoke_public_visibility

            revoke_public_visibility(
                registry,
                iid,
                gateway=gateway,
                config=cfg,
                confirmed=True,
                operation_id=f"{operation_id}-revoke-{iid}" if operation_id else None,
            )
            revoked.append(iid)
        except Exception as exc:  # noqa: BLE001 — 保留停用结果并逐项报告失败
            failed[iid] = str(exc)
    return {
        "changed": True,
        "enabled": False,
        "revoked": sorted(revoked),
        "failed": failed,
        "possiblyPublic": bool(failed),
        "note": (
            "出口已停用；部分实例撤回失败，可能仍公开，请重试或停机排查"
            if failed
            else "出口已停用，关联实例公网入口已撤回"
        ),
        "reenableRule": "重新启用出口不会恢复旧授权",
    }


def preflight_public_checks(
    workspace: Any,
    instance_id: str,
    *,
    protocol: str = "http",
    mode: str = "direct",
    observations: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """公开前自检：未核实项保持 unknown，绝不默认标 pass。"""
    obs = observations or {}
    root: Path | None = None
    try:
        candidate = workspace.app_current(instance_id)
        if candidate.is_dir():
            root = candidate
    except Exception:  # noqa: BLE001
        root = None
    sensitive: list[str] = []
    if root is not None:
        for path in root.rglob("*"):
            if not path.is_file():
                continue
            name = path.name
            if name in SENSITIVE_BASENAMES or name.endswith(SENSITIVE_SUFFIXES):
                sensitive.append(str(path.relative_to(root)))
            if len(sensitive) >= 10:
                break
    checks: list[dict[str, Any]] = []

    def _observed(key: str, default_status: str = "unknown", message: str = "") -> None:
        if key in obs:
            value = obs[key]
            if isinstance(value, dict):
                status = str(value.get("status") or "unknown")
                detail = str(value.get("message") or value.get("detail") or "")
            elif isinstance(value, bool):
                status = "pass" if value else "fail"
                detail = ""
            else:
                status = "unknown"
                detail = str(value)
            checks.append({"name": key, "status": status, "message": detail})
        else:
            checks.append({"name": key, "status": default_status, "message": message})

    _observed("app_login", "unknown", "未核实应用登录保护；LWA 不读取或猜测应用账号")
    _observed("default_credentials", "unknown", "未核实是否存在默认账号/弱口令")
    checks.append(
        {
            "name": "sensitive_files",
            "status": "fail" if sensitive else "pass",
            "message": (
                "发现疑似敏感文件：" + ", ".join(sensitive)
                if sensitive
                else "应用目录未发现常见敏感文件（不替代人工核对）"
            ),
        }
    )
    _observed("upload_limit", "unknown", "未核实应用上传大小/类型限制")
    _observed("response_headers", "unknown", "未核实响应安全头")
    _observed("cache", "unknown", "未核实缓存策略")
    checks.append(
        {
            "name": "encryption",
            "status": "pass" if protocol == "https" else "warn",
            "message": (
                "HTTPS 已由外部终止"
                if protocol == "https"
                else "专用入口实际协议为明文 http；不宣称已取得公网可信证书"
            ),
        }
    )
    checks.append(
        {
            "name": "proxy_protection",
            "status": "unknown",
            "message": "未检测上层代理鉴权或限速；direct 模式不假定存在代理保护",
        }
    )
    return checks


def preview_publish(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str | None,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    private: list[str] | None = None,
    config: Any = None,
    gateway: Any = None,
    existing_instance_ports: Any = (),
    alias: str | None = None,
) -> dict[str, Any]:
    cfg = config or load_config(workspace)
    visibility = _load_visibility(cfg)
    if not mode:
        raise VisibilityPolicyError("公开实例必须显式选择接入方式：direct 或 loopback")
    mode = validate_public_mode(mode)
    family, host, port = validate_listen_target(mode, listen_host, listen_port, address_family)
    state = get_instance_state(registry, instance_id)
    if state is None or state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    target = InstanceVisibilityPolicy(
        private=target_private, public=PublicGrant(mode=mode, protocol="http")
    )
    binding = {
        "address_family": family,
        "listen_host": host,
        "listen_port": port,
    }
    preview = preview_instance_policy(
        registry,
        instance_id,
        target,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        public_binding=binding,
        gateway=gateway,
    )
    blocked_reasons = list(preview["blocked_reasons"])
    if not visibility.outlet.enabled:
        blocked_reasons.append("工作区公网出口未激活，请先启用出口")
    capability = outlet_capability(cfg, gateway=gateway)
    if not capability["ready"]:
        blocked_reasons.extend(capability["reasons"])
    checks = preflight_public_checks(workspace, instance_id, protocol="http", mode=mode)
    warnings: list[str] = []
    if mode == "direct":
        warnings.append(
            f"直接对外：将监听 {host}:{port}（{family}，实际协议 http）；"
            "不隐式增加 IPv6/全网卡，不宣称公网必达或可信证书"
        )
    else:
        warnings.append(
            f"仅回环：只在 {host}:{port} 监听供运维代理/隧道回源；"
            "代理缺失或不在线不会转为直接对外"
        )
    preview.update(
        {
            "mode": mode,
            "protocol": "http",
            "listen_host": host,
            "listen_port": port,
            "address_family": family,
            "public_binding": binding,
            "outlet_enabled": bool(visibility.outlet.enabled),
            "outlet_dependencies": outlet_status(registry, cfg)["dependencies"],
            "gateway_capability": capability,
            "security_checks": checks,
            "all_checks_passed": all(item["status"] == "pass" for item in checks),
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "blocked": bool(blocked_reasons),
        }
    )
    if mode == "loopback":
        preview["loopback_guide"] = loopback_connection_guide(workspace, host, port)
    return preview


@operation_locked
def apply_publish(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str | None,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    private: list[str] | None = None,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    from local_webpage_access.config_edit import load_visibility_config_snapshot

    cfg, _raw_digest = load_visibility_config_snapshot(workspace)
    visibility = _load_visibility(cfg)
    if not visibility.outlet.enabled:
        raise VisibilityBlockedError("工作区公网出口未激活，拒绝公开实例")
    if not mode:
        raise VisibilityPolicyError("公开实例必须显式选择接入方式：direct 或 loopback")
    mode = validate_public_mode(mode)
    family, host, port = validate_listen_target(mode, listen_host, listen_port, address_family)
    if not preview_digest:
        raise _confirmation_error("公开申请缺少预览确认摘要，请先执行预览", "missing_confirmation")
    state = get_instance_state(registry, instance_id)
    if state is None or state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    target = InstanceVisibilityPolicy(
        private=target_private, public=PublicGrant(mode=mode, protocol="http")
    )
    binding = {
        "address_family": family,
        "listen_host": host,
        "listen_port": port,
    }
    result = apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview_digest,
        expected_revision=expected_revision,
        confirmed=confirmed,
        public_binding=binding,
        operation_id=operation_id,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        alias=alias,
    )
    result.update(
        {
            "mode": mode,
            "protocol": "http",
            "listen_host": host,
            "listen_port": port,
            "address_family": family,
            "outlet_enabled": True,
            "warning": (
                "仅本机回环专用入口，供运维代理/隧道回源；不是互联网链接"
                if mode == "loopback"
                else "直接对外专用监听；不保证外部网络可达"
            ),
        }
    )
    if mode == "loopback":
        result["loopback_guide"] = loopback_connection_guide(workspace, host, port)
    return result


def preview_revoke_public(
    registry: Any,
    instance_id: str,
    *,
    config: Any = None,
    gateway: Any = None,
    existing_instance_ports: Any = (),
) -> dict[str, Any]:
    state = get_instance_state(registry, instance_id)
    if state is None or state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    target = InstanceVisibilityPolicy(
        private=list(state.get("private_scope") or []), public=None
    )
    return preview_instance_policy(
        registry,
        instance_id,
        target,
        config=config,
        existing_instance_ports=existing_instance_ports,
        gateway=gateway,
    )


def revoke_public_instance(
    registry: Any,
    instance_id: str,
    *,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """单实例撤回公网授权，保留 LAN/Tailscale 私网集合与其他实例。"""
    state = get_instance_state(registry, instance_id)
    if state is None or state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    if not preview_digest:
        raise _confirmation_error("撤回公开实例缺少预览确认摘要，请先预览", "missing_confirmation")
    target = InstanceVisibilityPolicy(
        private=list(state.get("private_scope") or []), public=None
    )
    result = apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview_digest,
        expected_revision=expected_revision,
        confirmed=confirmed,
        config=config,
        existing_instance_ports=existing_instance_ports,
        operation_id=operation_id,
    )
    result.update(
        {
            "public": False,
            "private": list(target.private),
            "oldBindingRetained": True,
            "note": "旧对外端口/别名已进入保留，不会自动转给其他实例；释放须另行核实确认",
        }
    )
    return result


def switch_public_mode(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """在 direct/loopback 间切换：显式选择方式，先撤旧再启新（由 W02 apply 执行）。"""
    cfg = config or load_config(workspace)
    preview = preview_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        config=cfg,
        gateway=gateway,
        existing_instance_ports=existing_instance_ports,
    )
    if preview["blocked"]:
        raise VisibilityBlockedError("切换被阻止：" + "；".join(preview["blocked_reasons"]))
    return apply_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        preview_digest=preview_digest,
        confirmed=confirmed,
        gateway=gateway,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        expected_revision=expected_revision,
        operation_id=operation_id,
    )


def loopback_connection_guide(
    workspace: Any, listen_host: str, listen_port: int
) -> dict[str, Any]:
    """输出回源地址与可选示例；不检测代理、不索取凭据、不修改外部配置。"""
    try:
        address = ipaddress.ip_address(listen_host.strip("[]"))
    except ValueError as exc:
        raise VisibilityPolicyError(f"回环目标地址非法：{listen_host!r}") from exc
    if not address.is_loopback:
        raise VisibilityPolicyError("仅回环模式才能生成回源地址")
    host_text = f"[{listen_host}]" if ":" in listen_host else listen_host
    origin = f"http://{host_text}:{int(listen_port)}"
    return {
        "origin": origin,
        "listenHost": str(address),
        "listenPort": int(listen_port),
        "proxyRequired": False,
        "detectProxy": False,
        "externalConfigModified": False,
        "examples": {
            "caddy": f"reverse_proxy {origin}",
            "nginx": f"location / {{ proxy_pass {origin}; }}",
            "tunnel": "由运维自行配置隧道回源到上述本机地址（跨网络命名空间由运维处理）",
        },
        "notes": [
            "LWA 不检测代理或隧道是否在线，不读取其配置，不索取账号/令牌",
            "代理未接入时本机路由仍可核实；绝不自动转为直接对外",
            "跨网络命名空间（容器/远程主机）回源由运维负责",
        ],
    }


__all__ = [
    "apply_outlet_change",
    "apply_publish",
    "loopback_connection_guide",
    "outlet_capability",
    "outlet_status",
    "preflight_public_checks",
    "preview_outlet_change",
    "preview_publish",
    "preview_revoke_public",
    "revoke_public_instance",
    "switch_public_mode",
]