"""发行版感知的 Python 3.13+ 引导文案（IMP-068）。

LWA 要求 Python ≥ 3.13，而各发行版自带的 ``python3`` 主版本差异很大，仓库里
能不能直接装到某个小版本的包也不一样。给错一条 ``apt install python3.13``
就会把用户带进死路：

* BUG-1037：Ubuntu 24.04（noble）只带 3.12。
* BUG-1041：Ubuntu 26.04（resolute）带的是 3.14，仓库里根本没有 ``python3.13``。

所以这里不再用「从某个版本起就有 3.13」外推，而是维护一张「发行版 → 自带
python3 主版本」的表，并遵循一条硬规则：**指引里出现的包名永远与具体小版本
无关**（用 ``python3-venv`` / ``python3-pip`` 这类元包，或直接 ``python3 -m
venv``）。这样即使某张表项过期，最坏也只是措辞偏旧，不会给出装不上的命令。

本模块只做「根据 (ID, VERSION_ID) 决定建议文案」，不读宿主、不做探测，
因此可以被 setup 与 doctor 共用，也方便直接单测。
"""

from __future__ import annotations

from typing import Final

MIN_PYTHON: Final[tuple[int, int]] = (3, 13)

# 各发行版（含 WSL）自带的 python3 主版本。新增发行版前请按该版本的官方包索引核对。
DISTRO_DEFAULT_PY: Final[dict[tuple[str, str], str]] = {
    ("ubuntu", "22.04"): "3.10",
    ("ubuntu", "24.04"): "3.12",
    ("ubuntu", "24.10"): "3.13",
    ("ubuntu", "25.04"): "3.13",
    ("ubuntu", "25.10"): "3.13",
    ("ubuntu", "26.04"): "3.14",
    ("debian", "12"): "3.11",
    ("debian", "13"): "3.13",
    ("fedora", "40"): "3.12",
    ("fedora", "41"): "3.13",
    ("fedora", "42"): "3.13",
    ("fedora", "43"): "3.14",
    ("fedora", "44"): "3.14",
}

# Ubuntu 派生发行版沿用 Ubuntu 的仓库节奏。
UBUNTU_FAMILY: Final = frozenset({"ubuntu", "linuxmint", "pop", "elementary", "zorin"})

UV_INSTALL_HINT: Final = (
    "安装 uv（Astral 官方 installer）："
    "`curl -LsSf https://astral.sh/uv/install.sh | sh`，装完通常是 `~/.local/bin/uv`，"
    "新开的 shell 若还找不到它就先 `source \"$HOME/.local/bin/env\"` 或直接用绝对路径；"
    "想先审阅再用可 `curl -LsSf https://astral.sh/uv/install.sh -o uv-install.sh`，检查后再执行"
)

# BUG-1038：必须钉 --python 3.13。宿主的 .python-version、或比 3.13 更新的系统
# 解释器（例如 /usr/local/bin/python 3.14）都会抢走 uv 的选择。
UV_PY313_STEPS: Final = (
    "`uv python install 3.13` → `uv venv --seed --python 3.13 .venv` → "
    "`.venv/bin/python -m pip --version` 自证 venv 内有 pip → "
    "`.venv/bin/python -m pip install -e .`"
)


def parse_version_tuple(text: str | None) -> tuple[int, ...]:
    """把 ``"22.04"`` / ``"3.13"`` 解析成可比较的数字元组；非法输入返回空元组。"""
    parts: list[int] = []
    for chunk in (text or "").strip().split("."):
        digits = "".join(ch for ch in chunk if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts)


def distro_key(distro_id: str | None) -> str | None:
    key = (distro_id or "").strip().lower()
    if not key:
        return None
    return "ubuntu" if key in UBUNTU_FAMILY else key


def distro_label(distro: tuple[str | None, str | None] | None) -> str:
    distro_id, version = distro or (None, None)
    raw_id = (distro_id or "").strip().lower()
    if not raw_id:
        return "本发行版"
    pretty = {
        "ubuntu": "Ubuntu",
        "debian": "Debian",
        "fedora": "Fedora",
        "linuxmint": "Linux Mint",
        "pop": "Pop!_OS",
        "elementary": "elementary OS",
        "zorin": "Zorin OS",
    }.get(raw_id, raw_id.capitalize())
    return f"{pretty} {version}".strip() if version else pretty


def distro_default_python(
    distro: tuple[str | None, str | None] | None,
) -> str | None:
    """该发行版自带的 python3 主版本；未知发行版或版本返回 ``None``。"""
    distro_id, version = distro or (None, None)
    key = distro_key(distro_id)
    if not key or not version:
        return None
    return DISTRO_DEFAULT_PY.get((key, version.strip()))


def distro_meets_requirement(
    distro: tuple[str | None, str | None] | None,
) -> bool | None:
    """True=自带 python3 已 ≥ 3.13；False=低于；None=未知（按保守处理）。"""
    default = distro_default_python(distro)
    if default is None:
        return None
    parsed = parse_version_tuple(default)
    if not parsed:
        return None
    return (parsed + (0, 0))[:2] >= MIN_PYTHON


def package_manager_commands(distro: tuple[str | None, str | None] | None) -> str:
    """装「venv + pip 支持」的命令：只用与版本无关的元包名。"""
    key = distro_key((distro or (None, None))[0])
    if key == "fedora":
        return "`sudo dnf install python3-pip`"
    if key in {"ubuntu", "debian"}:
        return "`sudo apt install python3-venv python3-pip`"
    return "用本发行版的包管理器安装 python3 的 venv/pip 支持包（包名因发行版而异）"


def venv_steps(distro: tuple[str | None, str | None] | None) -> str:
    """用自带解释器建 venv 并自证 pip 的命令序列（与版本无关）。"""
    return (
        "`python3 -V` 确认 ≥ 3.13 → `python3 -m venv .venv` → "
        "`.venv/bin/python -m pip --version` 自证 venv 内有 pip → "
        "`.venv/bin/python -m pip install -e .`"
    )


def linux_python_install_hint(
    distro: tuple[str | None, str | None] | None = None,
) -> str:
    label = distro_label(distro)
    default = distro_default_python(distro)
    meets = distro_meets_requirement(distro)
    if meets:
        return (
            f"{label} 自带的 python3 已是 {default}，满足 ≥ 3.13，不必另装 Python："
            f"先补 venv/pip 支持（{package_manager_commands(distro)}），然后 {venv_steps(distro)}。"
            f"想固定到 3.13 也可用 uv / pyenv：{UV_INSTALL_HINT}；然后 {UV_PY313_STEPS}。"
        )
    if meets is False:
        builtin_note = f"自带 Python {default}，" if default else "自带 Python 低于 3.13，"
        return (
            f"{label} 的仓库没有 Python 3.13（{builtin_note}apt/dnf 也装不到 3.13）。"
            f"推荐用 uv 管理独立 CPython：{UV_INSTALL_HINT}；然后 {UV_PY313_STEPS}。"
            "不要用 apt/dnf 安装 python3.13。"
        )
    return (
        "未能确认本发行版自带的 python3 是否 ≥ 3.13（/etc/os-release 不可读或发行版未知）。"
        f"先跑 `python3 -V`：已满足就先补 venv/pip 支持（{package_manager_commands(distro)}），"
        "再 `python3 -m venv .venv` → `.venv/bin/python -m pip --version` 自证 venv 内有 pip；"
        f"低于 3.13 则用 uv 管理独立 CPython：{UV_INSTALL_HINT}；然后 {UV_PY313_STEPS}。"
    )


def python_install_hint(
    plat: str, distro: tuple[str | None, str | None] | None = None
) -> str:
    """按平台与发行版给出 Python 3.13+ 的安装建议。"""
    if plat == "macos":
        return "推荐：`brew install python@3.13` 或从 https://www.python.org/downloads/ 安装"
    if plat == "windows":
        return "推荐：从 https://www.python.org/downloads/ 安装 3.13+，并勾选 Add to PATH"
    if plat == "linux":
        return linux_python_install_hint(distro)
    return "安装 Python 3.13+ 并确保 `python3` / `pip` 在 PATH 中"


__all__ = [
    "DISTRO_DEFAULT_PY",
    "MIN_PYTHON",
    "UBUNTU_FAMILY",
    "UV_INSTALL_HINT",
    "UV_PY313_STEPS",
    "distro_default_python",
    "distro_key",
    "distro_label",
    "distro_meets_requirement",
    "linux_python_install_hint",
    "package_manager_commands",
    "parse_version_tuple",
    "python_install_hint",
    "venv_steps",
]