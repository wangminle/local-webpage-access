"""全局配置：定义 ``local-web.yml`` 结构、默认值和加载逻辑。

对应 WBS-02。配置字段与 V1 设计说明第 6、13、16 节保持一致。
"""

from __future__ import annotations

import ipaddress
import math
import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from local_webpage_access.errors import ConfigError
from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy

MANAGER_PORT_DEFAULT = 17800
PORT_POOL_START_DEFAULT = 18000
PORT_POOL_END_DEFAULT = 19999
# IMP-006：路径别名统一入口端口默认值。8080 避开端口池（18000-19999）与
# 管理页（17800），且无需特权绑定（80 需要 root/cap_net_bind_service）。
# 该端口仅在存在已启用别名时才被 Caddy 占用。
STATIC_GATEWAY_PORT_DEFAULT = 8080
# HTTPS 首版读取层默认值（存量工作区缺省字段的历史解释；升级不得漂移）。
GATEWAY_TLS_DEFAULT = "off"
GATEWAY_TLS_PORT_DEFAULT = 8443
MANAGER_TLS_PORT_DEFAULT = 9443

# 新装显式写入的目标值（只由 new_workspace_config_text() 生成，不修改
# Config/PortPool 的读取层缺省，避免存量工作区原地升级后静默换号）。
NEW_MANAGER_PORT = 17800
NEW_GATEWAY_TLS_PORT = 17843
NEW_HTTP_SHARE_PORT = 17880
NEW_MANAGER_TLS_PORT = 17943
NEW_PORT_POOL_START = 18000
NEW_PORT_POOL_END = 18999
NEW_PORT_POOL_SIZE = 1000
NEW_GATEWAY_TLS = "internal"


class PortPool(BaseModel):
    """端口池范围。"""

    start: int = Field(default=PORT_POOL_START_DEFAULT, ge=1, le=65535)
    end: int = Field(default=PORT_POOL_END_DEFAULT, ge=1, le=65535)

    @model_validator(mode="after")
    def _check_range(self) -> PortPool:
        if self.start > self.end:
            raise ValueError(f"端口池 start({self.start}) 不能大于 end({self.end})")
        if self.end - self.start < 10:
            raise ValueError("端口池范围过小，至少需要 10 个端口")
        return self

    def as_range(self) -> range:
        return range(self.start, self.end + 1)

    def __len__(self) -> int:
        return self.end - self.start + 1


class ResourceLimits(BaseModel):
    """默认容器资源限制。"""

    memory: str = "512m"
    cpus: str = "0.75"

    @field_validator("memory")
    @classmethod
    def _validate_memory(cls, value: str) -> str:
        normalized = str(value).strip().lower()
        if not re.fullmatch(r"[1-9]\d*(?:[kmgt]i?b?|b)?", normalized):
            raise ValueError("memory 必须是正整数加可选单位，如 512m、1g")
        return normalized

    @field_validator("cpus")
    @classmethod
    def _validate_cpus(cls, value: str) -> str:
        normalized = str(value).strip()
        try:
            numeric = float(normalized)
        except ValueError as exc:
            raise ValueError("cpus 必须是正数") from exc
        if not math.isfinite(numeric) or numeric <= 0:
            raise ValueError("cpus 必须是有限正数")
        return normalized


class StaticRateLimit(BaseModel):
    """静态站点访问频率限制（IMP-005，内网防护）。

    默认关闭；仅在 Caddy 含 ``http.handlers.rate_limit`` 模块时生效。
    builtin 模式不支持限流。

    * ``rps`` —— 每客户端每秒平均请求数（稳态补充速率）；
    * ``burst`` —— 令牌桶容量（允许的瞬时突发请求数）。
    两者映射为 Caddy ``rate_limit`` 指令的 ``events=burst`` / ``window=burst/rps``。
    """

    enabled: bool = False
    rps: int = Field(default=3, ge=1, le=10000)
    burst: int = Field(default=6, ge=1, le=100000)


# BUG-200：容器构建期国内镜像（与 install-docker 阿里云默认口径一致）。
_CHINA_PIP = "https://mirrors.aliyun.com/pypi/simple/"
_CHINA_NPM = "https://registry.npmmirror.com"
_CHINA_NODE_DIST = "https://mirrors.aliyun.com/nodejs-release"
_CHINA_APT = "mirrors.aliyun.com"
# BUG-988：alpine 的 apk 仓库镜像（替换 /etc/apk/repositories 的
# dl-cdn.alpinelinux.org 主机段）；实测官方 CDN 慢网络下 39 包 30 分钟装不完。
_CHINA_APK = "mirrors.aliyun.com"
# issue #35：阿里主源失败后切清华，再回落官方。清华在国内大包场景实测更稳。
_CHINA_APT_FALLBACKS = ("mirrors.tuna.tsinghua.edu.cn", "deb.debian.org")
# issue #18：pip || 切源链——阿里（主源）→ 官方 PyPI → 腾讯云。
# extra-index-url 不能在主源慢但包存在时切走；硬故障才走下一段。
_OFFICIAL_PYPI = "https://pypi.org/simple"
_TENCENT_PIP = "https://mirrors.cloud.tencent.com/pypi/simple/"
_CHINA_PIP_FALLBACKS = (_OFFICIAL_PYPI, _TENCENT_PIP)


class BuildMirrors(BaseModel):
    """Dockerfile 构建依赖镜像源（BUG-200 / BUG-201）。

    面向国内小主机：默认 ``enabled=true``，注入 pip/npm/Node 发行包与 apt 镜像。
    海外环境可设 ``enabled: false`` 走官方源。字段非空时覆盖 preset 默认值。

    issue #18：``pipFallbacks`` 是主源失败后的 ``||`` 切源列表（china 默认
    官方 PyPI → 腾讯云）；``pipRetries`` / ``pipTimeout`` 写入每段 pip 命令。
    显式 ``pipFallbacks: []`` 关闭切源。``pipExtraIndex`` 保留解析兼容，
    默认不再注入 ``--extra-index-url``（同版本包不会因主源慢而切走）。

    issue #34 / #35：``aptFallbacks`` / ``aptRetries`` / ``aptTimeout`` 与 pip
    同构；china 默认清华 → 官方。显式 ``aptFallbacks: []`` 关闭切源。
    """

    enabled: bool = True
    preset: str = "china"  # china | none
    pip: str | None = None
    pipExtraIndex: str | None = None
    pipFallbacks: list[str] | None = None
    pipRetries: int = Field(default=3, ge=0, le=20)
    pipTimeout: int = Field(default=60, ge=1, le=600)
    npm: str | None = None
    nodeDistBase: str | None = None
    aptMirror: str | None = None
    # issue #34 / #35：apt 与 pip 对称。china 默认阿里主源，失败切清华再官方。
    # 重试/超时取较小值，让主源快速失败后切源，避免在坏 IP 上耗尽长时间重试。
    aptFallbacks: list[str] | None = None
    aptRetries: int = Field(default=2, ge=0, le=20)
    aptTimeout: int = Field(default=30, ge=1, le=600)
    # BUG-988：alpine apk 仓库镜像主机（如 mirrors.aliyun.com）；空 = 不替换
    # /etc/apk/repositories。china 预置默认阿里，preset=none/enabled=false 不注入。
    apkMirror: str | None = None
    # DEV-146（S3-07）：每个源候选从 update 到下载完成的总时间预算（秒）。
    # aptTimeout 只是连接/无数据超时，Retries 叠加多 IP 解析仍可拖到数分钟；
    # 预算到点即放弃当前源并 || 切下一个。0 = 不限（默认，渲染结果与旧版一致）。
    aptBudget: int = Field(default=0, ge=0, le=3600)

    @field_validator("preset")
    @classmethod
    def _validate_preset(cls, v: str) -> str:
        allowed = {"china", "none"}
        lower = (v or "none").lower()
        if lower not in allowed:
            raise ValueError(f"buildMirrors.preset 必须是 {allowed} 之一，得到 {v!r}")
        return lower

    def resolved(self) -> BuildMirrors:
        """返回已展开 URL 的副本（enabled=false 时各源为 None）。"""
        if not self.enabled or self.preset == "none":
            return BuildMirrors(
                enabled=False,
                preset="none",
                pip=None,
                pipExtraIndex=None,
                pipFallbacks=[],
                pipRetries=self.pipRetries,
                pipTimeout=self.pipTimeout,
                npm=None,
                nodeDistBase=None,
                aptMirror=None,
                aptFallbacks=[],
                aptRetries=self.aptRetries,
                aptTimeout=self.aptTimeout,
                aptBudget=self.aptBudget,
                apkMirror=None,
            )
        fallbacks = (
            [u.rstrip("/") for u in self.pipFallbacks]
            if self.pipFallbacks is not None
            else [u.rstrip("/") for u in _CHINA_PIP_FALLBACKS]
        )
        apt_fallbacks = (
            [h.strip() for h in self.aptFallbacks]
            if self.aptFallbacks is not None
            else list(_CHINA_APT_FALLBACKS)
        )
        return BuildMirrors(
            enabled=True,
            preset="china",
            pip=self.pip or _CHINA_PIP,
            pipExtraIndex=self.pipExtraIndex,
            pipFallbacks=fallbacks,
            pipRetries=self.pipRetries,
            pipTimeout=self.pipTimeout,
            npm=self.npm or _CHINA_NPM,
            nodeDistBase=(self.nodeDistBase or _CHINA_NODE_DIST).rstrip("/"),
            aptMirror=self.aptMirror or _CHINA_APT,
            aptFallbacks=apt_fallbacks,
            aptRetries=self.aptRetries,
            aptTimeout=self.aptTimeout,
            aptBudget=self.aptBudget,
            apkMirror=self.apkMirror or _CHINA_APK,
        )


# BUG-968：构建容器访问宿主机回环代理时改用的宿主网关名（compose 注入
# host-gateway 映射；Docker Desktop 原生解析该名）。
HOST_GATEWAY_NAME = "host.docker.internal"


class BuildProxy(BaseModel):
    """工作区构建代理。只作用于容器内安装和宿主机前端安装。

    ``enabled`` 为 false 或 ``url`` 为空时，构建保持原有直连/镜像源行为。
    已运行容器的出站流量不使用这里的地址。基础镜像拉取由 Docker daemon
    执行，不走这里的地址（需另配 daemon/Desktop 代理，BUG-971）。
    """

    enabled: bool = False
    url: str = ""
    # BUG-1067 / issue #159：构建网络。空串 = Docker 默认桥接；``host`` 让构建
    # 容器共享宿主网络栈，可直接访问仅监听宿主 127.0.0.1 的代理（原生 Linux
    # Docker 的桥接网络即使有 host-gateway 映射也到不了宿主回环）。仅在代理
    # 启用时写入 compose ``build.network``。
    network: str = ""

    @field_validator("network", mode="before")
    @classmethod
    def _validate_network(cls, value: object) -> str:
        text = "" if value is None else str(value).strip().lower()
        if text in {"", "default", "bridge"}:
            return ""
        if text == "host":
            return "host"
        raise ValueError("构建网络只支持留空（默认桥接）或 host")

    def uses_host_network(self) -> bool:
        """构建是否使用宿主网络（仅在代理启用时生效）。"""
        return self.enabled and bool(self.url) and self.network == "host"

    @field_validator("url")
    @classmethod
    def _validate_url(cls, value: str) -> str:
        from urllib.parse import urlparse

        text = (value or "").strip()
        if not text:
            return ""
        if any(ch.isspace() for ch in text):
            raise ValueError("代理地址不能包含空白")
        parsed = urlparse(text)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError(
                "代理地址须以 http:// 或 https:// 开头。"
                "默认构建里的 pip 没有 SOCKS 依赖，不能使用 socks5/socks5h"
            )
        if not parsed.hostname:
            raise ValueError("代理地址缺少主机名")
        # BUG-972：parsed.port 对非数字/越界端口抛 ValueError——不触发它，
        # 非法端口会保存成功、随后构建在 redacted_url 处炸在 Docker 执行之前。
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("代理地址端口非法：须为 1-65535 的数字") from exc
        if port is not None and not 1 <= port <= 65535:
            raise ValueError(f"代理地址端口越界（须为 1-65535）：{port}")
        return text

    @model_validator(mode="after")
    def _enabled_needs_url(self) -> BuildProxy:
        if self.enabled and not self.url:
            raise ValueError("启用构建代理时必须填写代理地址")
        return self

    def uses_loopback_host(self) -> bool:
        """代理主机是否为宿主机回环（127.0.0.0/8、::1、localhost）。"""
        if not self.url:
            return False
        from urllib.parse import urlparse

        host = (urlparse(self.url).hostname or "").strip().lower()
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def container_url(self) -> str:
        """构建容器内使用的代理地址（BUG-968）。

        构建容器里的 127.0.0.1 指向容器自身，宿主机回环代理必须改指
        ``host.docker.internal``（compose 同时注入 host-gateway 映射）。
        凭据、端口与其余部分原样保留；非回环地址不改动。
        """
        from urllib.parse import urlparse, urlunparse

        if not self.url or not self.uses_loopback_host():
            return self.url
        if self.uses_host_network():
            # 宿主网络下容器的 127.0.0.1 就是宿主回环，无需改写。
            return self.url
        parsed = urlparse(self.url)
        userinfo = ""
        if parsed.username:
            userinfo = parsed.username
            if parsed.password:
                userinfo += f":{parsed.password}"
            userinfo += "@"
        port = f":{parsed.port}" if parsed.port else ""
        return urlunparse(parsed._replace(netloc=f"{userinfo}{HOST_GATEWAY_NAME}{port}"))

    def proxy_env(self) -> dict[str, str]:
        """构建子进程和镜像构建参数。未启用时返回空字典。"""
        return self._proxy_env(self.url)

    def container_proxy_env(self) -> dict[str, str]:
        """镜像构建容器视角的代理变量（BUG-968：回环地址已改写）。"""
        return self._proxy_env(self.container_url())

    def _proxy_env(self, url: str) -> dict[str, str]:
        if not self.enabled or not url:
            return {}
        bypass = "localhost,127.0.0.1,::1"
        return {
            "HTTP_PROXY": url,
            "HTTPS_PROXY": url,
            "http_proxy": url,
            "https_proxy": url,
            "NO_PROXY": bypass,
            "no_proxy": bypass,
            # BUG-1062：Node 22+ 内置 fetch/undici（含 Corepack 下载）默认忽略
            # HTTP(S)_PROXY，需显式开启 NODE_USE_ENV_PROXY=1 才走代理。
            "NODE_USE_ENV_PROXY": "1",
        }

    def redacted_url(self) -> str:
        """日志用地址，去掉用户名和密码。"""
        from urllib.parse import urlparse

        parsed = urlparse(self.url)
        host = parsed.hostname or ""
        port = f":{parsed.port}" if parsed.port else ""
        return f"{parsed.scheme}://{host}{port}"


class AgentConfig(BaseModel):
    """Agent 协作配置（AGC-W06，M1）。

    ``allowedSourceRoots``：管理员显式授权给 ``server_directory`` 部署源的
    受控目录根（必须绝对路径）。默认为空 = 全部拒绝（安全默认，§6.2）。
    """

    allowedSourceRoots: list[Path] = Field(default_factory=list)

    # AGC-W10：本 workspace 待执行操作上限（queued + running + cancelling 均占名额），
    # 超限受理返回 busy。cancelling 仍占用执行器，计入上限避免在取消窗口继续灌入。
    maxPendingOperations: int = Field(default=32, ge=1, le=1024)

    @field_validator("allowedSourceRoots")
    @classmethod
    def _validate_absolute(cls, v: list[Path]) -> list[Path]:
        for item in v:
            if not item.is_absolute():
                raise ValueError(f"agent.allowedSourceRoots 必须是绝对路径，得到 {str(item)!r}")
        return v


class Config(BaseModel):
    """``local-web.yml`` 的完整配置模型。"""

    managerPort: int = Field(default=MANAGER_PORT_DEFAULT, ge=1, le=65535)
    managerHost: str = "0.0.0.0"
    managerEnabled: bool = True
    # IMP-046：管理页 API token 自动轮换周期（小时），默认 168h（7×24）。
    # 到期后 manager 进程内后台线程自动换新 token；旧 token 立即失效。
    managerTokenRotateHours: int = Field(default=168, ge=1, le=8760)
    portPool: PortPool = Field(default_factory=PortPool)
    staticGateway: str = "caddy"
    # IMP-006：路径别名统一入口端口。仅当存在已启用的别名时，Caddy 才会在该
    # 端口上监听并按 ``/<alias>/*`` 反向代理到各实例 hostPort；无别名时该端口
    # 不被占用。``None`` 表示彻底关闭别名入口（即便实例配置了 alias 也只走端口）。
    staticGatewayPort: int | None = Field(default=STATIC_GATEWAY_PORT_DEFAULT, ge=1, le=65535)
    # P1 试点：仅对 frontend-static 构建产物生成 .gz/.zst/.br 侧车并启用
    # Caddy file_server precompressed；默认关闭，用户可编辑的纯静态目录永不启用。
    staticPrecompress: bool = False
    buildConcurrency: int = Field(default=1, ge=1, le=8)
    # CHK-422：宿主前端/Node 构建单步超时（秒）。excalidraw 级 monorepo 首次
    # install 在 registry 抖动时 600s 不够；与容器构建 1800s 对齐。
    hostBuildTimeout: int = Field(default=1800, ge=60, le=7200)
    # BUG-967（CHK-485 修订）：宿主 Node 不在项目 engines.node 范围时，默认
    # 明确阻断宿主构建（不默认忽略 engines）；设为 true 是显式选择受控忽略
    # （yarn 1 追加 --ignore-engines；pnpm 解除项目 engine-strict=true），
    # 过旧 Node 缺真实 API 的风险由使用者承担。容器构建不受影响。
    nodeEnginesIgnore: bool = False
    # DEV-171：备选 Node 可执行文件绝对路径；仅在项目 engines 与默认 Node
    # 失配时按项目选择最高兼容版本，不修改系统默认 Node。
    # 候选文件名必须为 node，确保父目录前置后实际执行该文件。
    nodeFallbackPaths: list[str] = Field(default_factory=list)
    # BUG-988：容器镜像构建超时（秒）。慢网络宿主（官方 apk CDN 极慢）或
    # HedgeDoc 级大依赖项目 1800s 不够时可调高；与 hostBuildTimeout 解耦。
    buildTimeout: int = Field(default=1800, ge=60, le=21600)
    # BUG-1066：GitHub 浅克隆超时（秒）。大仓或慢网络下 180s 不够时可在工作区
    # 配置或通过环境变量 LWA_GIT_CLONE_TIMEOUT 覆盖。
    gitCloneTimeout: int = Field(default=180, ge=30, le=3600)
    # S3-01 / DEV-157：镜像版本留档——每个实例保留最近 N 个成功构建的镜像
    # 标签（lwa-<id>-app:b<build_id>）与生成物快照；超出的由部署成功后 GC 清理。
    # 正在使用的镜像与上一个可用版本永远不被 GC 删除。
    imageRetention: int = Field(default=3, ge=1, le=50)
    # S3-01：daemon 自愈策略——「最近一次操作失败且容器缺失」时优先拉回
    # 上一个可用镜像版本，而不是按当前源码重建；设为 false 回退原有重建式自愈。
    selfHealPreferLastGood: bool = True
    defaultResourceLimits: ResourceLimits = Field(default_factory=ResourceLimits)
    staticRateLimit: StaticRateLimit = Field(default_factory=StaticRateLimit)
    buildMirrors: BuildMirrors = Field(default_factory=BuildMirrors)
    # 构建代理：管理页「构建代理」写入。空或未启用时不改变构建网络。
    buildProxy: BuildProxy = Field(default_factory=BuildProxy)
    lanIpStrategy: str = "auto"
    manualLanIp: str | None = None
    # ---- HTTPS 首版交付（2026-09-18 WBS / CHK-352）---------------------------
    # gatewayTls：别名入口与管理的传输加密。仅 staticGateway=caddy 支持
    # （internal = Caddy 内嵌 CA 自动签发，根证书经 `lwa ca export` 分发）。
    # 读取层缺省保持历史值 off；新装由 new_workspace_config_text() 显式写入 internal。
    gatewayTls: str = GATEWAY_TLS_DEFAULT
    # BUG-1648：切到 builtin 时被迫暂停的内部 HTTPS 原值；切回 caddy 自动恢复
    # 并清空，避免网关回切后私网入口静默退化为明文 HTTP。
    gatewayTlsSuspended: str | None = None
    # HTTPS 别名入口端口（gatewayTls=internal 时生效；证书 SAN 覆盖回环+LAN IP）
    gatewayTlsPort: int = Field(default=GATEWAY_TLS_PORT_DEFAULT, ge=1, le=65535)
    # 管理面独立 HTTPS origin 端口（独立端口而非同源 /manager/，CHK-352 修订 H1-B5）
    managerTlsPort: int = Field(default=MANAGER_TLS_PORT_DEFAULT, ge=1, le=65535)
    # TLS 开启后的明文入口端口：None=默认关闭（推荐）；设为端口号可保留明文
    # （非安全边界——IP 访问无 HSTS，重定向可被在径剥离，见 docs/https.md）
    # 新模型另见 http_share_port()：显式 gatewayPlainPort 覆盖 staticGatewayPort。
    gatewayPlainPort: int | None = Field(default=None, ge=1, le=65535)
    # 实例直连绑定地址：0.0.0.0（默认，兼容现状）/ 127.0.0.1（收敛——
    # LAN 仅剩网关入口；影响 builtin --bind、Caddy 站点块、Docker 端口发布）
    instanceBindHost: str = "0.0.0.0"
    logLevel: str = "INFO"
    # AGC-W06：Agent 协作（M1 仅本机 owner；默认空源根=拒绝 server_directory）
    agent: AgentConfig = Field(default_factory=AgentConfig)
    # IMP-033：安装档位与运行身份（缺省 default；full 由 setup --full 写入）
    profile: str = "default"
    serviceUser: str | None = None
    # W01：可见范围策略段（缺省 None=旧工作区，不自动启用新模型）
    visibility: WorkspaceVisibilityPolicy | None = None

    @field_validator("staticGateway")
    @classmethod
    def _validate_gateway(cls, v: str) -> str:
        # IMP-067（067.a）：新写入契约仅 caddy | builtin——nginx 从未实现，
        # 不再是合法新值；旧 YAML 的 nginx 由 load_config 预校验层兼容映射。
        allowed = {"caddy", "builtin"}
        if v not in allowed:
            hint = (
                "（nginx 从未实现；旧配置在加载时自动按 builtin 兼容，如需路径别名请改为 caddy）"
                if v == "nginx"
                else ""
            )
            raise ValueError(f"staticGateway 必须是 {allowed} 之一，得到 {v!r}{hint}")
        return v

    @field_validator("profile")
    @classmethod
    def _validate_profile(cls, v: str) -> str:
        allowed = {"default", "full"}
        lower = (v or "default").lower()
        if lower not in allowed:
            raise ValueError(f"profile 必须是 {allowed} 之一，得到 {v!r}")
        return lower

    @field_validator("logLevel")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in allowed:
            raise ValueError(f"logLevel 必须是 {allowed} 之一，得到 {v!r}")
        return upper

    @field_validator("lanIpStrategy")
    @classmethod
    def _validate_lan_strategy(cls, v: str) -> str:
        allowed = {"auto", "manual"}
        if v not in allowed:
            raise ValueError(f"lanIpStrategy 必须是 {allowed} 之一，得到 {v!r}")
        return v

    @field_validator("nodeFallbackPaths")
    @classmethod
    def _validate_node_fallback_paths(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        for value in values:
            item = value.strip()
            if not item or any(char in item for char in "\0\r\n"):
                raise ValueError("nodeFallbackPaths 不能包含空路径或换行/NUL")
            if not Path(item).is_absolute():
                raise ValueError(f"nodeFallbackPaths 必须是 Node 可执行文件的绝对路径：{item!r}")
            if Path(item).name != "node":
                raise ValueError(f"nodeFallbackPaths 的文件名必须为 node：{item!r}")
            if item not in normalized:
                normalized.append(item)
        return normalized

    @field_validator("manualLanIp")
    @classmethod
    def _validate_manual_lan_ip(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(ipaddress.ip_address(value.strip()))
        except ValueError as exc:
            raise ValueError(f"manualLanIp 不是合法 IP 地址：{value!r}") from exc

    @field_validator("gatewayTls", mode="before")
    @classmethod
    def _validate_gateway_tls(cls, v: Any) -> str:
        # YAML 1.1 陷阱：未加引号的 ``off`` 会被解析成布尔 False——
        # 手写配置几乎必然踩中，按语义归一（False=off，True=internal）。
        if isinstance(v, bool):
            v = "internal" if v else "off"
        allowed = {"off", "internal"}
        if v not in allowed:
            raise ValueError(f"gatewayTls 必须是 {allowed} 之一，得到 {v!r}")
        return v

    @field_validator("gatewayTlsSuspended", mode="before")
    @classmethod
    def _validate_gateway_tls_suspended(cls, v: Any) -> str | None:
        if v in (None, ""):
            return None
        if v != "internal":
            raise ValueError("gatewayTlsSuspended 只能为 null 或 internal")
        return str(v)

    @field_validator("instanceBindHost")
    @classmethod
    def _validate_instance_bind_host(cls, v: str) -> str:
        # CHK-353/BUG-719：仅允许 IPv4 通配或 IPv4 回环——别名反代上游、
        # 健康探测与 access 复核固定走 127.0.0.1，::/::1 绑定会让全部回环
        # 上游与探活失效（IPv6-only 收敛暂不支持，待上游链路整体 v6 化）。
        try:
            normalized = str(ipaddress.ip_address(v.strip()))
        except ValueError as exc:
            raise ValueError(f"instanceBindHost 必须是合法 IP 地址，得到 {v!r}") from exc
        allowed = {"0.0.0.0", "127.0.0.1"}
        if normalized not in allowed:
            raise ValueError(
                f"instanceBindHost 仅支持 0.0.0.0（通配）或 127.0.0.1（回环收敛），"
                f"得到 {normalized!r}——网关别名反代/健康探测固定走 IPv4 回环，"
                "绑定其他地址（含 ::/::1）会使上游与探活失效"
            )
        return normalized

    @model_validator(mode="after")
    def _check_tls_compatibility(self) -> Config:
        # 支持矩阵（D3）：builtin 是 http.server，无 TLS 能力；nginx 在白名单
        # 但无实现分支。TLS 仅 caddy。
        if self.gatewayTls == "internal" and self.staticGateway != "caddy":
            raise ValueError(
                f"gatewayTls=internal 仅支持 staticGateway=caddy"
                f"（当前 {self.staticGateway!r}）；builtin 网关不支持 TLS，"
                "请切换网关或保持 gatewayTls=off",
            )
        return self

    @model_validator(mode="after")
    def _check_manager_port_not_in_pool(self) -> Config:
        if self.portPool.start <= self.managerPort <= self.portPool.end:
            raise ValueError(
                f"管理页端口 {self.managerPort} 不能落在端口池 "
                f"[{self.portPool.start}, {self.portPool.end}] 内",
            )
        if self.lanIpStrategy == "manual" and not self.manualLanIp:
            raise ValueError("lanIpStrategy=manual 时必须提供 manualLanIp")
        # IMP-006：别名入口端口不能与管理页或端口池冲突，否则 Caddy 会与
        # 已有监听者抢端口导致 reload 失败。
        if self.staticGatewayPort is not None:
            if self.staticGatewayPort == self.managerPort:
                raise ValueError(
                    f"staticGatewayPort({self.staticGatewayPort}) 不能与管理页端口"
                    f"({self.managerPort}) 相同",
                )
            if self.portPool.start <= self.staticGatewayPort <= self.portPool.end:
                raise ValueError(
                    f"staticGatewayPort({self.staticGatewayPort}) 不能落在端口池 "
                    f"[{self.portPool.start}, {self.portPool.end}] 内",
                )
        # HTTPS 首版：TLS 端口互斥且不与管理口/入口口/端口池冲突（W01）
        tls_ports = {
            "gatewayTlsPort": self.gatewayTlsPort,
            "managerTlsPort": self.managerTlsPort,
        }
        occupied = {"managerPort": self.managerPort}
        if self.staticGatewayPort is not None:
            occupied["staticGatewayPort"] = self.staticGatewayPort
        for plain_name, plain_port in occupied.items():
            for tls_name, tls_port in tls_ports.items():
                if plain_port == tls_port:
                    raise ValueError(
                        f"{tls_name}({tls_port}) 不能与 {plain_name}({plain_port}) 相同",
                    )
        if self.gatewayTlsPort == self.managerTlsPort:
            raise ValueError(
                f"gatewayTlsPort 与 managerTlsPort 不能相同（{self.gatewayTlsPort}）",
            )
        for name, port in tls_ports.items():
            if self.portPool.start <= port <= self.portPool.end:
                raise ValueError(
                    f"{name}({port}) 不能落在端口池 "
                    f"[{self.portPool.start}, {self.portPool.end}] 内",
                )
        # http_share_port() 无论 gatewayTls 取值都会采用 gatewayPlainPort，
        # 因此 off 档同样必须校验与管理口/TLS 口/端口池互斥。
        if self.gatewayPlainPort is not None:
            plain = self.gatewayPlainPort
            # BUG-722：与 staticGatewayPort 同规格查全——撞 managerPort 时
            # Caddy 抢不到端口，落端口池则与实例直连冲突。
            if plain == self.managerPort:
                raise ValueError(
                    f"gatewayPlainPort({plain}) 不能与管理页端口({self.managerPort}) 相同",
                )
            if plain in tls_ports.values():
                raise ValueError(
                    f"gatewayPlainPort({plain}) 不能与 TLS 端口相同",
                )
            if self.portPool.start <= plain <= self.portPool.end:
                raise ValueError(
                    f"gatewayPlainPort({plain}) 不能落在端口池 "
                    f"[{self.portPool.start}, {self.portPool.end}] 内",
                )
        return self

    # ---- 加载 / 序列化 -----------------------------------------------------

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Config:
        try:
            return cls.model_validate(data)
        except ValueError as exc:
            raise ConfigError(f"配置校验失败：{exc}", raw=data) from exc

    @classmethod
    def from_file(cls, path: Path) -> Config:
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise ConfigError(f"配置文件 YAML 解析失败：{path}", path=str(path)) from exc
        except OSError as exc:
            raise ConfigError(f"配置文件读取失败：{path}", path=str(path)) from exc
        if not isinstance(raw, dict):
            raise ConfigError(
                f"配置文件顶层必须是映射/字典，得到 {type(raw).__name__}",
                path=str(path),
            )
        # 评审-组7：未知顶层键此前被静默忽略并回退默认值（拼写错误难发现）。
        # 保持向后兼容不 fail，但记录 warning 提示。
        known = set(cls.model_fields.keys())
        unknown = [k for k in raw if k not in known]
        if unknown:
            import logging

            logging.getLogger("local_webpage_access.config").warning(
                "配置文件含未知键（已忽略）：%s；已知键见 example_config_text",
                ", ".join(sorted(unknown)),
            )
        return cls.from_dict(raw)

    def to_yaml(self) -> str:
        # BUG-653：mode="json" 把 Path 等不可 YAML 表示的类型转成原生标量，
        # 避免 allowedSourceRoots 配置后 save/网关切换写回失败。
        data = self.model_dump(mode="json")
        # 旧工作区不凭空写入 visibility 段（避免旧工作区被误判为新模型）。
        if data.get("visibility") is None:
            data.pop("visibility", None)
        # BUG-1648：仅在被 builtin 暂停 TLS 时写入恢复标记，普通配置输出不变。
        if data.get("gatewayTlsSuspended") is None:
            data.pop("gatewayTlsSuspended", None)
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)

    def save(self, path: Path) -> None:
        """锁内原子保存配置（W05/H6）。

        写盘走 :func:`atomic_io.atomic_write_text`：同目录唯一临时文件先设私有
        权限、写入后 fsync 再替换并同步目录；配置可能含代理凭据，最终权限收紧为
        仅属主可读写。持锁入口可重入（见 :func:`config_edit.config_save_lock`）。
        """
        from local_webpage_access.atomic_io import atomic_write_text
        from local_webpage_access.config_edit import config_save_lock

        path.parent.mkdir(parents=True, exist_ok=True)
        with config_save_lock(path):
            atomic_write_text(path, self.to_yaml())


def tls_enabled(config: Config) -> bool:
    """HTTPS 首版交付（WBS W01/W07）：网关 TLS 是否生效。

    权威定义置于 config（避免 ports ↔ static_gateway 循环导入）——
    ``gatewayTls=internal`` 且网关为 caddy（支持矩阵 D3，Config 校验
    已拒绝 builtin+TLS 组合）。
    """
    return config.gatewayTls == "internal" and config.staticGateway == "caddy"


def http_share_port(config: Config) -> int | None:
    """新模型私网 HTTP 分享入口端口（唯一来源）。

    * 显式 ``gatewayPlainPort`` 优先（覆盖值）；
    * 未显式设置时复用 ``staticGatewayPort``；
    * 两者均为空/None 表示禁用 HTTP 分享入口。

    注意：旧模型（``visibility`` 缺失）的 ``staticGatewayPort`` 仍是全量明文
    别名入口，不由此函数推导逐实例分享授权。
    """
    if getattr(config, "gatewayPlainPort", None) is not None:
        return int(config.gatewayPlainPort)
    static_port = getattr(config, "staticGatewayPort", None)
    if static_port is None:
        return None
    return int(static_port)


def http_share_disabled(config: Config) -> bool:
    """新模型 HTTP 分享入口是否被显式/隐式禁用。"""
    return http_share_port(config) is None


def https_entry_port(config: Config) -> int | None:
    """对外 HTTPS 别名入口端口；TLS 未启用时返回旧明文入口端口。"""
    if tls_enabled(config):
        return int(config.gatewayTlsPort)
    return None if config.staticGatewayPort is None else int(config.staticGatewayPort)


def validate_new_workspace_config(config: Config) -> list[str]:
    """核对新工作区是否满足新装目标（端口、池、内部 HTTPS、仅本机管理、无私网授权）。

    返回问题列表；空列表表示通过。``init_workspace`` 在写入新模板后调用，
    测试可用同一函数断言新装契约。
    """
    errors: list[str] = []
    if config.managerPort != NEW_MANAGER_PORT:
        errors.append(f"managerPort 应为 {NEW_MANAGER_PORT}，实际 {config.managerPort}")
    if config.staticGateway not in ("caddy", "builtin"):
        errors.append(f"新装 staticGateway 应为 caddy（或显式 builtin 预览），实际 {config.staticGateway!r}")
    expected_tls = "off" if config.staticGateway == "builtin" else NEW_GATEWAY_TLS
    if config.gatewayTls != expected_tls:
        errors.append(f"gatewayTls 应为 {expected_tls}，实际 {config.gatewayTls!r}")
    if config.gatewayTlsPort != NEW_GATEWAY_TLS_PORT:
        errors.append(
            f"gatewayTlsPort 应为 {NEW_GATEWAY_TLS_PORT}，实际 {config.gatewayTlsPort}"
        )
    if config.managerTlsPort != NEW_MANAGER_TLS_PORT:
        errors.append(f"managerTlsPort 应为 {NEW_MANAGER_TLS_PORT}，实际 {config.managerTlsPort}")
    if config.staticGatewayPort != NEW_HTTP_SHARE_PORT:
        errors.append(
            f"staticGatewayPort 应为 {NEW_HTTP_SHARE_PORT}，实际 {config.staticGatewayPort}"
        )
    if config.gatewayPlainPort is not None:
        errors.append(f"新装不应预设 gatewayPlainPort，实际 {config.gatewayPlainPort}")
    if (
        config.portPool.start != NEW_PORT_POOL_START
        or config.portPool.end != NEW_PORT_POOL_END
    ):
        errors.append(
            f"portPool 应为 {NEW_PORT_POOL_START}~{NEW_PORT_POOL_END}，"
            f"实际 {config.portPool.start}~{config.portPool.end}"
        )
    if len(config.portPool) != NEW_PORT_POOL_SIZE:
        errors.append(f"portPool 候选数应为 {NEW_PORT_POOL_SIZE}，实际 {len(config.portPool)}")
    if config.managerHost != "127.0.0.1":
        errors.append(f"managerHost 应为 127.0.0.1，实际 {config.managerHost!r}")
    if config.instanceBindHost != "127.0.0.1":
        errors.append(f"instanceBindHost 应为 127.0.0.1，实际 {config.instanceBindHost!r}")
    visibility = config.visibility
    if visibility is None:
        errors.append("缺少 visibility 段")
    else:
        if getattr(visibility.management, "scope", None) != "local":
            errors.append("新装管理范围应仅本机（local）")
        private = list(getattr(visibility.applicationDefault, "private", []) or [])
        if private:
            errors.append(f"新装不应预设私网授权，实际 {private}")
        shares = getattr(visibility.applicationDefault, "httpShareScopes", None)
        if shares not in (None, []):
            errors.append(f"新装不应预设 HTTP 分享授权，实际 {shares}")
    return errors


def default_config() -> Config:
    """返回默认配置实例。"""
    return Config()


# IMP-067（067.d）：旧值兼容提示每进程只发一次。
_LEGACY_GATEWAY_WARNED = False


def load_config(workspace: Workspace) -> Config:
    """从工作区加载配置；配置文件不存在时返回默认配置。

    IMP-067（067.b）：旧 ``local-web.yml`` 的 ``staticGateway: nginx`` 是无效
    存量值（nginx 从未实现）——在严格校验**前**映射为 builtin 继续加载，
    保证新版 CLI/update 能先启动；单进程只警告一次，且**不在加载阶段改写
    文件**——持久迁移由 ``lwa update`` 的配置迁移阶段负责（备份后原子写回
    builtin）。其它非法值仍 fail-closed。
    """
    global _LEGACY_GATEWAY_WARNED
    path = workspace.config_path
    if not path.is_file():
        return default_config()
    import re

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"配置文件读取失败：{path}", path=str(path)) from exc
    if re.search(r"(?m)^staticGateway:\s*[\"']?nginx[\"']?\s*(#.*)?$", raw_text):
        patched = re.sub(
            r"(?m)^(staticGateway:\s*)[\"']?nginx[\"']?",
            r"\1builtin",
            raw_text,
            count=1,
        )
        try:
            parsed = yaml.safe_load(patched) or {}
        except yaml.YAMLError:
            parsed = None
        if isinstance(parsed, dict):
            cfg = Config.from_dict(parsed)
            if not _LEGACY_GATEWAY_WARNED:
                _LEGACY_GATEWAY_WARNED = True
                import logging

                logging.getLogger("local_webpage_access.config").warning(
                    "配置 staticGateway=nginx 为历史无效值（nginx 从未实现），"
                    "本次按 builtin 兼容运行；`lwa update` 会把它持久迁移为 builtin。"
                    "如需路径别名请改为 caddy。"
                )
            return cfg
    return Config.from_file(path)


def example_config_text(*, static_gateway: str | None = None) -> str:
    """返回用于写入 ``local-web.yml`` 的示例文本（带注释）。

    ``static_gateway`` 若给出，则覆盖示例中的 ``staticGateway`` 行（IMP-032）。
    """
    text = CONFIG_EXAMPLE
    if static_gateway is not None:
        import re

        text = re.sub(
            r"(?m)^staticGateway:\s*\S+",
            f"staticGateway: {static_gateway}",
            text,
            count=1,
        )
    return text


_NEW_VISIBILITY_YAML = """\

# 可见范围策略（新模型：管理面与实例默认仅本机回环；公网须逐实例显式授权）
visibility:
  version: 1
  management:
    scope: local
  applicationDefault:
    private: []
  outlet:
    enabled: false
"""


def new_workspace_config_text(*, static_gateway: str | None = None) -> str:
    """新建工作区配置：显式写入新装端口目标、内部 HTTPS 与只读本机策略。

    读取层 ``Config``/``PortPool`` 的历史缺省（8080/8443/9443/18000~19999/TLS off）
    保持不变；本函数只在**新装**时显式生成目标值，保证存量升级不漂移：

    * 管理后端 17800、HTTPS 网页 17843、HTTP 分享 17880、管理 HTTPS 17943；
    * 端口池 18000~18999（1000 个候选）；
    * Caddy 新装写 ``gatewayTls: internal``，显式 builtin 预览模板写 ``off``；
    * 管理/实例监听仅回环，无新增私网或 HTTP 分享授权。
    """
    import re

    text = example_config_text(static_gateway=static_gateway)
    tls_mode = "off" if (static_gateway or "").strip().lower() == "builtin" else NEW_GATEWAY_TLS

    def _sub(pattern: str, replacement: str, source: str) -> str:
        updated, count = re.subn(pattern, replacement, source, count=1, flags=re.MULTILINE)
        return updated if count else source

    text = _sub(r"^managerPort:\s*\S+", f"managerPort: {NEW_MANAGER_PORT}", text)
    text = _sub(r"^managerHost:\s*\S+", "managerHost: 127.0.0.1", text)
    text = _sub(
        r"^portPool:\n\s+start:\s*\d+\n\s+end:\s*\d+",
        f"portPool:\n  start: {NEW_PORT_POOL_START}\n  end: {NEW_PORT_POOL_END}",
        text,
    )
    text = _sub(
        r"^staticGatewayPort:\s*\S+",
        f"staticGatewayPort: {NEW_HTTP_SHARE_PORT}",
        text,
    )
    text = _sub(r"^gatewayTls:\s*\S+", f"gatewayTls: {tls_mode}", text)
    text = _sub(
        r"^gatewayTlsPort:\s*\d+",
        f"gatewayTlsPort: {NEW_GATEWAY_TLS_PORT}",
        text,
    )
    text = _sub(
        r"^managerTlsPort:\s*\d+",
        f"managerTlsPort: {NEW_MANAGER_TLS_PORT}",
        text,
    )
    text = _sub(
        r"^instanceBindHost:\s*\S+",
        "instanceBindHost: 127.0.0.1",
        text,
    )
    if "\nvisibility:" not in text:
        if not text.endswith("\n"):
            text += "\n"
        text += _NEW_VISIBILITY_YAML
    return text


CONFIG_EXAMPLE = """\
# Local Webpage Access 配置文件
# 由 lwa init 生成。字段含义见 docs/runtime-workspace.md。

# 管理页监听端口（不应落在端口池范围内）
managerPort: 17800
managerHost: 0.0.0.0

# 是否在 lwa init 后自动后台启动管理页（false 时需手动 lwa manager on）
managerEnabled: true

# 管理页 API token 自动轮换周期（小时），默认 168h=7 天（IMP-046）
# 到期后 manager 后台线程自动换新 token；旧 token 立即失效。
# 本机 loopback 访问免 token，不受影响。
managerTokenRotateHours: 168

# 实例端口池
portPool:
  start: 18000
  end: 19999

# 静态网关实现：caddy | builtin（nginx 为历史无效值，加载时自动按 builtin 兼容）
staticGateway: caddy

# 路径别名统一入口端口（IMP-006）。仅当存在已启用的 --path-alias 时，Caddy
# 才在此端口监听并按 /<alias>/ 反向代理到各实例 hostPort。设为 null 关闭别名入口。
staticGatewayPort: 8080

# HTTPS 传输加密（仅 staticGateway=caddy 支持；详见 docs/https.md）。
# off：现状——全部明文 HTTP。
# internal：Caddy 内嵌 CA 自动签发——别名入口与管理面走 HTTPS，manager 收敛为
#   仅回环监听（managerHost 被强制 127.0.0.1），根证书用 `lwa ca export` 导出
#   并在客户端安装信任；未安装根证书的浏览器会得到证书告警（不要点穿告警）。
gatewayTls: off
gatewayTlsPort: 8443      # HTTPS 别名入口端口
managerTlsPort: 9443      # 管理面独立 HTTPS origin 端口（https://<LAN-IP>:9443/）
# TLS 开启后的明文入口端口：默认 null=关闭（推荐）。保留明文不是安全边界。
# gatewayPlainPort: 8080
# 实例直连绑定地址：0.0.0.0（默认，LAN 可直连 hostPort）/ 127.0.0.1（收敛——
# LAN 仅剩网关入口，Docker 发布与 builtin/Caddy 站点同步绑定回环；
# 仅支持这两个值，IPv6 回环暂不支持——别名反代/探活固定走 IPv4 回环）
instanceBindHost: 0.0.0.0

# 构建并发数（小主机建议保持 1）
buildConcurrency: 1

# 宿主前端/Node 构建单步超时（秒）。excalidraw 级 monorepo 首次 install
# 在 registry 抖动时 600s 不够，默认与容器构建对齐为 1800
hostBuildTimeout: 1800

# 宿主 Node 不在项目 engines.node 范围时：默认阻断宿主构建并提示兼容版本；
# 设为 true 是显式选择受控忽略 engines（仅 yarn 1 / pnpm 可控），风险自担
# nodeEnginesIgnore: false

# 备选 Node 可执行文件绝对路径（DEV-171）。默认 Node 与项目 engines.node
# 失配时按项目选择最高兼容版本，并只修改该项目构建环境的 PATH；
# 不修改系统默认 Node。无匹配时仍按上述阻断/显式忽略规则处理。
# 候选文件名必须为 node，确保父目录前置后实际执行该文件。
# nodeFallbackPaths:
#   - /usr/local/opt/node@22/bin/node
#   - /opt/homebrew/opt/node@20/bin/node

# 容器镜像构建超时（秒）。慢网络宿主或 HedgeDoc 级大依赖项目默认 1800s
# 不够时可调高（配合 buildMirrors.apkMirror 加速 alpine apk 层）
# buildTimeout: 1800

# 镜像版本留档（S3-01）：每个实例保留最近 N 个成功构建的镜像与生成物快照，
# 供 `lwa versions` / `lwa rollback` 使用；部署成功后自动 GC 超出版本
# （正在使用的镜像与上一个可用版本永不删除）
imageRetention: 3

# daemon 自愈（S3-01）：最近一次操作失败且容器缺失时，优先拉回上一可用镜像
# 版本（false 则按当前源码重建）
selfHealPreferLastGood: true

# 容器默认资源限制
defaultResourceLimits:
  memory: 512m
  cpus: "0.75"

# 静态站点访问频率限制（IMP-005，内网防护；默认关闭）
# 仅在 Caddy 含 http.handlers.rate_limit 模块时生效；builtin 模式不支持。
staticRateLimit:
  enabled: false
  rps: 3        # 每客户端每秒平均请求数
  burst: 6      # 令牌桶容量（瞬时突发上限）

# 构建代理。enabled: true 且 url 非空时，下一次镜像构建的容器内安装命令与
# 宿主机前端安装走该代理。已运行的应用不使用它。指向宿主机回环（127.0.0.1 等）
# 的地址在容器内自动改用 host.docker.internal，代理须允许宿主机网络连入
# （如开启「允许局域网连接」）。基础镜像拉取由 Docker daemon 执行，不走该代理，
# 需要时请在 daemon/Docker Desktop 配置代理或 registry-mirrors。
#
# network: 构建网络。留空为 Docker 默认桥接；原生 Linux Docker 上代理只监听宿主
# 127.0.0.1 时，桥接网络（含 host-gateway）访问不到它，可设为 host，让构建容器
# 共享宿主网络（compose build.network: host）。Docker Desktop 无需此项。
buildProxy:
  enabled: false
  url: ""
  network: ""

# 容器构建镜像源（BUG-200）：默认启用国内源；海外可设 enabled: false
# issue #18：pip 默认阿里 → 官方 → 腾讯，每源 retries 3；pipFallbacks: [] 关闭切源
buildMirrors:
  enabled: true
  preset: china
  # pip: https://mirrors.aliyun.com/pypi/simple/
  # pipFallbacks:
  #   - https://pypi.org/simple
  #   - https://mirrors.cloud.tencent.com/pypi/simple/
  # pipRetries: 3
  # pipTimeout: 60
  # npm: https://registry.npmmirror.com
  # nodeDistBase: https://mirrors.aliyun.com/nodejs-release
  # aptMirror: mirrors.aliyun.com
  # aptFallbacks:
  #   - mirrors.tuna.tsinghua.edu.cn
  #   - deb.debian.org
  # aptRetries: 2
  # aptTimeout: 30
  # aptBudget: 0   # 每个 apt 源候选的总时间预算（秒），超时即切下一个源；0 = 不限

# 局域网 IP 获取策略：auto（自动探测）| manual（手动指定）
lanIpStrategy: auto
manualLanIp: null

# 日志级别
logLevel: INFO
"""


__all__ = [
    "BuildMirrors",
    "BuildProxy",
    "Config",
    "HOST_GATEWAY_NAME",
    "PortPool",
    "ResourceLimits",
    "StaticRateLimit",
    "default_config",
    "load_config",
    "example_config_text",
    "new_workspace_config_text",
    "CONFIG_EXAMPLE",
    "MANAGER_PORT_DEFAULT",
    "PORT_POOL_START_DEFAULT",
    "PORT_POOL_END_DEFAULT",
    "STATIC_GATEWAY_PORT_DEFAULT",
    "GATEWAY_TLS_DEFAULT",
    "GATEWAY_TLS_PORT_DEFAULT",
    "MANAGER_TLS_PORT_DEFAULT",
    "NEW_MANAGER_PORT",
    "NEW_GATEWAY_TLS_PORT",
    "NEW_HTTP_SHARE_PORT",
    "NEW_MANAGER_TLS_PORT",
    "NEW_PORT_POOL_START",
    "NEW_PORT_POOL_END",
    "NEW_PORT_POOL_SIZE",
    "NEW_GATEWAY_TLS",
    "tls_enabled",
    "http_share_port",
    "http_share_disabled",
    "https_entry_port",
    "validate_new_workspace_config",
]
