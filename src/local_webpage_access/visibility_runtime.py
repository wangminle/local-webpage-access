"""新可见范围模型的监听/后端运行时约束（WBS W03.01–W03.07）。

只在新模型（``local-web.yml`` 明确存在 ``visibility`` 段）生效；旧工作区保持
既有行为，避免中间版本切换正式安装默认。收敛原则：

* 管理服务从第一个 socket 起只监听回环（省略或显式同值 127.0.0.1）；
* 静态实例后端（builtin/Caddy 站点/Compose 发布）只绑定回环；
* ``builtin`` 仅作本机回环静态预览，不提供别名/内部 HTTPS/远程入口；
* 补装 Caddy 不自动放宽权限；实际后端与限制原因分开报告。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from local_webpage_access.visibility_policy import VisibilityBlockedError, VisibilityPolicyError

LOOPBACK_BIND = "127.0.0.1"
BUILTIN_RESTRICTION_REASON = (
    "builtin 仅提供本机回环静态预览，不支持路径别名、内部 HTTPS、LAN、Tailscale 或公网通路"
)


def uses_visibility_model(config: Any) -> bool:
    return getattr(config, "visibility", None) is not None


def assert_workspace_startable(workspace: Any, config: Any) -> str:
    """前台/后台启动前核对工作区模型；恢复/冲突状态拒绝启动。"""
    from local_webpage_access.visibility_store import classify_workspace

    root = getattr(workspace, "root", workspace)
    classification = classify_workspace(Path(root))
    if uses_visibility_model(config) and classification in (
        "recovery_required",
        "new",
    ):
        raise VisibilityBlockedError(
            f"工作区状态为 {classification}，需要先完成迁移/恢复流程后再启动服务"
        )
    if uses_visibility_model(config) and classification == "legacy":
        raise VisibilityBlockedError("工作区为旧模型但配置声明了新可见范围，需先迁移/恢复")
    return classification


def resolve_manager_bind(
    config: Any,
    *,
    host: str | None = None,
    explicit_host: bool = False,
) -> str:
    """解析管理服务最终监听地址；新模型只允许 127.0.0.1，不依赖 TLS 开关。"""
    if uses_visibility_model(config):
        if explicit_host or (host is not None and host != ""):
            if host != LOOPBACK_BIND:
                raise VisibilityBlockedError(
                    f"新模型管理服务只允许监听 {LOOPBACK_BIND}，拒绝 {host!r}；"
                    "远程管理需经内部 HTTPS 网关"
                )
        return LOOPBACK_BIND
    if host:
        return host
    return getattr(config, "managerHost", "0.0.0.0") or "0.0.0.0"


def resolve_static_bind(config: Any, *, backend: str = "caddy") -> str:
    """解析实例后端/站点发布绑定地址；新模型强制回环。"""
    configured = getattr(config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
    if uses_visibility_model(config):
        if configured != LOOPBACK_BIND:
            raise VisibilityBlockedError(
                f"新模型实例后端只允许绑定 {LOOPBACK_BIND}，"
                f"拒绝 instanceBindHost={configured!r}（不得全网直连）"
            )
        return LOOPBACK_BIND
    return configured


def compose_publish_bind(config: Any | None) -> str | None:
    """返回 Compose 端口发布 host IP；None 表示通配发布（仅旧模型允许）。"""
    if config is None:
        return None
    configured = getattr(config, "instanceBindHost", "0.0.0.0") or "0.0.0.0"
    if uses_visibility_model(config):
        if configured != LOOPBACK_BIND:
            raise VisibilityBlockedError(
                f"新模型容器发布只允许绑定 {LOOPBACK_BIND}，拒绝 instanceBindHost={configured!r}"
            )
        return LOOPBACK_BIND
    if configured in ("0.0.0.0", "::"):
        return None
    return configured


def caddy_available() -> bool:
    return shutil.which("caddy") is not None


@dataclass
class GatewayRuntimeStatus:
    expected_gateway: str
    actual_gateway: str
    restricted: bool = False
    restrictions: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "expectedGateway": self.expected_gateway,
            "actualGateway": self.actual_gateway,
            "restricted": self.restricted,
            "restrictions": list(self.restrictions),
            "reasons": list(self.reasons),
            "steps": list(self.steps),
        }


def gateway_runtime_status(config: Any, *, caddy_bin: bool | None = None) -> GatewayRuntimeStatus:
    """分开报告期望网关、实际网关、限制原因与补装/切换步骤。"""
    expected = getattr(config, "staticGateway", "caddy") or "caddy"
    available = caddy_available() if caddy_bin is None else caddy_bin
    new_model = uses_visibility_model(config)
    if expected == "builtin":
        return GatewayRuntimeStatus(
            expected_gateway="builtin",
            actual_gateway="builtin",
            restricted=True,
            restrictions=[BUILTIN_RESTRICTION_REASON],
            reasons=["用户显式选择 builtin 受限后端"],
            steps=["安装 Caddy 后执行 `lwa gateway switch caddy` 或修改 local-web.yml"],
        )
    if available:
        return GatewayRuntimeStatus(expected_gateway="caddy", actual_gateway="caddy")
    if new_model:
        tls = "internal" if getattr(config, "gatewayTls", "off") == "internal" else "off"
        restrictions = [BUILTIN_RESTRICTION_REASON]
        if tls == "internal":
            restrictions.append("未安装 Caddy：内部 HTTPS 不可用")
        return GatewayRuntimeStatus(
            expected_gateway="caddy",
            actual_gateway="builtin",
            restricted=True,
            restrictions=restrictions,
            reasons=["未找到 caddy 可执行文件，新模型仅保留回环静态预览"],
            steps=["运行 `lwa setup --install-caddy` 或 `lwa init --install-caddy` 安装 Caddy"],
        )
    return GatewayRuntimeStatus(
        expected_gateway="caddy",
        actual_gateway="builtin",
        restricted=True,
        restrictions=[BUILTIN_RESTRICTION_REASON],
        reasons=["未找到 caddy 可执行文件，默认档回退 builtin（旧模型兼容）"],
        steps=["安装 Caddy 后执行 `lwa gateway on`"],
    )


def assert_builtin_preview_allowed(config: Any, *, alias: str | None = None) -> None:
    """受限 builtin 拒绝路径别名与内部 HTTPS（新模型）。"""
    if not uses_visibility_model(config):
        return
    if alias:
        raise VisibilityPolicyError("受限 builtin 后端不支持路径别名；请安装并启用 Caddy 网关")
    if getattr(config, "gatewayTls", "off") == "internal":
        raise VisibilityPolicyError("受限 builtin 后端不支持内部 HTTPS；请安装并启用 Caddy 网关")


__all__ = [
    "BUILTIN_RESTRICTION_REASON",
    "GatewayRuntimeStatus",
    "LOOPBACK_BIND",
    "assert_builtin_preview_allowed",
    "assert_workspace_startable",
    "caddy_available",
    "compose_publish_bind",
    "gateway_runtime_status",
    "resolve_manager_bind",
    "resolve_static_bind",
    "uses_visibility_model",
]
