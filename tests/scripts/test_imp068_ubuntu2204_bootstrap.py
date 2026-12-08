"""IMP-068 / Ubuntu 22.04 bootstrap：发行版感知的 Python 安装指引。

覆盖 068.01（先写失败测试）、068.02（distro-aware 建议）、068.04（参考脚本）
与 068.05（pip/update 闭环静态断言）。

失败即回归：Ubuntu 22.04 仓库没有 Python 3.13，任何 `apt install python3.13`
指引都会让用户走到死路。
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Sequence

import pytest

from local_webpage_access import setup as setup_mod
from local_webpage_access.setup import format_setup_report, render_setup_script, run_setup

REPO_ROOT = Path(__file__).resolve().parents[2]

# 发行版自带的 python3 低于 3.13，仓库里也没有 python3.13 包。
NO_PY313 = [
    ("ubuntu", "22.04"),
    ("ubuntu", "24.04"),  # BUG-1037：noble 只带 3.12，apt 索引里没有 python3.13
    ("debian", "12"),
    ("fedora", "40"),
]
# 发行版自带的 python3 已满足 ≥ 3.13。注意各发行版的默认主版本不同：
# Ubuntu 24.10/25.x 是 3.13，26.04（resolute）是 3.14；Debian 13 是 3.13；
# Fedora 41/42 是 3.13，43/44 是 3.14。指引不能写死 python3.13（BUG-1041）。
PY313_PLUS = [
    ("ubuntu", "24.10", "3.13"),
    ("ubuntu", "26.04", "3.14"),
    ("debian", "13", "3.13"),
    ("fedora", "43", "3.14"),
    ("fedora", "44", "3.14"),
]


def _proc(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _force_linux_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试机可能是 macOS；发行版分流只在 linux 分支生效，故固定平台。"""
    monkeypatch.setattr(setup_mod, "detect_platform", lambda: "linux")


def _runner(args: Sequence[str]) -> subprocess.CompletedProcess:
    """让 docker/caddy/node 都报「未安装」，把关注点收敛到 python 提示。"""
    return _proc(127, stderr="not found")


def _python_hint(distro: tuple[str | None, str | None]) -> str:
    report = run_setup(static_gateway="builtin", runner=_runner, distro=distro)
    item = next(i for i in report.items if i.name == "python")
    return item.install_hint


# ---- 068.02：setup 的 Python 建议按发行版分流 --------------------------------


@pytest.mark.parametrize(("distro_id", "version"), NO_PY313)
def test_python_hint_without_py313_package_points_to_uv(distro_id: str, version: str) -> None:
    hint = _python_hint((distro_id, version))
    assert "apt install python3.13" not in hint, f"{distro_id} {version} 仓库没有 python3.13"
    assert "dnf install python3.13" not in hint
    assert "uv" in hint, "无 python3.13 包时应给出 uv 路径"
    assert "--seed" in hint, "uv venv 必须带 --seed，否则后续 update 的 pip 链会断"
    assert ".venv/bin/python -m pip" in hint, "须给出可自证的 pip 预检命令"


@pytest.mark.parametrize(("distro_id", "version", "_py_ver"), PY313_PLUS)
def test_python_hint_for_modern_distro_uses_system_interpreter(
    distro_id: str, version: str, _py_ver: str
) -> None:
    """默认 python3 已 ≥ 3.13 时，直接用系统解释器建 venv，不装指定小版本包。

    BUG-1041：Ubuntu 26.04 自带 3.14、仓库里没有 python3.13，
    任何写死 ``python3.13`` 的安装建议在那里都装不上。
    """
    hint = _python_hint((distro_id, version))
    assert "python3 -m venv" in hint, "应给出与版本无关的建 venv 命令"
    assert "apt install python3.13" not in hint
    assert "dnf install python3.13" not in hint
    assert "python3.13-venv" not in hint
    assert "uv" in hint or "pyenv" in hint, "仍应给出 uv/pyenv 备选路径"


def test_python_hint_unknown_distro_is_conservative() -> None:
    hint = _python_hint((None, None))
    assert "apt install python3.13" not in hint
    assert "dnf install python3.13" not in hint
    assert "uv" in hint


def test_ubuntu_2204_hint_explains_why_apt_is_not_viable() -> None:
    hint = _python_hint(("ubuntu", "22.04"))
    assert "22.04" in hint, "提示应点名具体发行版版本，方便用户判断"
    assert "3.10" in hint, "应说明 22.04 自带的是 3.10"


def test_ubuntu_derivative_label_preserves_actual_distro_name() -> None:
    from local_webpage_access.python_bootstrap import (
        distro_label,
        linux_python_install_hint,
    )

    assert distro_label(("linuxmint", "22")) == "Linux Mint 22"
    assert distro_label(("pop", "22.04")) == "Pop!_OS 22.04"
    pop_hint = linux_python_install_hint(("pop", "22.04"))
    assert "Pop!_OS 22.04" in pop_hint
    assert "Ubuntu 22.04" not in pop_hint
    # Mint 22 的 VERSION_ID 不是 Ubuntu 版本号，应走保守未知分支而非误用其它版本结论
    mint_hint = linux_python_install_hint(("linuxmint", "22"))
    assert "python3 -V" in mint_hint
    assert "Ubuntu 22" not in mint_hint


def test_format_renders_distro_aware_python_hint() -> None:
    """渲染路径（非 OK 项才打印安装指引）同样不能出现不可执行的 apt 指令。"""
    item = setup_mod.SetupItem(
        name="python",
        status="fail",
        message="Python 3.10.12 低于 ≥ 3.13",
        required="Python ≥ 3.13",
        install_hint=setup_mod._python_install_hint("linux", ("ubuntu", "22.04")),
    )
    text = format_setup_report(setup_mod.SetupReport(platform="linux", items=[item]))
    assert "apt install python3.13" not in text
    assert "--seed" in text


# ---- 068.04：参考脚本按发行版给出可执行路径 ----------------------------------


def test_linux_script_ubuntu_2204_has_no_unusable_apt() -> None:
    script = render_setup_script("linux", distro=("ubuntu", "22.04"))
    assert "sudo apt install python3.13" not in script
    assert "python3.13-venv" not in script
    assert "uv venv --seed" in script
    assert ".venv/bin/python -m pip --version" in script


def test_linux_script_with_py313_package_may_use_apt() -> None:
    """默认 python3 已 ≥ 3.13 的发行版走包管理器，但包名必须与版本无关。"""
    script = render_setup_script("linux", distro=("ubuntu", "24.10"))
    assert "apt install python3-venv" in script
    assert "python3 -m venv .venv" in script


def test_linux_script_never_auto_executes_uv_installer() -> None:
    """068.e：参考脚本只给可审阅步骤，installer 必须保持注释/未执行。"""
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.04"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        for line in script.splitlines():
            stripped = line.strip()
            if "astral.sh/uv/install.sh" in stripped:
                assert stripped.startswith("#"), (
                    f"uv installer 不得在参考脚本里自动执行：{stripped!r}"
                )


def test_render_setup_script_default_linux_smoke() -> None:
    """不传 distro 时仍返回可用脚本（按宿主 /etc/os-release 分流）。"""
    assert "#!/usr/bin/env bash" in render_setup_script("linux")
    assert "Docker Engine" in render_setup_script("linux")


# ---- 068.05：pip / update 闭环静态断言 ---------------------------------------


def test_readme_quickstart_activates_venv_before_workspace_cd() -> None:
    text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for heading, next_heading in (
        ("## Quick start", "## Everyday operations"),
        ("## 快速开始", "## 常用操作"),
    ):
        section = text.split(heading, 1)[1].split(next_heading, 1)[0]
        activated = section.index("source .venv/bin/activate")
        initialized = section.index("lwa init --workspace")
        changed_directory = section.index("cd ~/lwa-workspace")
        assert activated < initialized < changed_directory


def test_bootstrap_docs_use_seeded_venv_and_absolute_pip_check() -> None:
    """README 与装配指南必须先给 uv 引导，再给 --seed 与绝对 pip 自证。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "uv venv --seed" in text, f"{rel} 缺少 `uv venv --seed` 引导"
        assert ".venv/bin/python -m pip --version" in text, (
            f"{rel} 缺少 `.venv/bin/python -m pip --version` 自证步骤"
        )
        assert ".venv/bin/lwa" in text, f"{rel} 缺少 venv 内 lwa 的绝对入口"


def test_bootstrap_docs_do_not_recommend_apt_python313() -> None:
    """`apt install python3.13` 只能出现在「为什么行不通」的说明里，不能是推荐命令。"""
    warning_markers = ("没有", "失败", "不要", "不能", "不存在")
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "apt install python3.13" not in line:
                continue
            assert any(marker in line for marker in warning_markers), (
                f"{rel}:{lineno} 把 Ubuntu 22.04 不可执行的 apt 命令当成建议：{line.strip()!r}"
            )
            assert not line.lstrip().startswith("sudo apt"), (
                f"{rel}:{lineno} 出现可直接复制的 sudo apt 安装 python3.13"
            )


def test_setup_host_skill_covers_seeded_venv() -> None:
    skill = (
        REPO_ROOT / "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "--seed" in skill
    assert ".venv/bin/python -m pip" in skill


def test_update_path_reuses_interpreter_pip() -> None:
    """update 用当前解释器的 -m pip，故 venv 必须带 pip 模块（--seed）。"""
    source = (REPO_ROOT / "src/local_webpage_access/updater.py").read_text(encoding="utf-8")
    assert '"-m", "pip"' in source, "update 的 pip install 必须走当前解释器的 -m pip"


def test_hint_platform_keeps_wsl_on_linux_guidance(monkeypatch) -> None:
    """WSL 复用 Linux 指引，发行版信息同样生效。"""
    monkeypatch.setattr(setup_mod, "detect_platform", lambda: "wsl")
    monkeypatch.setattr(setup_mod, "detect_distro_identity", lambda: ("ubuntu", "22.04"))
    report = run_setup(static_gateway="builtin", runner=_runner)
    hint = next(i for i in report.items if i.name == "python").install_hint
    assert "apt install python3.13" not in hint
    assert "--seed" in hint

# ---- BUG-1037：Ubuntu 24.04（noble）仓库没有 python3.13 -----------------------


def test_ubuntu_2404_script_has_no_apt_python313() -> None:
    """noble 只带 3.12，3.13 从 24.10 才有；参考脚本不能给 apt 安装命令。"""
    script = render_setup_script("linux", distro=("ubuntu", "24.04"))
    assert "sudo apt install python3.13" not in script
    assert "python3.13-venv" not in script
    assert "uv python install 3.13" in script


def test_ubuntu_2404_hint_points_to_uv() -> None:
    hint = _python_hint(("ubuntu", "24.04"))
    assert "apt install python3.13" not in hint
    assert "uv" in hint
    assert "3.12" in hint, "应说明 24.04 自带的是 3.12"


# ---- BUG-1038：命令必须钉住 3.13，并给出 uv 的 PATH 引导 ----------------------


def test_bootstrap_docs_pin_python313() -> None:
    """宿主的 .python-version 或更新的系统解释器会抢走 uv 的选择。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "--python 3.13" in text, f"{rel} 的 uv venv 未钉 --python 3.13"


def test_reference_scripts_pin_python313() -> None:
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.10"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        assert "--python 3.13" in script, f"{distro} 参考脚本未钉 --python 3.13"


def test_bootstrap_docs_explain_uv_path() -> None:
    """uv installer 装到 ~/.local/bin，新 shell 里未必能直接敲 `uv`。"""
    for rel in ("README.md", "docs/operations-playbook.md"):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert ".local/bin" in text, f"{rel} 未说明 uv 装在 ~/.local/bin 及如何加进 PATH"


def test_setup_host_skill_pins_python313() -> None:
    skill = (
        REPO_ROOT / "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md"
    ).read_text(encoding="utf-8")
    assert "--python 3.13" in skill
    assert ".local/bin" in skill


# ---- BUG-1039：包管理器分支也要先建 venv -------------------------------------


def test_package_manager_script_creates_venv_before_use() -> None:
    for distro in (("ubuntu", "24.10"), ("debian", "13"), ("fedora", "43")):
        script = render_setup_script("linux", distro=distro)
        created = max(script.find("uv venv"), script.find("-m venv"))
        used = script.find(".venv/bin/")
        assert created != -1, f"{distro} 参考脚本从未创建 venv"
        assert used != -1
        assert created < used, f"{distro} 参考脚本先用了 .venv/bin/ 才创建 venv"


def test_uv_branch_also_creates_venv_before_use() -> None:
    script = render_setup_script("linux", distro=("ubuntu", "22.04"))
    assert script.find("uv venv") < script.find(".venv/bin/")
    assert "--seed" in script


# ---- BUG-1040：doctor 的低版本提示要按发行版给 --------------------------------


def test_doctor_python_suggestion_is_distro_aware() -> None:
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 10, 12), distro=("ubuntu", "22.04"))
    assert result.status == "fail"
    suggestion = result.suggestion or ""
    assert "uv" in suggestion
    assert "--seed" in suggestion
    assert "sudo apt install python3.13" not in suggestion


def test_doctor_python_suggestion_keeps_package_manager_on_modern_distro() -> None:
    """默认 3.13 的发行版：直接用系统解释器，不点名某个小版本的包（BUG-1041）。"""
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 10, 12), distro=("debian", "13"))
    suggestion = result.suggestion or ""
    assert "python3 -m venv" in suggestion
    assert "apt install python3.13" not in suggestion
    assert "uv" in suggestion or "pyenv" in suggestion


def test_doctor_python_ok_path_unchanged() -> None:
    from local_webpage_access.doctor import check_python_version

    result = check_python_version(version_info=(3, 13, 18), distro=("ubuntu", "22.04"))
    assert result.status == "ok"


# ---- BUG-1041：Ubuntu 26.04 自带 3.14，仓库里没有 python3.13 -------------------


def test_ubuntu_2604_script_uses_its_own_python() -> None:
    """"24.10 之后都有 python3.13" 的假设在 26.04（resolute）不成立。"""
    script = render_setup_script("linux", distro=("ubuntu", "26.04"))
    assert "3.14" in script, "26.04 自带的 python3 是 3.14，应点名实际版本"
    assert "python3.13-venv" not in script
    assert "python3 -m venv .venv" in script


def test_ubuntu_2604_hint_uses_its_own_python() -> None:
    hint = _python_hint(("ubuntu", "26.04"))
    assert "3.14" in hint
    assert "apt install python3.13" not in hint
    assert "python3.13-venv" not in hint


def test_fedora_43_does_not_install_python313() -> None:
    script = render_setup_script("linux", distro=("fedora", "43"))
    assert "dnf install python3.13" not in script
    assert "3.14" in script


def test_fedora_44_uses_system_python_and_dnf() -> None:
    script = render_setup_script("linux", distro=("fedora", "44"))
    assert "自带的 python3 已是 3.14" in script
    assert "sudo dnf install python3-pip" in script
    assert "python3 -m venv .venv" in script
    assert "sudo apt install python3-venv" not in script


def test_unknown_version_uses_known_package_manager() -> None:
    script = render_setup_script("linux", distro=("fedora", "99"))
    assert "sudo dnf install python3-pip" in script
    assert "python3-venv" not in script


def test_unknown_distro_does_not_assume_debian_packages() -> None:
    for distro in (("arch", "2026.11"), (None, None)):
        script = render_setup_script("linux", distro=distro)
        assert "sudo apt install python3-venv" not in script
        assert "本发行版的包管理器" in script


@pytest.mark.parametrize(("distro_id", "version", "_py_ver"), PY313_PLUS)
def test_modern_distro_script_hardcodes_no_minor_version(
    distro_id: str, version: str, _py_ver: str
) -> None:
    """指引里出现的包名必须与具体小版本无关，否则下个发行版就会再次装不上。"""
    script = render_setup_script("linux", distro=(distro_id, version))
    for line in script.splitlines():
        if line.lstrip().startswith("#") and ("apt install" in line or "dnf install" in line):
            assert "python3.13-venv" not in line, line
            assert "pip install python3.13" not in line, line


def test_docs_do_not_promise_python313_on_2410_plus() -> None:
    """文档也不能再写「24.10+ 自带 python3.13」——26.04 就是反例。"""
    for rel in (
        "README.md",
        "docs/operations-playbook.md",
        "src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md",
    ):
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "python3 -m venv" in text, f"{rel} 缺少与版本无关的建 venv 命令"
        for lineno, line in enumerate(text.splitlines(), 1):
            if "24.10+" in line:
                # 允许提「老发行版装不上 python3.13」，不允许声称新版发行版自带它。
                assert "自带 python3.13" not in line and "自带 `python3.13`" not in line, (
                    f"{rel}:{lineno} 仍声称 24.10+ 自带 python3.13：{line.strip()!r}"
                )
                assert "3.14" in line or "默认" in line, (
                    f"{rel}:{lineno} 应说明各发行版默认主版本不同：{line.strip()!r}"
                )


def test_readme_quickstart_activates_venv_before_workspace_commands() -> None:
    """无全局 lwa 时，快速入门必须在切到工作区前激活 venv（BUG-1043）。

    安装步骤用 ``.venv/bin/lwa`` 绝对入口；但下一节的 ``lwa init --workspace``
    是裸命令，且切换目录后相对 ``.venv/bin`` 也失效。中英文两段都必须自己
    含激活步骤，不能靠另一段或新 shell 的 PATH。
    """
    lines = (REPO_ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines):
        if "lwa init --workspace" not in line:
            continue
        block_start = max((i for i in range(idx) if lines[i].startswith("## ")), default=0)
        block = "\n".join(lines[block_start:idx])
        assert "source .venv/bin/activate" in block, (
            f"README 第 {idx + 1} 行调用裸 lwa，但本段此前没有激活 venv"
        )


def test_macos_script_uses_version_check_and_venv_entries() -> None:
    """BUG-1048：macOS 参考脚本不能只看 python3 是否存在，也不能裸调 lwa。

    装了 Xcode CLT 的 Mac 自带 /usr/bin/python3（3.9），命令存在性检查会跳过
    brew 安装，随后用 3.9 建环境；脚本又从未建 venv，最后的裸 lwa setup
    在无全局 lwa 的机器上必然 command not found。
    """
    script = render_setup_script("macos")
    assert "sys.version_info >= (3, 13)" in script
    assert "command -v python3" not in script
    assert ".venv/bin/python -m pip install -e ." in script
    assert ".venv/bin/lwa setup" in script
    assert "\nlwa setup" not in script
    assert "\npython3 -m pip install -e ." not in script


def test_linux_script_guards_missing_venv_before_verification() -> None:
    """BUG-1049：创建 venv 属于参考步骤，验证段必须给明确提示而非 No such file。"""
    for distro in (("ubuntu", "22.04"), ("ubuntu", "24.10"), ("fedora", "99")):
        script = render_setup_script("linux", distro=distro)
        assert "[ ! -x .venv/bin/python ]" in script
        assert "请先按上面的 Python 段创建 venv" in script
        assert "[ -x .venv/bin/lwa ]" in script


def test_windows_script_does_not_recommend_bare_pip() -> None:
    """BUG-1050：Windows/WSL 参考脚本也必须走 seed venv，而不是裸 pip。"""
    script = render_setup_script("windows")
    assert "uv venv --seed --python 3.13 .venv" in script
    assert ".venv/bin/python -m pip install -e ." in script
    assert "（在 WSL 内）pip install -e ." not in script
