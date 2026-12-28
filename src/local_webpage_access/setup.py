"""``lwa setup`` 宿主机环境检测与安装指引。

在 ``lwa init`` 之前即可运行：检测 Python / lwa 包 / Docker / Compose / Caddy / Node，
按当前操作系统输出安装说明，并可生成参考安装脚本（不自动执行）。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import Any

from local_webpage_access import PRODUCT_NAME, __version__
from local_webpage_access.config import Config
from local_webpage_access.doctor import (
    STATUS_FAIL,
    STATUS_OK,
    STATUS_WARN,
    SubprocessRunner,
    _default_runner,
    check_caddy,
    check_docker,
    check_docker_compose,
    check_python_packages,
    check_python_version,
)
from local_webpage_access.platform_support import detect_distro_identity
from local_webpage_access.python_bootstrap import (
    distro_default_python,
    distro_label,
    distro_meets_requirement,
    package_manager_commands,
    python_install_hint,
)
from local_webpage_access.version_requirements import (
    MIN_CADDY_VERSION,
    RECOMMENDED_CADDY_VERSION,
    MIN_COMPOSE_VERSION,
    MIN_DOCKER_VERSION,
    MIN_FASTAPI_VERSION,
    MIN_NODE_VERSION,
    MIN_UVICORN_VERSION,
    RECOMMENDED_COMPOSE_VERSION,
    version_ge,
)

# ---- 数据结构 ---------------------------------------------------------------


@dataclass
class SetupItem:
    """单项环境组件的检测结果与安装指引。"""

    name: str
    status: str  # ok / warn / fail / skip
    message: str
    required: str
    install_hint: str
    optional: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "required": self.required,
            "install_hint": self.install_hint,
            "optional": self.optional,
        }


@dataclass
class SetupReport:
    """完整环境搭建报告。"""

    platform: str
    items: list[SetupItem] = field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.has_failures

    @property
    def has_failures(self) -> bool:
        return any(i.status == STATUS_FAIL for i in self.items if not i.optional)


# ---- 平台识别 ---------------------------------------------------------------

# 平台识别集中在 :mod:`platform_detect`（IMP-030 增补 ``wsl``），此处再导出以保持
# 向后兼容——``tests/test_setup.py`` 仍按 ``setup.detect_platform`` 做 monkeypatch，
# 且模块内多处直接调用 ``detect_platform()``（解析为模块全局名，monkeypatch 生效）。
from local_webpage_access.platform_detect import detect_platform  # noqa: E402


def _hint_platform(plat: str | None = None) -> str:
    """安装指引用的平台：WSL 复用 Linux 指引。"""
    p = plat or detect_platform()
    return "linux" if p == "wsl" else p


# ---- 检测项 -----------------------------------------------------------------


def _check_lwa_package() -> SetupItem:
    return SetupItem(
        name="lwa",
        status=STATUS_OK,
        message=f"{PRODUCT_NAME} (lwa) {__version__} 已安装",
        required="pip install -e .",
        install_hint=("在项目根目录执行：`pip install -e .`（开发）或 `pip install .`（安装）"),
    )


def _check_node(runner: SubprocessRunner, plat: str | None = None) -> SetupItem:
    """Node.js 用于前端 SPA 构建；纯静态/容器后端可不装。"""
    node_hint_plat = _hint_platform(plat)
    if shutil.which("node") is None:
        return SetupItem(
            name="nodejs",
            status=STATUS_WARN,
            message="未检测到 node 命令",
            required=f"Node.js ≥ {MIN_NODE_VERSION}",
            install_hint=_node_install_hint(node_hint_plat),
            optional=True,
        )
    result = runner(["node", "--version"])
    version = (result.stdout or result.stderr or "").strip()
    if result.returncode != 0 or not version_ge(version, MIN_NODE_VERSION):
        return SetupItem(
            name="nodejs",
            status=STATUS_WARN,
            message=f"Node.js {version or '?'} 低于推荐版本 ≥ {MIN_NODE_VERSION}",
            required=f"Node.js ≥ {MIN_NODE_VERSION}",
            install_hint=_node_install_hint(node_hint_plat),
            optional=True,
        )
    return SetupItem(
        name="nodejs",
        status=STATUS_OK,
        message=f"Node.js {version}（≥ {MIN_NODE_VERSION}）",
        required=f"Node.js ≥ {MIN_NODE_VERSION}",
        install_hint="已满足；前端 SPA 构建需要 npm/pnpm/yarn",
        optional=True,
    )


def _from_doctor_check(
    check,
    *,
    name: str,
    required: str,
    install_hint: str,
    optional: bool = False,
    **kwargs,
) -> SetupItem:
    result = check(**kwargs) if kwargs else check()
    return SetupItem(
        name=name,
        status=result.status,
        message=result.message,
        required=required,
        install_hint=result.suggestion or install_hint,
        optional=optional,
    )


def run_setup(
    *,
    static_gateway: str = "caddy",
    runner: SubprocessRunner = _default_runner,
    distro: tuple[str | None, str | None] | None = None,
) -> SetupReport:
    """检测宿主机环境并生成安装指引（不需要已初始化工作区）。

    ``distro`` 是 ``(ID, VERSION_ID)``；省略时读宿主 ``/etc/os-release``。
    该信息只用于让 Python 安装指引贴合发行版（IMP-068）——Ubuntu 22.04 没有
    ``python3.13`` 包，不能给 ``apt install python3.13``。
    """
    plat = detect_platform()
    hint_plat = _hint_platform(plat)  # WSL 复用 Linux 安装指引
    distro_id = distro if distro is not None else detect_distro_identity()
    config = Config(staticGateway=static_gateway)
    items: list[SetupItem] = [
        _from_doctor_check(
            check_python_version,
            name="python",
            required="Python ≥ 3.13",
            install_hint=_python_install_hint(hint_plat, distro_id),
            plat=hint_plat,
            distro=distro_id,
        ),
        _check_lwa_package(),
        _from_doctor_check(
            check_python_packages,
            name="python_packages",
            required=(f"fastapi ≥ {MIN_FASTAPI_VERSION}，uvicorn ≥ {MIN_UVICORN_VERSION}"),
            install_hint=(
                f"pip install -U 'fastapi>={MIN_FASTAPI_VERSION}' "
                f"'uvicorn>={MIN_UVICORN_VERSION}' 或 pip install -e ."
            ),
        ),
        _from_doctor_check(
            check_docker,
            name="docker",
            required=f"Docker ≥ {MIN_DOCKER_VERSION}",
            install_hint=_docker_install_hint(hint_plat),
            runner=runner,
        ),
        _from_doctor_check(
            check_docker_compose,
            name="docker_compose",
            required=(
                f"Docker Compose ≥ {MIN_COMPOSE_VERSION}（推荐 ≥ {RECOMMENDED_COMPOSE_VERSION}）"
            ),
            install_hint=_compose_install_hint(hint_plat),
            runner=runner,
        ),
        _from_doctor_check(
            check_caddy,
            name="caddy",
            required=(
                f"Caddy ≥ {MIN_CADDY_VERSION}（建议安全版本 ≥ {RECOMMENDED_CADDY_VERSION}；"
                "缺失时降级 builtin）"
            ),
            install_hint=_caddy_install_hint(hint_plat),
            optional=static_gateway != "caddy",
            config=config,
            runner=runner,
        ),
        _check_node(runner, hint_plat),
    ]
    return SetupReport(platform=plat, items=items)


# ---- 安装指引文案 -----------------------------------------------------------
# 发行版分流统一放在 python_bootstrap（BUG-1037：Ubuntu 24.04 只带 3.12，
# 仓库里没有 python3.13）。这里保留一个薄封装，供 setup 与既有测试使用。


def _python_install_hint(
    plat: str, distro: tuple[str | None, str | None] | None = None
) -> str:
    return python_install_hint(plat, distro)


def _docker_install_hint(plat: str) -> str:
    try:
        from local_webpage_access.host_bootstrap import resolve_install_script

        script = resolve_install_script("docker", plat)
        builtin = f"内置脚本：`bash {script}`（默认阿里云源；或 `lwa setup --full`）"
    except FileNotFoundError:
        builtin = "内置安装脚本不可用时见下方官方文档"
    if plat == "macos":
        return (
            f"{builtin}；或 Docker Desktop："
            "https://docs.docker.com/desktop/setup/install/mac-install/"
        )
    if plat == "linux":
        return (
            f"{builtin}；或官方文档："
            "https://docs.docker.com/engine/install/ubuntu/ "
            "https://docs.docker.com/engine/install/debian/ "
            "https://docs.docker.com/engine/install/fedora/"
        )
    if plat == "windows":
        return (
            "Windows 原生不受支持；请在 WSL2 的 Ubuntu/Debian 中安装 Docker Engine "
            "（或 Docker Desktop WSL integration），勿在 Windows 原生进程中运行 lwa"
        )
    return f"安装 Docker ≥ {MIN_DOCKER_VERSION} 并启动 dockerd"


def _compose_install_hint(plat: str) -> str:
    return (
        f"需要 Docker Compose 插件（`docker compose`），版本 ≥ {MIN_COMPOSE_VERSION}，"
        f"推荐 ≥ {RECOMMENDED_COMPOSE_VERSION}。"
        f"{_docker_install_hint(plat)}（Desktop 通常已捆绑；随 Docker 内置脚本一并安装）"
    )


def _caddy_install_hint(plat: str) -> str:
    try:
        from local_webpage_access.host_bootstrap import resolve_install_script

        script = resolve_install_script("caddy", plat)
        builtin = f"内置脚本：`bash {script}`（或 `lwa setup --full`）"
    except FileNotFoundError:
        builtin = "内置 Caddy 安装脚本不可用"
    if plat == "macos":
        return (
            f"{builtin}；或 `brew install caddy`"
            f"（需 ≥ {MIN_CADDY_VERSION}，建议 ≥ {RECOMMENDED_CADDY_VERSION}）"
        )
    if plat == "linux":
        return (
            f"{builtin}；或官方包管理器源："
            "https://caddyserver.com/docs/install#debian-ubuntu-raspbian "
            "（Debian/Ubuntu 用 apt；Fedora 用 dnf）"
            f"（需 ≥ {MIN_CADDY_VERSION}，建议 ≥ {RECOMMENDED_CADDY_VERSION}）"
        )
    if plat == "windows":
        return (
            "Windows 原生不受支持；请在 WSL2 内安装 Caddy"
            f"（需 ≥ {MIN_CADDY_VERSION}，建议 ≥ {RECOMMENDED_CADDY_VERSION}）"
        )
    return (
        f"安装 Caddy ≥ {MIN_CADDY_VERSION}（建议 ≥ {RECOMMENDED_CADDY_VERSION}）；"
        "或将 local-web.yml 的 staticGateway 设为 builtin"
    )


def _node_install_hint(plat: str) -> str:
    if plat == "macos":
        return f"推荐：`brew install node@24` 或 fnm/nvm 安装 Node ≥ {MIN_NODE_VERSION}"
    if plat == "linux":
        return f"推荐：NodeSource / fnm / nvm 安装 Node ≥ {MIN_NODE_VERSION}"
    if plat == "windows":
        return f"Windows 原生不受支持；请在 WSL2 内安装 Node ≥ {MIN_NODE_VERSION}"
    return f"安装 Node.js ≥ {MIN_NODE_VERSION}（仅前端 SPA 构建需要）"


# ---- 输出格式化 -------------------------------------------------------------


def format_setup_report(report: SetupReport) -> str:
    lines: list[str] = []
    lines.append(f"── 宿主机环境检测（{report.platform}）──")
    for item in report.items:
        tag = item.status.upper()
        opt = "（可选）" if item.optional else ""
        lines.append(f"  [{tag:4}] {item.name}{opt}: {item.message}")
        lines.append(f"           要求：{item.required}")
        if item.status != STATUS_OK:
            lines.append(f"           安装：{item.install_hint}")
    lines.append("")
    if report.ready:
        lines.append("下一步：")
        lines.append("  1. lwa init          # 初始化工作区")
        lines.append("  2. lwa doctor        # 复核环境（含端口池/registry，需工作区）")
        lines.append("  3. lwa import ...    # 导入 zip 并启动")
    else:
        lines.append("请先按上方「安装」指引补齐必需组件，然后执行：")
        lines.append("  lwa setup            # 重新检测")
        lines.append("  lwa setup --script   # 查看内置 Docker/Caddy 安装脚本路径")
        lines.append("  lwa setup --full     # 检查并安装 Caddy + Docker + Compose")
    lines.append("")
    lines.append(
        "提示：`lwa setup` 检测宿主机工具；`lwa init` 初始化工作区；"
        "`lwa doctor` 在工作区就绪后做完整诊断。"
    )
    return "\n".join(lines)


# ---- 参考安装脚本 -----------------------------------------------------------


def render_setup_script(
    plat: str | None = None,
    distro: tuple[str | None, str | None] | None = None,
) -> str:
    """生成当前平台的参考安装脚本（注释为主，需人工审阅后执行）。

    ``distro`` 缺省读宿主 ``/etc/os-release``，让 Linux 脚本按发行版给出
    真正可执行的那条路（IMP-068）。
    """
    plat = _hint_platform(plat)
    if plat == "macos":
        return _SCRIPT_MACOS
    if plat == "linux":
        resolved = distro if distro is not None else detect_distro_identity()
        return _linux_script(resolved)
    if plat == "windows":
        return _SCRIPT_WINDOWS
    return _SCRIPT_GENERIC


_SCRIPT_MACOS = """\
#!/usr/bin/env bash
# lwa 宿主机环境参考安装脚本（macOS）—— 请审阅后逐段执行，不保证覆盖所有环境。
set -euo pipefail

echo "==> Python 3.13+"
# 只看有没有 python3 不够：装了 Xcode Command Line Tools 的 Mac 自带 /usr/bin/python3（通常 3.9）。
# 这里按版本判断；Homebrew 的 python@3.13 是版本化 formula，装完不一定接管 python3，
# 因此再用它的绝对路径兜底。
py_ok() { "$1" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 13) else 1)' 2>/dev/null; }
PY=python3
if ! py_ok "$PY"; then
  brew install python@3.13
  if py_ok python3; then
    PY=python3
  else
    PY="$(brew --prefix python@3.13)/bin/python3.13"
  fi
fi

echo "==> 安装 lwa（在项目根目录执行）"
# 先建 venv，再用 venv 内的绝对入口安装：新 shell 里没有全局 lwa/pip 也能跑。
"$PY" -m venv .venv
.venv/bin/python -m pip --version
.venv/bin/python -m pip install -e .

echo "==> Docker Desktop（含 Compose 插件，Docker 需 ≥ 29.0.0；Compose 最低 ≥ 2.40.2，推荐 ≥ 5.2.0）"
if ! command -v docker &>/dev/null; then
  brew install --cask docker
  echo "请启动 Docker Desktop 应用"
fi

echo "==> Caddy（推荐；缺失时 staticGateway=caddy 会降级 builtin，Caddy 模式需 ≥ 2.10.0）"
if ! command -v caddy &>/dev/null; then
  brew install caddy
fi

echo "==> Node.js（前端 SPA 构建需要，推荐 ≥ 24）"
if ! command -v node &>/dev/null; then
  brew install node@24
  # node@24 是 keg-only：Homebrew 不会把 node 链接进 PATH，需显式加入。
  export PATH="$(brew --prefix node@24)/bin:$PATH"
  echo "node@24 未加入全局 PATH；新 shell 请把它加入 PATH，或执行 brew link --overwrite node@24"
fi

echo "==> 验证"
.venv/bin/python --version
.venv/bin/python -m pip --version
docker version || true
docker compose version --short || true
caddy version || true
node --version || true
.venv/bin/lwa setup
"""

def _linux_script(distro: tuple[str | None, str | None] | None = None) -> str:
    """Linux 参考安装脚本：Python 段按发行版分流，其余段落共用。

    三个分支都必须先建好 ``.venv``，后面的安装与验证才用得上
    ``.venv/bin/*``（BUG-1039）；包名一律与具体小版本无关（BUG-1041）。
    """
    label = distro_label(distro)
    default_py = distro_default_python(distro)
    meets = distro_meets_requirement(distro)
    if meets:
        python_block = f"""\
echo "==> Python 3.13+"
# {label} 自带的 python3 已是 {default_py}（≥ 3.13），不需要另装 Python。
# 包名只用与版本无关的元包，发行版换主版本时这条命令依然成立（BUG-1041）：
#   {package_manager_commands(distro).strip("`")}
#
# 想固定到 3.13 也可改用 uv：uv venv --seed --python 3.13 .venv
#
# 建 venv（用系统自带的 python3；标准库 venv 自带 pip）：
#   python3 -V                            # 确认 ≥ 3.13
#   python3 -m venv .venv
#   .venv/bin/python --version
#   .venv/bin/python -m pip --version
"""
    elif meets is None:
        python_block = f"""\
echo "==> Python 3.13+（未能确认本发行版自带的 python3 版本）"
# 读不到 /etc/os-release 或发行版未知，先确认自带解释器的版本：
#   python3 -V
# 已是 3.13+ 就直接用它建 venv；缺少 venv/pip 支持时：
#   {package_manager_commands(distro).strip("`")}
#   python3 -m venv .venv
#   .venv/bin/python -m pip --version
# 低于 3.13 就走 uv 管理独立 CPython（Astral 官方 installer，先审阅再执行）：
#   下载审阅：curl -LsSf https://astral.sh/uv/install.sh -o /tmp/uv-install.sh && less /tmp/uv-install.sh
#   确认后再执行：sh /tmp/uv-install.sh
#   installer 默认装到 ~/.local/bin；当前 shell 找不到 uv 时先执行：
#     source "$HOME/.local/bin/env"      # 或直接用 ~/.local/bin/uv
#
#   uv python install 3.13
#   uv venv --seed --python 3.13 .venv   # --python 钉版本：宿主 .python-version / 更新解释器会抢走选择
#                                         # --seed 必带：venv 里没有 pip 时 lwa update 会断链
#   .venv/bin/python -m pip --version
#   .venv/bin/python -m pip install -e .
"""
    else:
        builtin_note = f"（自带 Python {default_py}）" if default_py else ""
        python_block = f"""\
echo "==> Python 3.13+（本发行版自带的 python3 低于 3.13）"
# {label}{builtin_note}的仓库装不到 Python 3.13，不要照抄旧文档里的 apt / dnf 命令。
# 用 uv 管理独立 CPython（Astral 官方 installer，先审阅再执行）：
#   下载审阅：curl -LsSf https://astral.sh/uv/install.sh -o /tmp/uv-install.sh && less /tmp/uv-install.sh
#   确认后再执行：sh /tmp/uv-install.sh
#   installer 默认装到 ~/.local/bin；当前 shell 找不到 uv 时先执行：
#     source "$HOME/.local/bin/env"      # 或直接用 ~/.local/bin/uv
#
#   uv python install 3.13
#   uv venv --seed --python 3.13 .venv   # --python 钉版本：宿主 .python-version / 更新解释器会抢走选择
#                                         # --seed 必带：venv 里没有 pip 时 lwa update 会断链
#   .venv/bin/python -m pip --version
#   .venv/bin/python -m pip install -e .
"""
    tail = """\
echo "==> 安装 lwa（在项目根目录执行）"
# 使用 venv 内的绝对入口，不依赖 shell 是否已刷新 PATH：
#   .venv/bin/python -m pip install -e .
#   .venv/bin/lwa version

echo "==> Docker Engine + Compose 插件"
# 官方文档：https://docs.docker.com/engine/install/
# 示例：sudo apt install docker-ce docker-ce-cli containerd.io docker-compose-plugin
# 示例（Fedora）：sudo dnf install docker-ce docker-ce-cli containerd.io docker-compose-plugin
# sudo usermod -aG docker "$USER" && newgrp docker

echo "==> Caddy（推荐；缺失时 staticGateway=caddy 会降级 builtin，Caddy 模式需 ≥ 2.10.0）"
# 官方文档：https://caddyserver.com/docs/install#debian-ubuntu-raspbian
# Fedora：sudo dnf install caddy

echo "==> Node.js（前端 SPA 构建需要，推荐 ≥ 24）"
# 示例：fnm / nvm / NodeSource

echo "==> 验证"
# 创建 venv 与安装 lwa 属于上面的参考步骤（含需要人工确认的 uv / sudo 命令），
# 本脚本不代为执行。未完成时给出明确提示，而不是抛 "No such file or directory"。
if [ ! -x .venv/bin/python ]; then
  echo "未找到 .venv/bin/python：请先按上面的 Python 段创建 venv。" >&2
  exit 1
fi
.venv/bin/python --version
.venv/bin/python -m pip --version
docker version || true
docker compose version --short || true
caddy version || true
node --version || true
if [ -x .venv/bin/lwa ]; then
  .venv/bin/lwa setup
else
  echo "未找到 .venv/bin/lwa：请先执行 .venv/bin/python -m pip install -e ." >&2
  exit 1
fi
"""
    header = (
        "#!/usr/bin/env bash\n"
        f"# lwa 宿主机环境参考安装脚本（{label}）—— 请审阅后逐段执行；"
        "需要 sudo 的段落已标注。\n"
        "set -euo pipefail\n\n"
    )
    return header + python_block + "\n" + tail



_SCRIPT_WINDOWS = """# lwa 不支持 Windows 原生进程。
# 请在 WSL2 中安装 Ubuntu 22.04+ 或 Debian 12+，启用 systemd 后：
#   wsl --install -d Ubuntu-24.04
#   （在 WSL 内先建 Python 3.13 venv；Ubuntu 24.04 自带 3.12，裸 pip 也会被 PEP 668 拒绝）
#   uv python install 3.13 && uv venv --seed --python 3.13 .venv
#   .venv/bin/python -m pip install -e . && .venv/bin/lwa init --full
# Windows 仅作为 WSL2 宿主；详见 docs/faq.md / docs/known-limitations.md
"""

_SCRIPT_GENERIC = """\
# lwa 宿主机环境参考安装脚本（通用）
# 请根据操作系统查阅：
#   lwa setup          # 检测并查看安装指引
#   docs/faq.md        # 排障文档
# 组件要求：Python 3.13+、Docker ≥ 29.0.0、Compose ≥ 2.40.2（推荐 ≥ 5.2.0）、Caddy ≥ 2.10.0（可选）、Node ≥ 24.22.1（前端构建）
"""


__all__ = [
    "SetupItem",
    "SetupReport",
    "detect_platform",
    "format_setup_report",
    "render_setup_script",
    "run_setup",
]
