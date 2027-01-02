"""跨平台开机自启动（IMP-030）。

提供 ``lwa autostart`` 子命令组的核心能力：在 macOS（launchd LaunchAgent）与
Linux/WSL（systemd user unit）上**直接监管前台进程**（修复 BUG-138：旧方案把
``lwa daemon/manager on`` 这种"快速返回的 detached 启动器"当作 ``ExecStart``，
``Restart=on-failure`` 监管的是秒退的 CLI，而非真实 watcher/uvicorn）。

设计要点（见 ``design/2-achievement/local-webpage-access-新增功能点2607.md`` §10）：

* 监管对象是前台模块入口 ``python -m local_webpage_access.<daemon|manager_service|
  gateway_service> --workspace <abs>``（030.a）；
* macOS plist 固化 ``EnvironmentVariables.PATH``（含 Homebrew）与可选 caddy 绝对
  路径，并对前台进程启用 ``KeepAlive``（修复 BUG-139）；
* ``lwa X off`` 与自启动 ``disable`` 协调（030.b）：off 前先卸载单元，避免
  KeepAlive/Restart 立刻把进程拉回；
* ``check`` 给出完备性清单（§10.5），任一 fail → 非零退出码；
* WSL 额外产出 Windows 唤醒脚本与待办清单（发行版生命周期由 Windows 决定）。

子进程调用（launchctl/systemctl/loginctl）经可注入 ``runner`` 执行，便于单测用
假命令验证调用序列。
"""

from __future__ import annotations

import getpass
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from local_webpage_access.config import Config
from local_webpage_access.doctor import STATUS_FAIL, STATUS_OK, STATUS_WARN
from local_webpage_access.logging import get_logger
from local_webpage_access.ownership import Ownership
from local_webpage_access.paths import Workspace
from local_webpage_access.platform_detect import (
    PLATFORM_LINUX,
    PLATFORM_MACOS,
    PLATFORM_WSL,
    detect_platform,
    systemd_available,
    wsl_distro,
)

log = get_logger("autostart")

# ---- 常量 -------------------------------------------------------------------

LAUNCHD_LABEL_PREFIX = "com.fenix.lwa"
SYSTEMD_UNIT_PREFIX = "lwa"
# 服务名 → 前台模块（python -m <module> --workspace <root>）。
SERVICE_MODULES: dict[str, str] = {
    "daemon": "local_webpage_access.daemon",
    "manager": "local_webpage_access.manager_service",
    "gateway": "local_webpage_access.gateway_service",
}
ALL_SERVICES = ("daemon", "manager", "gateway")

# launchd/systemd 环境里默认没有交互式 PATH，补上 Homebrew 与系统目录，保证
# gateway_service 能通过 shutil.which 找到 caddy（BUG-139）。
_DEFAULT_PATH_DIRS = (
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)

# 退出码：0 完备；1 配置/运行不完备；2 平台不支持/前置缺失。
EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_UNSUPPORTED = 2


class SubprocessRunner(Protocol):
    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess: ...


# S1-06 / #55：外部命令默认时限，避免 systemctl/launchctl 挂起时整条命令无限等待。
_RUNNER_DEFAULT_TIMEOUT = 30


def _default_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess:
    """真实子进程执行（默认）。``capture`` 时捕获 stdout/stderr；默认 30s 超时。"""
    kwargs.setdefault("text", True)
    kwargs.setdefault("timeout", _RUNNER_DEFAULT_TIMEOUT)
    try:
        return subprocess.run(cmd, **kwargs)  # noqa: S603
    except subprocess.TimeoutExpired as exc:
        raise AutostartError(
            f"自启命令超时（{kwargs['timeout']}s）：{' '.join(cmd)}。"
            "排查：systemctl --user status <unit>（Linux）或 launchctl print <target>（macOS）"
        ) from exc


# ---- 服务选择 --------------------------------------------------------------


def select_services(config: Config, *, with_caddy: bool) -> list[str]:
    """根据配置决定要监管的服务列表（顺序：daemon → manager → gateway）。"""
    services = ["daemon"]
    if config.managerEnabled:
        services.append("manager")
    if with_caddy and config.staticGateway == "caddy":
        services.append("gateway")
    return services


def _build_path_env(extra_caddy_dir: str | None = None) -> str:
    """构造单元环境 PATH：去重保留默认目录 + 当前 PATH 中找到 caddy 的目录。"""
    seen: list[str] = []
    for d in _DEFAULT_PATH_DIRS:
        if d not in seen:
            seen.append(d)
    if extra_caddy_dir and extra_caddy_dir not in seen:
        seen.insert(0, extra_caddy_dir)
    # 追加当前进程 PATH 中已有、但不在默认集合里的目录（用户自装工具）。
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and d not in seen:
            seen.append(d)
    return os.pathsep.join(seen)


def _resolve_caddy_dir() -> str | None:
    """caddy 所在目录（用于固化绝对路径依赖）；未找到返回 None。"""
    caddy = shutil.which("caddy")
    if caddy:
        return str(Path(caddy).resolve().parent)
    return None


# ---- 单元名 / 路径 ----------------------------------------------------------


def launchd_label(name: str) -> str:
    return f"{LAUNCHD_LABEL_PREFIX}.{name}"


def launchd_plist_path(name: str, dest_dir: Path | None = None) -> Path:
    dest = dest_dir or (Path.home() / "Library" / "LaunchAgents")
    return dest / f"{launchd_label(name)}.plist"


def systemd_unit_name(name: str) -> str:
    return f"{SYSTEMD_UNIT_PREFIX}-{name}.service"


def systemd_unit_path(name: str, dest_dir: Path | None = None) -> Path:
    dest = dest_dir or (Path.home() / ".config" / "systemd" / "user")
    return dest / systemd_unit_name(name)


# ---- 旧配置识别（030.g）----------------------------------------------------


def is_legacy_program_arguments(args: list[str]) -> bool:
    """旧 detached 启动器特征：末尾为 ``<service> on`` 且无 ``--workspace``。"""
    if "--workspace" in args:
        return False
    return len(args) >= 2 and args[-1] == "on" and args[-2] in ALL_SERVICES


def is_legacy_exec_start(exec_start: str) -> bool:
    """systemd ExecStart 单行字符串的旧配置识别。"""
    try:
        tokens = shlex.split(exec_start)
    except ValueError:
        return False
    return is_legacy_program_arguments(tokens)


# ---- 单元内容生成 -----------------------------------------------------------


def _reject_control_chars(value: str, label: str) -> None:
    """拒绝 C0/DEL/C1 控制字符（含换行、回车、制表、NUL），避免破坏单元/脚本结构。"""
    for ch in value:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            raise AutostartError(f"{label} 包含非法控制字符（U+{code:04X}）")


def _encode_systemd_arg(value: str) -> str:
    """按 systemd ExecStart 规则编码单个参数（双引号 + 反斜杠/引号/说明符/美元转义）。"""
    _reject_control_chars(value, "ExecStart 参数")
    encoded = value.replace("%", "%%").replace("$", "$$")
    encoded = encoded.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{encoded}"'


def _encode_systemd_path(value: str) -> str:
    """按 systemd WorkingDirectory 规则编码路径：不使用引号或 C 转义。"""
    _reject_control_chars(value, "工作区路径")
    return value.replace("%", "%%")


def _decode_systemd_path(raw: str) -> str:
    """读取 WorkingDirectory 值：兼容引号/反斜杠转义并还原 %% → %。"""
    value = raw.strip()
    if value.startswith('"'):
        try:
            tokens = shlex.split(value)
        except ValueError:
            tokens = []
        if len(tokens) == 1:
            value = tokens[0]
    return value.replace("%%", "%")


def _encode_powershell_literal(value: str, label: str = "值") -> str:
    """PowerShell 单引号字面量：仅单引号需翻倍，$、反引号、双引号均无展开。"""
    _reject_control_chars(value, label)
    return "'" + value.replace("'", "''") + "'"


def _foreground_program_arguments(name: str, python_exe: str, workspace_root: Path) -> list[str]:
    """前台监管命令：``python -m <module> --workspace <root>``。"""
    _reject_control_chars(python_exe, "解释器路径")
    _reject_control_chars(str(workspace_root), "工作区路径")
    return [
        python_exe,
        "-m",
        SERVICE_MODULES[name],
        "--workspace",
        str(workspace_root),
    ]


def build_launchd_plist(
    name: str,
    *,
    python_exe: str,
    workspace_root: Path,
    caddy_dir: str | None = None,
    keep_alive: bool = True,
) -> dict[str, Any]:
    """构造单个 LaunchAgent plist 字典（前台监管 + PATH + KeepAlive）。"""
    if caddy_dir is not None:
        _reject_control_chars(caddy_dir, "caddy 目录")
    path_env = _build_path_env(caddy_dir)
    _reject_control_chars(path_env, "PATH")
    logs = workspace_root / "logs"
    plist: dict[str, Any] = {
        "Label": launchd_label(name),
        "ProgramArguments": _foreground_program_arguments(name, python_exe, workspace_root),
        "WorkingDirectory": str(workspace_root),
        "EnvironmentVariables": {"PATH": path_env},
        "RunAtLoad": True,
        "StandardOutPath": str(logs / f"launchd-{name}.out"),
        "StandardErrorPath": str(logs / f"launchd-{name}.err"),
    }
    if keep_alive:
        # 前台进程崩溃后由 launchd 拉起（修复 BUG-138）。与 ``lwa X off`` 的冲突由
        # ``coordinated_disable`` 先 bootout 单元解决（030.b）。
        plist["KeepAlive"] = {"SuccessfulExit": False}
        plist["ThrottleInterval"] = 10
    return plist


def build_systemd_unit(
    name: str,
    *,
    python_exe: str,
    workspace_root: Path,
    caddy_dir: str | None = None,
) -> str:
    """构造单个 systemd user unit 内容（Type=simple 前台 + Restart + PATH）。"""
    args = _foreground_program_arguments(name, python_exe, workspace_root)
    if caddy_dir is not None:
        _reject_control_chars(caddy_dir, "caddy 目录")
    # systemd ExecStart 不接受 shell 单引号：逐参数双引号编码，并转义说明符/美元展开。
    exec_start = " ".join(_encode_systemd_arg(a) for a in args)
    workdir = _encode_systemd_path(str(workspace_root))
    raw_path_env = _build_path_env(caddy_dir)
    _reject_control_chars(raw_path_env, "PATH")
    path_env = (
        raw_path_env.replace("%", "%%")
        .replace("\\", "\\\\")
        .replace('"', '\\"')
    )
    after = "network-online.target"
    if name == "manager":
        after += " lwa-daemon.service"
    lines = [
        "[Unit]",
        f"Description=lwa {name} (foreground, supervised)",
        f"After={after}",
        "",
        "[Service]",
        "Type=simple",
        f"WorkingDirectory={workdir}",
        # BUG-174：PATH 值整体加引号——systemd 的 Environment= 按空格分割多个赋值，
        # 未加引号时含空格目录（WSL 默认 PATH 必含 /mnt/c/Program Files 之类）会被截断，
        # 监管进程拿到损坏 PATH。_unit_path_env 已兼容带引号读取。
        f'Environment="PATH={path_env}"',
        # BUG-230：systemd --user 无法可靠设置 SupplementaryGroups=docker；
        # 用户须在 usermod -aG docker 后重新登录，再 systemctl --user restart 本单元，
        # 否则 manager/daemon 无 docker.sock 权限，会把运行中容器误标 stopped。
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


# ---- 后端抽象 --------------------------------------------------------------


class AutostartError(ValueError):
    """自启动配置不可恢复错误（平台不支持 / 前置缺失 / 非法字符）。"""


@dataclass
class CmdOutcome:
    """单条子命令执行结果（用于报告与测试断言）。"""

    cmd: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class AutostartBackend:
    """平台后端：生成单元文件 + enable/disable/uninstall/status。"""

    platform: str = ""

    def unit_path(self, name: str) -> Path:  # pragma: no cover - 抽象
        raise NotImplementedError

    def render(self, name: str, **kwargs: Any) -> str | bytes:  # pragma: no cover
        raise NotImplementedError

    def write_unit(self, name: str, content: str | bytes) -> Path:
        from local_webpage_access.atomic_io import atomic_write_bytes, atomic_write_text

        path = self.unit_path(name)
        if isinstance(content, bytes):
            atomic_write_bytes(path, content)
        else:
            atomic_write_text(path, content)
        return path

    def is_legacy(self, name: str) -> bool:
        path = self.unit_path(name)
        if not path.is_file():
            return False
        return self._content_is_legacy(path)

    # 以下操作默认透传 runner；子类可覆盖命令构造。
    def enable(
        self, name: str, runner: SubprocessRunner
    ) -> tuple[list[CmdOutcome], bool]:  # pragma: no cover
        raise NotImplementedError

    def disable(
        self, name: str, runner: SubprocessRunner
    ) -> tuple[list[CmdOutcome], bool]:  # pragma: no cover
        raise NotImplementedError

    def uninstall(
        self, name: str, runner: SubprocessRunner
    ) -> tuple[list[CmdOutcome], bool]:  # pragma: no cover
        raise NotImplementedError

    def restart(
        self, name: str, runner: SubprocessRunner
    ) -> tuple[list[CmdOutcome], bool]:  # pragma: no cover
        raise NotImplementedError

    def start(
        self, name: str, runner: SubprocessRunner
    ) -> tuple[list[CmdOutcome], bool]:  # pragma: no cover
        """启动（不重启）已加载/已启用的单元（IMP-059.03）。"""
        raise NotImplementedError

    def is_loaded(self, name: str, runner: SubprocessRunner) -> bool:  # pragma: no cover
        raise NotImplementedError

    def is_enabled(self, name: str, runner: SubprocessRunner) -> bool:  # pragma: no cover
        """是否被服务管理器标记为启用（区别于 is_loaded 的"当前已加载/激活"）。"""
        raise NotImplementedError

    def main_pid(self, name: str, runner: SubprocessRunner) -> int | None:  # pragma: no cover
        """监管对象的主 PID（用于校验进程确实由本单元拉起）。"""
        raise NotImplementedError

    def _content_is_legacy(self, path: Path) -> bool:  # pragma: no cover
        raise NotImplementedError


class MacLaunchdBackend(AutostartBackend):
    platform = PLATFORM_MACOS

    def unit_path(self, name: str) -> Path:
        return launchd_plist_path(name)

    def render(self, name: str, **kwargs: Any) -> bytes:
        import plistlib

        plist = build_launchd_plist(name, **kwargs)
        return plistlib.dumps(plist, fmt=plistlib.FMT_XML, sort_keys=False)

    def _content_is_legacy(self, path: Path) -> bool:
        import plistlib

        try:
            data = plistlib.loads(path.read_bytes())
        except Exception:  # noqa: BLE001
            return False
        return is_legacy_program_arguments(list(data.get("ProgramArguments", [])))

    def _domain(self) -> str:
        # 评审-组5：os.getuid 仅 Unix；守卫在构造处而非调用处，直接构造/测试
        # 路径不再 AttributeError（生产由 select_backend 平台门禁拦截）
        uid = getattr(os, "getuid", lambda: 0)()
        return f"gui/{uid}"

    def _target(self, name: str) -> str:
        return f"{self._domain()}/{launchd_label(name)}"

    def enable(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        path = self.unit_path(name)
        domain = self._domain()
        target = self._target(name)
        # 清除历史持久 disable，再清旧实例，最后 bootstrap（登录即随 LaunchAgent 加载）。
        ren = runner(["launchctl", "enable", target], capture_output=True)
        boot = runner(["launchctl", "bootout", target], capture_output=True)
        # BUG-549 / issue #2：bootout 卸载与 bootstrap 之间存在瞬态竞态，launchctl
        # 偶发返回 error 5（I/O error，实机 macOS 27 复现），原样重试即过；不重试
        # 会让 gateway 停在「单元未加载 + 进程已停」的下线窗口。
        bsp = runner(["launchctl", "bootstrap", domain, str(path)], capture_output=True)
        for _attempt in range(2):
            if bsp.returncode == 0:
                break
            time.sleep(1.0)
            bsp = runner(["launchctl", "bootstrap", domain, str(path)], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["launchctl", "enable", target], ren.returncode, ren.stdout or "", ren.stderr or ""
            ),
            CmdOutcome(
                ["launchctl", "bootout", target],
                boot.returncode,
                boot.stdout or "",
                boot.stderr or "",
            ),
        ]
        outcomes.append(
            CmdOutcome(
                ["launchctl", "bootstrap", domain, str(path)],
                bsp.returncode,
                bsp.stdout or "",
                bsp.stderr or "",
            )
        )
        # bootout 对"可能不存在的旧实例"非零属预期；成败看 enable+bootstrap 与
        # 执行后 loaded+enabled（BUG-152）。
        ok = (
            ren.returncode == 0
            and bsp.returncode == 0
            and self.is_loaded(name, runner)
            and self.is_enabled(name, runner)
        )
        return outcomes, ok

    def disable(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        target = self._target(name)
        # launchctl disable 持久化禁用（下次登录不再自动加载），bootout 立即停止。
        dis = runner(["launchctl", "disable", target], capture_output=True)
        res = runner(["launchctl", "bootout", target], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["launchctl", "disable", target], dis.returncode, dis.stdout or "", dis.stderr or ""
            ),
            CmdOutcome(
                ["launchctl", "bootout", target], res.returncode, res.stdout or "", res.stderr or ""
            ),
        ]
        # bootout 对未加载单元非零可忽略；必须 disable 成功且最终未启用、未加载。
        ok = (
            dis.returncode == 0
            and not self.is_enabled(name, runner)
            and not self.is_loaded(name, runner)
        )
        return outcomes, ok

    def restart(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        target = self._target(name)
        # kickstart -k：先终止再在监督下重新拉起，全程由 launchd 保证单一进程
        # （BUG-191），不会出现 stop 杀掉后 KeepAlive 抢救与 detached 抢锁。
        res = runner(["launchctl", "kickstart", "-k", target], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["launchctl", "kickstart", "-k", target],
                res.returncode,
                res.stdout or "",
                res.stderr or "",
            )
        ]
        ok = res.returncode == 0 and self.is_loaded(name, runner)
        return outcomes, ok

    def start(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        target = self._target(name)
        # kickstart 不带 -k：仅启动未在跑的单元；对**已在跑**的单元是 no-op（进程不
        # 换新），调用方如需换新须用 restart（kickstart -k）（BUG-614），由 launchd
        # 保证单一进程（IMP-059.03：enabled 未运行时经监督器拉起，不 detached 出第二个）。
        res = runner(["launchctl", "kickstart", target], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["launchctl", "kickstart", target],
                res.returncode,
                res.stdout or "",
                res.stderr or "",
            )
        ]
        ok = res.returncode == 0 and self.is_loaded(name, runner)
        return outcomes, ok

    def uninstall(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        outcomes, disabled_ok = self.disable(name, runner)
        if not disabled_ok:
            # disable 失败则保留 plist，便于重试清理（BUG-158）。
            return outcomes, False
        target = self._target(name)
        # 先确认已 bootout，再清持久 disable 覆盖并删 plist。
        # 不可在 enable 清覆盖后再用 is_loaded 判定——假 runner / 探测噪声会假阳，
        # 导致文件已删却报失败，上层 install 又把孤儿写回（BUG-163）。
        if self.is_loaded(name, runner):
            return outcomes, False
        runner(["launchctl", "enable", target], capture_output=True)
        path = self.unit_path(name)
        if path.is_file():
            path.unlink()
        return outcomes, not path.is_file()

    def is_loaded(self, name: str, runner: SubprocessRunner) -> bool:
        res = runner(["launchctl", "print", self._target(name)], capture_output=True)
        return res.returncode == 0

    def enabled_state(self, name: str, runner: SubprocessRunner) -> bool | None:
        """已加载时看 print 的 disabled 字段；未加载时查 print-disabled（BUG-153）。"""
        import re

        target = self._target(name)
        try:
            res = runner(["launchctl", "print", target], capture_output=True)
            if res.returncode == 0:
                return "disabled = true" not in (res.stdout or "")
            # 未加载：读 gui/$UID 的持久 disable 覆盖表。
            domain = self._domain()
            dis = runner(["launchctl", "print-disabled", domain], capture_output=True)
            if dis.returncode != 0:
                return None
            label = launchd_label(name)
            out = dis.stdout or ""
            m = re.search(rf'"{re.escape(label)}"\s*=>\s*(enabled|disabled)', out)
            if m:
                return m.group(1) == "enabled"
            # 未出现在 disabled 列表 → 未被持久 disable，视为仍启用（BUG-153）。
            return True
        except Exception:  # noqa: BLE001
            return None

    def is_enabled(self, name: str, runner: SubprocessRunner) -> bool:
        return self.enabled_state(name, runner) is True

    def main_pid(self, name: str, runner: SubprocessRunner) -> int | None:
        import re

        res = runner(["launchctl", "print", self._target(name)], capture_output=True)
        m = re.search(r"pid\s*=\s*(\d+)", res.stdout or "")
        return int(m.group(1)) if m else None

    def loaded_main_pid(self, name: str, runner: SubprocessRunner) -> tuple[bool, int | None]:
        """单次 ``launchctl print`` 同时判定加载态与主 PID。

        返回 ``(loaded, pid)``：``print`` 非零退出 → ``(False, None)``（未加载或不可读，
        调用方不得据此推断 PID）；成功但输出无 pid → ``(True, None)``。两个字段来自
        同一份输出，避免两次探测之间状态变化或第二次失败被误当作「无 PID」。
        """
        import re

        res = runner(["launchctl", "print", self._target(name)], capture_output=True)
        if res.returncode != 0:
            return False, None
        m = re.search(r"pid\s*=\s*(\d+)", res.stdout or "")
        return True, int(m.group(1)) if m else None


class SystemdUserBackend(AutostartBackend):
    platform = PLATFORM_LINUX  # WSL 复用

    def unit_path(self, name: str) -> Path:
        return systemd_unit_path(name)

    def render(self, name: str, **kwargs: Any) -> str:
        return build_systemd_unit(name, **kwargs)

    def _content_is_legacy(self, path: Path) -> bool:
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("ExecStart="):
                return is_legacy_exec_start(line[len("ExecStart=") :])
        return False

    def enable(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        unit = systemd_unit_name(name)
        reload_ = runner(["systemctl", "--user", "daemon-reload"], capture_output=True)
        enable = runner(["systemctl", "--user", "enable", "--now", unit], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["systemctl", "--user", "daemon-reload"],
                reload_.returncode,
                reload_.stdout or "",
                reload_.stderr or "",
            ),
            CmdOutcome(
                ["systemctl", "--user", "enable", "--now", unit],
                enable.returncode,
                enable.stdout or "",
                enable.stderr or "",
            ),
        ]
        # 须命令成功且最终既 active 又 enabled（BUG-152）；不可仅凭 is-active。
        ok = (
            reload_.returncode == 0
            and enable.returncode == 0
            and self.is_loaded(name, runner)
            and self.is_enabled(name, runner)
        )
        return outcomes, ok

    def disable(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        unit = systemd_unit_name(name)
        res = runner(["systemctl", "--user", "disable", "--now", unit], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["systemctl", "--user", "disable", "--now", unit],
                res.returncode,
                res.stdout or "",
                res.stderr or "",
            )
        ]
        # 须命令成功且最终既非 active 也非 enabled（BUG-152）。
        ok = (
            res.returncode == 0
            and not self.is_loaded(name, runner)
            and not self.is_enabled(name, runner)
        )
        return outcomes, ok

    def restart(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        unit = systemd_unit_name(name)
        # systemctl restart 在监督下停+起，全程单一进程（BUG-191），不会与 detached
        # spawn 抢锁。
        res = runner(["systemctl", "--user", "restart", unit], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["systemctl", "--user", "restart", unit],
                res.returncode,
                res.stdout or "",
                res.stderr or "",
            )
        ]
        ok = res.returncode == 0 and self.is_loaded(name, runner)
        return outcomes, ok

    def start(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        unit = systemd_unit_name(name)
        # systemctl --user start 在监督下拉起（IMP-059.03），不与 detached spawn
        # 抢锁产生双进程。
        res = runner(["systemctl", "--user", "start", unit], capture_output=True)
        outcomes = [
            CmdOutcome(
                ["systemctl", "--user", "start", unit],
                res.returncode,
                res.stdout or "",
                res.stderr or "",
            )
        ]
        ok = res.returncode == 0 and self.is_loaded(name, runner)
        return outcomes, ok

    def uninstall(self, name: str, runner: SubprocessRunner) -> tuple[list[CmdOutcome], bool]:
        outcomes, disabled_ok = self.disable(name, runner)
        if not disabled_ok:
            # disable 失败则保留 unit 文件，便于重试（BUG-158）。
            return outcomes, False
        path = self.unit_path(name)
        # reload 失败时须恢复 unit，否则 installed_services 过滤掉缺失文件，
        # 第二次 uninstall 不再执行 reload 却假报成功（BUG-161）。
        saved: bytes | None = None
        if path.is_file():
            saved = path.read_bytes()
            path.unlink()
        # 先删单元文件，再 daemon-reload 让 systemd 忘掉已删除的单元。
        # reload 结果必须收集并计入成败（BUG-144）。
        rel = runner(["systemctl", "--user", "daemon-reload"], capture_output=True)
        outcomes.append(
            CmdOutcome(
                ["systemctl", "--user", "daemon-reload"],
                rel.returncode,
                rel.stdout or "",
                rel.stderr or "",
            )
        )
        if rel.returncode != 0:
            if saved is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(saved)
            return outcomes, False
        return outcomes, (not path.is_file() and not self.is_loaded(name, runner))

    def is_loaded(self, name: str, runner: SubprocessRunner) -> bool:
        unit = systemd_unit_name(name)
        res = runner(["systemctl", "--user", "is-active", unit], capture_output=True)
        return res.returncode == 0

    def enabled_state(self, name: str, runner: SubprocessRunner) -> bool | None:
        """enabled 三态：True/False 已核实，None 查询失败。"""
        unit = systemd_unit_name(name)
        try:
            res = runner(["systemctl", "--user", "is-enabled", unit], capture_output=True)
        except Exception:  # noqa: BLE001
            return None
        if res.returncode != 0:
            return None
        out = (res.stdout or "").strip()
        if out in ("enabled", "enabled-runtime"):
            return True
        if out in ("disabled", "static", "indirect", "masked"):
            return False
        return None

    def is_enabled(self, name: str, runner: SubprocessRunner) -> bool:
        return self.enabled_state(name, runner) is True

    def main_pid(self, name: str, runner: SubprocessRunner) -> int | None:
        unit = systemd_unit_name(name)
        res = runner(
            ["systemctl", "--user", "show", unit, "--value", "-p", "MainPID"],
            capture_output=True,
        )
        try:
            pid = int((res.stdout or "0").strip())
        except ValueError:
            return None
        return pid or None


def select_backend(plat: str | None = None) -> AutostartBackend:
    """按平台选择后端；不支持的平台抛 :class:`AutostartError`。"""
    plat = plat or detect_platform()
    if plat == PLATFORM_MACOS:
        return MacLaunchdBackend()
    if plat in (PLATFORM_LINUX, PLATFORM_WSL):
        if not systemd_available():
            raise AutostartError(
                "当前 Linux/WSL 未检测到可用的 systemd user manager；"
                "请确认 systemd 已启用（WSL 需 /etc/wsl.conf 设置 [boot] systemd=true）"
            )
        return SystemdUserBackend()
    raise AutostartError(
        f"自启动暂不支持平台 {plat!r}（仅 macOS / Linux / WSL；Windows 请用任务计划程序，"
        "参考 docs/autostart.md）"
    )


# ---- 安装参数封装 ----------------------------------------------------------


@dataclass
class UnitGen:
    """单条单元生成结果。"""

    name: str
    path: Path
    legacy: bool = False


@dataclass
class InstallResult:
    platform: str
    services: list[str]
    written: list[UnitGen] = field(default_factory=list)
    legacy_detected: list[str] = field(default_factory=list)
    enabled: bool = False
    enable_ok: bool = True
    enable_outcomes: list[CmdOutcome] = field(default_factory=list)
    linger_attempted: bool = False
    linger_ok: bool = False
    wsl_windows_script: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class OpResult:
    """enable/disable/uninstall 的聚合结果（含真实成败，供 CLI 决定退出码）。"""

    outcomes: list[CmdOutcome] = field(default_factory=list)
    success: bool = True


# ---- 已安装服务清单（manifest）---------------------------------------------
# install 写入 run/autostart.json 记录实际安装的服务；enable/disable/uninstall/
# check 以"实际已安装"为准，而非按当前配置推导，避免配置漂移导致集合不一致（BUG-149）。
MANIFEST_FILENAME = "autostart.json"


def _manifest_path(ws: Workspace) -> Path:
    return ws.run / MANIFEST_FILENAME


def write_manifest(ws: Workspace, services: list[str]) -> None:
    import json

    from local_webpage_access.atomic_io import atomic_write_text

    p = _manifest_path(ws)
    atomic_write_text(
        p,
        json.dumps({"version": 1, "services": list(services)}, ensure_ascii=False, indent=2) + "\n",
    )


def read_manifest(ws: Workspace) -> list[str] | None:
    import json

    p = _manifest_path(ws)
    if not p.is_file():
        return None
    try:
        return list(json.loads(p.read_text(encoding="utf-8")).get("services", []))
    except Exception:  # noqa: BLE001
        return None


def _clear_manifest(ws: Workspace) -> None:
    p = _manifest_path(ws)
    if p.is_file():
        p.unlink()


def installed_services(ws: Workspace, backend: AutostartBackend | None = None) -> list[str]:
    """实际已安装的服务：以磁盘单元文件为准（BUG-168）。

    manifest 记录「上次有意安装」集合，供差量缩减等参考；探测时若仍以
    manifest 为 candidates，会屏蔽磁盘上的孤儿单元，导致 status/disable/
    uninstall/重复 install 均无法管理它们。
    """
    if backend is None:
        backend = select_backend()
    # 始终扫描磁盘：manifest 外孤儿也须纳入管理（BUG-168）
    return [s for s in ALL_SERVICES if backend.unit_path(s).is_file()]


def owned_services(ws: Workspace, backend: AutostartBackend | None = None) -> list[str]:
    """批量变更允许操作的服务：磁盘单元必须明确指向当前工作区。"""
    if backend is None:
        backend = select_backend()
    return [
        name
        for name in installed_services(ws, backend)
        if unit_points_to_workspace(backend, name, ws.root)
    ]


def unit_workspace_ownership(
    backend: AutostartBackend, name: str, ws_root: Path
) -> Ownership:
    """区分明确属于其他工作区与无法解析的旧版/损坏单元。"""
    path = backend.unit_path(name)
    ws_resolved = Path(ws_root).resolve()
    try:
        if path.suffix == ".plist":
            import plistlib

            data = plistlib.loads(path.read_bytes())
            workdir = data.get("WorkingDirectory")
            if not workdir:
                return Ownership.UNKNOWN
            return (
                Ownership.OURS
                if Path(str(workdir)).resolve() == ws_resolved
                else Ownership.FOREIGN
            )
        text = path.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        return Ownership.UNKNOWN
    for line in text.splitlines():
        if line.startswith("WorkingDirectory="):
            value = _decode_systemd_path(line.split("=", 1)[1])
            return (
                Ownership.OURS
                if Path(value).resolve() == ws_resolved
                else Ownership.FOREIGN
            )
    return Ownership.UNKNOWN


def unit_points_to_workspace(
    backend: AutostartBackend, name: str, ws_root: Path
) -> bool:
    """仅明确指向本工作区才返回真；未知单元在普通操作中保持保守拒绝。"""
    return unit_workspace_ownership(backend, name, ws_root) is Ownership.OURS


def _install_render_kwargs(
    name: str, python_exe: str, ws_root: Path, caddy_dir: str | None
) -> dict[str, Any]:
    if detect_platform() == PLATFORM_MACOS:
        return {
            "python_exe": python_exe,
            "workspace_root": ws_root,
            "caddy_dir": caddy_dir,
            "keep_alive": True,
        }
    return {
        "python_exe": python_exe,
        "workspace_root": ws_root,
        "caddy_dir": caddy_dir,
    }


def _prepare_daemon_for_supervision(ws: Workspace) -> None:
    """置 ``enabled=True`` 但**保留现有 pid**（BUG-146：不可覆盖为 0）。

    前台 ``_main()`` 读 ``run/daemon.json`` 的 ``enabled`` 决定是否运行 watcher。
    若已有 detached daemon 在跑（enabled=True 且有 pid），完全不动——避免把真实
    pid 覆盖成 0，破坏 ``is_running`` 与 ``lwa daemon off``。前台 ``_main()`` 抢到
    锁后会回写自身 pid（见 daemon._main）。受控迁移（停 detached、让监管进程接管）
    由 :func:`enable` 负责，而非安装期。
    """
    from local_webpage_access import daemon as daemon_mod

    try:
        prev = daemon_mod.read_state(ws)
        if prev and prev.enabled and prev.pid:
            return  # detached 已在跑：保留其 pid，不动
        poll = prev.poll_interval if prev else daemon_mod.DEFAULT_POLL_INTERVAL
        daemon_mod.write_state(
            ws,
            daemon_mod.DaemonState(
                enabled=True,
                poll_interval=poll,
                pid=prev.pid if prev else None,
            ),
        )
    except Exception:  # noqa: BLE001
        pass


def _migrate_detached_for_supervision(
    ws: Workspace,
    config: Config,
    name: str,
    *,
    runner: SubprocessRunner = _default_runner,
) -> bool:
    """受控迁移（BUG-146/147）：停掉 detached 进程，让监管进程持锁/绑端口。

    仅在对应 detached 服务确实在跑时停止它——监管单元随后启动的前台入口会抢锁/
    绑端口并回写自身 pid。gateway 由 ``start_gateway`` 幂等管理，无需迁移（恒 True）。

    返回 ``False`` 表示存在 detached 进程但未能停止（旧锁/端口未释放），此时监管
    入口无法真正接管——调用方应判为 enable 失败，而非静默继续（BUG-146）。
    """
    if name not in ("daemon", "manager"):
        return True
    # issue #3（enable 幂等）：先查监管模式--单元已加载/启用说明进程由
    # systemd/launchd 在管，而 is_running()（enabled+pid+锁+心跳）无法区分监管
    # 进程与 detached 进程，会误停已监管服务（2-3s 中断 + 能力探针 25-30s 假红）。
    # 仅裸进程模式才需要受控迁移。
    if service_supervision_mode(name, runner=runner) != SERVICE_MODE_BARE:
        return True  # 已由监督器在管：不再 stop（enable 幂等，issue #3）
    try:
        if name == "daemon":
            from local_webpage_access import daemon as daemon_mod

            if not daemon_mod.is_running(ws):
                return True
            return bool(daemon_mod.stop_daemon(ws))
        from local_webpage_access.manager_service import (
            manager_status,
            stop_manager,
        )

        st = manager_status(ws, config)
        if not (isinstance(st, dict) and st.get("running")):
            return True
        return bool(stop_manager(ws))
    except Exception:  # noqa: BLE001 — 探测/停止异常同样无法保证接管
        return False


def _gateway_enable_fail_safe(ws: Workspace, config: Config) -> str:
    """gateway 单元启用失败时的兜底（BUG-549 / issue #2）。

    launchd enable 的 bootout 已把在跑的 gateway master 停掉，bootstrap 再失败
    （error 5 等）会留下「别名入口 :8080 下线」窗口。用户意图仍为 enabled 时以
    detached 方式拉回 master（下次 enable 成功后由监督器接管）；拉不起也给出
    明确恢复命令，而不是只报失败。返回提示文案，供 notes/结果展示。
    """
    from local_webpage_access.service_intent import INTENT_ENABLED, service_intent

    try:
        if service_intent(ws, config).gateway != INTENT_ENABLED:
            return (
                "⚠️ gateway 单元启用失败（进程可能已停）；"
                "恢复监管请重试 lwa autostart enable"
            )
        from local_webpage_access.gateway_service import start_gateway

        try:
            start_gateway(ws, config)
            return (
                "⚠️ gateway 单元启用失败，已兜底以 detached 方式拉起 master"
                "（admin :2019 在线）；恢复监管请重试 lwa autostart enable"
            )
        except Exception as exc:  # noqa: BLE001
            return (
                f"⚠️ gateway 单元启用失败，且兜底拉起失败（{exc}）；"
                "请手动执行 lwa gateway on"
            )
    except Exception:  # noqa: BLE001 - 兜底路径不得抛出
        return "⚠️ gateway 单元启用失败（进程可能已停）；请重试 lwa autostart enable 或 lwa gateway on"


def resolve_with_caddy(config: Config, with_caddy: bool | None) -> bool:
    """IMP-061：``with_caddy`` 三态解析——None 时 caddy 在用即纳入（缺省安全）。

    旧命令 ``--with-caddy``（True）与 ``--no-with-caddy``（False）语义不变。
    """
    if with_caddy is None:
        return config.staticGateway == "caddy"
    return bool(with_caddy)


def install(
    ws: Workspace,
    config: Config,
    *,
    with_caddy: bool | None = None,
    enable: bool = True,
    linger: bool | None = None,
    python_exe: str | None = None,
    preserve_installed: bool = False,
    allow_foreign_overwrite: bool = False,
    allow_unknown_units: bool = False,
    moved_from: Path | None = None,
    services: list[str] | None = None,
    runner: SubprocessRunner = _default_runner,
) -> InstallResult:
    """生成（并可选启用）自启动单元。

    IMP-061 缺省值反转（缺省安全、显式退出）：

    * ``with_caddy=None``（缺省）：``staticGateway=caddy`` 时 gateway 单元
      **默认纳入**；``--no-with-caddy`` 显式排除；旧命令 ``--with-caddy``
      行为不变；
    * ``linger=None``（缺省）：Linux/WSL 默认**尝试** enable-linger，失败仅
      WARN 不失败；``--no-linger`` 显式跳过；旧命令 ``--linger`` 行为不变。

    ``services`` 显式指定目标服务，覆盖根据当前配置推导出的集合。
    ``preserve_installed=True`` 时并入磁盘上已安装的服务（含 gateway），
    避免 repair 把既有单元当 orphan 卸载（BUG-384）。``with_caddy`` 只控制
    是否**新增** gateway，不表示“是否保留”。``enable=True`` 时仅启用
    ``select_services`` 目标集合；保留但不在目标内的单元会 disable（BUG-389）。
    """
    from local_webpage_access.visibility_runtime import assert_workspace_startable

    assert_workspace_startable(ws, config)
    # IMP-036 / BUG-260：仅 WSL + /mnt/<drive> 时 autostart 写路径 fail-closed
    from local_webpage_access.platform_support import (
        PlatformSupportReport,
        assert_writable_workspace_allowed,
    )

    plat = detect_platform()
    try:
        assert_writable_workspace_allowed(
            ws.root,
            report=PlatformSupportReport(platform=plat),
        )
    except SystemExit as exc:
        msg = exc.code if isinstance(exc.code, str) else str(exc)
        raise AutostartError(
            msg
            or (
                "工作区位于 /mnt/<drive>（Windows 文件系统），autostart 写路径已阻断；"
                "请迁移到 Linux 文件系统（如 ~/lwa）后再执行 lwa autostart install"
            )
        ) from exc
    backend = select_backend(plat)
    installed = installed_services(ws, backend)
    ownerships = {
        name: unit_workspace_ownership(backend, name, ws.root) for name in installed
    }
    rebindable = {
        name
        for name, ownership in ownerships.items()
        if ownership is Ownership.FOREIGN
        and moved_from is not None
        and unit_workspace_ownership(backend, name, moved_from) is Ownership.OURS
    }
    foreign = [
        name
        for name, ownership in ownerships.items()
        if (ownership is Ownership.FOREIGN and name not in rebindable)
        or (ownership is Ownership.UNKNOWN and not allow_unknown_units)
    ]
    if foreign and not allow_foreign_overwrite:
        raise AutostartError(
            "检测到其他工作区的自启动单元（"
            + "、".join(foreign)
            + "），已停止安装以避免覆盖或停用其服务；请先核对单元归属并处理原工作区"
        )
    # IMP-061：with_caddy=None → caddy 在用即纳入；linger=None → 默认尝试
    # （None=False 会把"缺省尝试"折叠成 False，故用 is not False 判定）
    effective_with_caddy = resolve_with_caddy(config, with_caddy)
    effective_linger = linger is not False
    if services is not None:
        # W09-B20/BUG-1285：恢复/重建旧自启时精确还原记录的服务集合，
        # 不由当前配置重新推导（避免多装 manager/gateway）。
        requested = {str(item) for item in services}
        unknown = requested.difference(ALL_SERVICES)
        if unknown:
            raise AutostartError("自启清单包含未知服务：" + ", ".join(sorted(unknown)))
        target_services = [name for name in ALL_SERVICES if name in requested]
    else:
        target_services = select_services(config, with_caddy=effective_with_caddy)
    services = list(target_services)
    permitted_installed = [
        name
        for name in installed
        if ownerships[name] is Ownership.OURS
        or (ownerships[name] is Ownership.UNKNOWN and allow_unknown_units)
        or name in rebindable
    ]
    if preserve_installed:
        services = [s for s in ALL_SERVICES if s in set(services) | set(permitted_installed)]
    py = python_exe or sys.executable
    caddy_dir = _resolve_caddy_dir() if config.staticGateway == "caddy" else None
    ws_root = ws.root

    written: list[UnitGen] = []
    legacy_detected: list[str] = []
    # 缩减服务集合时差量卸载被移除的单元，避免 manifest 外孤儿（BUG-163）。
    # preserve_installed 时 services 已含 prev，orphans 为空。
    prev_installed = permitted_installed
    orphans = [s for s in prev_installed if s not in services]
    orphan_outcomes: list[CmdOutcome] = []
    orphan_ok = True
    for name in orphans:
        outs, _ok = backend.uninstall(name, runner)
        orphan_outcomes.extend(outs)
        # 以单元文件是否仍在为准：文件已删即视为清理成功（BUG-163）。
        if backend.unit_path(name).is_file():
            orphan_ok = False
            if name not in services:
                services = list(services) + [name]

    for name in services:
        legacy = backend.is_legacy(name)
        if legacy:
            legacy_detected.append(name)
        kwargs = _install_render_kwargs(name, py, ws_root, caddy_dir)
        content = backend.render(name, **kwargs)
        path = backend.write_unit(name, content)
        written.append(UnitGen(name=name, path=path, legacy=legacy))

    (ws_root / "logs").mkdir(parents=True, exist_ok=True)
    # 记录实际安装的服务清单，供 enable/disable/uninstall/check 以"已安装"为准（BUG-149）。
    # 去重并保持 ALL_SERVICES 顺序。
    services = [s for s in ALL_SERVICES if s in services]
    write_manifest(ws, services)

    result = InstallResult(
        platform=plat,
        services=services,
        written=written,
        legacy_detected=legacy_detected,
    )
    result.enable_outcomes.extend(orphan_outcomes)
    if orphans and not orphan_ok:
        result.notes.append(
            "⚠️ 缩减安装时未能卸载旧服务："
            + ", ".join(s for s in orphans if s in services)
            + "；请手动 lwa autostart uninstall 后重试"
        )

    if enable:
        result.enabled = True
        all_ok = orphan_ok
        # 仅启用配置目标集合；preserve 的残留单元只改写路径并 disable，
        # 避免 config 已关闭的 gateway/manager 被重新启用形成崩溃循环（BUG-389）。
        enable_names = set(target_services)
        # 仅在真正启用时置 daemon enabled；--no-enable 不得污染运行意图（BUG-160）。
        if "daemon" in enable_names:
            _prepare_daemon_for_supervision(ws)
        for name in services:
            if name not in enable_names:
                outs, ok = backend.disable(name, runner)
                result.enable_outcomes.extend(outs)
                if not ok:
                    all_ok = False
                result.notes.append(f"保留但未启用 {name}（当前配置未纳入该服务）")
                continue
            # 受控迁移：停 detached 进程，让监管进程持锁/绑端口并回写自身 pid（BUG-146/147）。
            # 迁移失败（旧进程未停）必须计入失败，且不得再加载单元（BUG-146/159）。
            if not _migrate_detached_for_supervision(ws, config, name, runner=runner):
                all_ok = False
                result.enable_outcomes.append(
                    CmdOutcome(
                        ["(migrate)", name],
                        1,
                        "",
                        f"detached {name} 未能停止，监管进程可能无法持锁/绑端口",
                    )
                )
                result.notes.append(
                    f"⚠️ 迁移 detached {name} 失败（旧进程未停止）；"
                    "请手动停掉旧进程后重试 lwa autostart install/enable"
                )
                continue
            outs, ok = backend.enable(name, runner)
            result.enable_outcomes.extend(outs)
            all_ok = all_ok and ok
            if not ok and name == "gateway":
                # BUG-549 / issue #2：bootout 已停 master，enable 又失败时兜底拉回，
                # 不留别名入口下线窗口。
                result.notes.append(_gateway_enable_fail_safe(ws, config))
        result.enable_ok = all_ok
    elif not orphan_ok:
        result.enable_ok = False

    # WSL：生成 Windows 侧唤醒脚本（发行版不会随 Windows 开机自动起）。
    if plat == PLATFORM_WSL:
        result.wsl_windows_script = render_wsl_windows_script(ws, config)
        result.notes.append(
            "WSL：发行版不会随 Windows 开机自动启动，需在 Windows 侧注册登录任务"
            "（见下方脚本或 docs/autostart.md）运行本工具。"
        )

    if effective_linger and plat in (PLATFORM_LINUX, PLATFORM_WSL):
        result.linger_attempted = True
        result.linger_ok = enable_linger(runner=runner)
        if not result.linger_ok:
            result.notes.append(
                "enable-linger 失败（可能需要 polkit/管理员）；登出后 user 服务会停止，"
                "请手动执行：sudo loginctl enable-linger $USER"
            )

    if caddy_dir is None and config.staticGateway == "caddy":
        result.notes.append(
            "未在 PATH 中找到 caddy；已写入 PATH 环境变量，但若 caddy 装在非标准目录，"
            "gateway 监管进程可能起不来（BUG-139）。请确认 caddy 可被监管环境的 PATH 命中。"
        )
    return result


# ---- enable / disable / uninstall / status --------------------------------


def _resolve_scope(
    installed: list[str], services: list[str] | None, *, action: str
) -> tuple[list[str] | None, OpResult | None]:
    """BUG-647：解析按服务限定的操作范围；非法/未安装时返回失败的 OpResult。"""
    if services is None:
        return None, None
    valid = ("manager", "daemon", "gateway")
    unknown = [s for s in services if s not in valid]
    if unknown:
        return None, OpResult(
            [
                CmdOutcome(
                    ["(scope)", *services],
                    1,
                    "",
                    f"未知服务 {','.join(unknown)}（可选：manager/daemon/gateway）",
                )
            ],
            False,
        )
    missing = [s for s in services if s not in installed]
    if missing:
        return None, OpResult(
            [
                CmdOutcome(
                    ["(scope)", *services],
                    1,
                    "",
                    f"未安装自启动单元：{','.join(missing)}；请先 lwa autostart install",
                )
            ],
            False,
        )
    selected = list(dict.fromkeys(services))
    return selected, None


def enable(
    ws: Workspace,
    config: Config,
    *,
    services: list[str] | None = None,
    runner: SubprocessRunner = _default_runner,
) -> OpResult:
    """启用**实际已安装**的单元，并做受控迁移；返回含真实成败的 :class:`OpResult`。

    BUG-647：``services`` 提供时只操作指定服务（须已安装），保留其他服务的
    原启用状态——用于单服务恢复（如 ``manager off/on`` 之后只恢复 manager），
    避免全局 enable 顺带启用原本停用的其他单元。
    """
    from local_webpage_access.visibility_runtime import assert_workspace_startable

    assert_workspace_startable(ws, config)
    backend = select_backend()
    installed = owned_services(ws, backend)
    selected, scope_error = _resolve_scope(installed, services, action="enable")
    if scope_error is not None:
        return scope_error
    names = installed if selected is None else selected
    outcomes: list[CmdOutcome] = []
    all_ok = True
    if "daemon" in names:
        _prepare_daemon_for_supervision(ws)
    for name in names:
        if not _migrate_detached_for_supervision(ws, config, name, runner=runner):
            all_ok = False
            outcomes.append(
                CmdOutcome(
                    ["(migrate)", name],
                    1,
                    "",
                    f"detached {name} 未能停止，监管进程可能无法持锁/绑端口",
                )
            )
            # 迁移失败不得再加载单元，否则监管入口抢锁失败且可能形成重启循环（BUG-159）。
            continue
        outs, ok = backend.enable(name, runner)
        outcomes.extend(outs)
        all_ok = all_ok and ok
        if not ok and name == "gateway":
            # BUG-549 / issue #2：bootout 已停 master，enable 又失败时兜底拉回。
            note = _gateway_enable_fail_safe(ws, config)
            outcomes.append(CmdOutcome(["(fail-safe)", "gateway"], 1, note, ""))
    return OpResult(outcomes, all_ok and bool(names))


def disable(
    ws: Workspace,
    config: Config,
    *,
    services: list[str] | None = None,
    runner: SubprocessRunner = _default_runner,
) -> OpResult:
    """停用**实际已安装**的单元（持久 disable）。

    BUG-647：``services`` 提供时只停用指定服务，保留其他服务的原启用状态。
    """
    backend = select_backend()
    installed = owned_services(ws, backend)
    selected, scope_error = _resolve_scope(installed, services, action="disable")
    if scope_error is not None:
        return scope_error
    names = installed if selected is None else selected
    outcomes: list[CmdOutcome] = []
    all_ok = True
    for name in names:
        outs, ok = backend.disable(name, runner)
        outcomes.extend(outs)
        all_ok = all_ok and ok
    return OpResult(outcomes, all_ok)


def uninstall(
    ws: Workspace,
    config: Config,
    *,
    purge_linger: bool = False,
    runner: SubprocessRunner = _default_runner,
) -> OpResult:
    """卸载**实际已安装**的单元（停服务 + 删单元 + 清 manifest）。

    仅在全部单元卸载成功后才清 manifest；失败时保留可重试状态（BUG-158）。
    """
    backend = select_backend()
    services = owned_services(ws, backend)
    outcomes: list[CmdOutcome] = []
    all_ok = True
    for name in services:
        outs, ok = backend.uninstall(name, runner)
        outcomes.extend(outs)
        all_ok = all_ok and ok
    if all_ok:
        _clear_manifest(ws)
    if purge_linger:
        all_ok = disable_linger(runner=runner) and all_ok
    return OpResult(outcomes, all_ok)


def is_service_loaded(name: str, *, runner: SubprocessRunner = _default_runner) -> bool:
    """该服务单元当前是否已加载/激活（按当前平台后端判定）。"""
    try:
        backend = select_backend()
    except AutostartError:
        return False
    try:
        return backend.is_loaded(name, runner)
    except Exception:  # noqa: BLE001
        return False


@dataclass
class CoordinatedResult:
    """``lwa X off`` / 重启协调结果。"""

    note: str | None = None
    ok: bool = True
    #: 仅 ``coordinated_restart`` 使用：True 表示自启动单元已接管重启（监督器保证
    #: 单一进程），调用方不应再 stop+start detached（BUG-191）。
    managed: bool = False


def coordinated_disable(
    ws: Workspace, service_name: str, *, runner: SubprocessRunner = _default_runner
) -> CoordinatedResult:
    """``lwa X off`` 协调（030.b）：若该服务单元已加载，先卸载，避免被立刻拉回。

    返回 :class:`CoordinatedResult`：``note`` 为提示文本（有动作时），``ok`` 表示
    卸载是否真正成功——失败时调用方应警告（KeepAlive/Restart 可能立即拉回进程）。
    """
    try:
        backend = select_backend()
    except AutostartError:
        return CoordinatedResult()
    if not backend.unit_path(service_name).is_file():
        return CoordinatedResult()
    # BUG-890：单元名是用户级全局的，磁盘单元可能属于另一工作区（如生产
    # 工作区）。归属不明时不得停用该单元——否则会借用系统级 unit 把别家
    # 工作区的守护进程停掉；按「非本工作区」返回，调用方走自有进程管理。
    if not unit_points_to_workspace(backend, service_name, ws.root):
        log.info(
            "%s 的自启动单元指向其他工作区，coordinated_disable 跳过（仅处理本工作区进程）",
            service_name,
        )
        return CoordinatedResult()
    try:
        loaded = backend.is_loaded(service_name, runner)
    except Exception:  # noqa: BLE001
        loaded = False
    try:
        enabled = backend.is_enabled(service_name, runner)
    except Exception:  # noqa: BLE001
        enabled = False
    # enabled（即便当前 inactive）或 loaded 都会在下次触发/Restart 时把进程拉回，
    # 必须先 disable——只判 is_loaded 会漏掉"已启用但未激活"的单元（BUG-147）。
    if not (loaded or enabled):
        return CoordinatedResult()
    _outcomes, ok = backend.disable(service_name, runner)
    if ok:
        return CoordinatedResult(
            note=(
                f"已先停用 {service_name} 的自启动单元，避免 KeepAlive/Restart 在 off 后把进程拉回"
                "（重新自启：lwa autostart enable）"
            ),
            ok=True,
        )
    return CoordinatedResult(
        note=(
            f"⚠️ 停用 {service_name} 自启动单元失败，KeepAlive/Restart 可能立即把进程拉回；"
            "请先 `lwa autostart disable` 再停服"
        ),
        ok=False,
    )


def manager_lock_holder_is_orphaned(
    ws: Workspace, *, runner: SubprocessRunner = _default_runner
) -> bool:
    """BUG-1018：确认 manager 状态持有者已脱离本工作区 launchd 当前实例。

    仅在 launchctl 能读取单元、状态 PID 存活且命令行属于本工作区时返回真；
    当前实例 PID 相同、单元不可读、PID 复用或其他平台均返回假，不能把
    探测失败当成可停止的孤儿进程。实际终止仍由 ``stop_manager_internal``
    再校验工作区进程身份。
    """
    try:
        backend = select_backend()
    except AutostartError:
        return False
    if backend.platform != PLATFORM_MACOS or not backend.unit_path("manager").is_file():
        return False
    if not unit_points_to_workspace(backend, "manager", ws.root):
        return False
    from local_webpage_access.manager_service import (
        _manager_pid_matches,
        is_pid_alive,
        read_state,
    )

    state = read_state(ws)
    holder_pid = state.pid if state is not None and state.enabled else None
    if (
        holder_pid is None
        or not is_pid_alive(holder_pid)
        or not _manager_pid_matches(holder_pid, ws)
    ):
        return False
    loaded_main_pid = getattr(backend, "loaded_main_pid", None)
    if loaded_main_pid is None:
        return False
    try:
        # 单次探测取加载态与 PID：不可读/第二次探测失败不得被当成「无 PID」。
        loaded, supervised_pid = loaded_main_pid("manager", runner)
    except Exception:  # noqa: BLE001
        return False
    if not loaded:
        return False
    return supervised_pid != holder_pid


def coordinated_restart(
    ws: Workspace, service_name: str, *, runner: SubprocessRunner = _default_runner
) -> CoordinatedResult:
    """``lwa update`` 重启协调（BUG-191）：若该服务单元已加载/启用，则交监督器重启
    （launchd kickstart -k / systemctl restart），由监督器全程保证单一进程，避免
    stop 杀掉进程后被 KeepAlive/Restart 立即拉回、再与 detached spawn 抢锁产生重复
    watcher/manager。

    返回 :class:`CoordinatedResult`：``managed=True`` 表示自启动已接管重启，调用方
    **不应** 再走 stop+start（否则会额外 detached 出第二个进程）。``managed=False``
    时调用方按原 stop+start 流程处理。
    """
    try:
        backend = select_backend()
    except AutostartError:
        return CoordinatedResult()
    if not backend.unit_path(service_name).is_file():
        return CoordinatedResult()
    # BUG-890：磁盘单元可能属于另一工作区——归属不明时不得经监督器重启，
    # 避免把别家工作区（如生产）的服务重启；按「非本工作区」返回，调用方
    # 走 stop+start 管理自有进程。
    if not unit_points_to_workspace(backend, service_name, ws.root):
        log.info(
            "%s 的自启动单元指向其他工作区，coordinated_restart 跳过（按 stop+start 处理）",
            service_name,
        )
        return CoordinatedResult()
    try:
        loaded = backend.is_loaded(service_name, runner)
    except Exception:  # noqa: BLE001
        loaded = False
    try:
        enabled = backend.is_enabled(service_name, runner)
    except Exception:  # noqa: BLE001
        enabled = False
    if not (loaded or enabled):
        return CoordinatedResult()
    try:
        _outcomes, ok = backend.restart(service_name, runner)
    except Exception:  # noqa: BLE001 — 重启异常则回退 stop+start
        return CoordinatedResult(
            note=(
                f"⚠️ {service_name} 自启动重启异常，已回退 stop+start（KeepAlive/Restart"
                " 可能短暂重复，可稍后 `lwa autostart disable` 后重试）"
            ),
            ok=False,
            managed=False,
        )
    if ok:
        return CoordinatedResult(
            note=f"已通过自启动单元重启 {service_name}（监督器保证单一进程）",
            ok=True,
            managed=True,
        )
    return CoordinatedResult(
        note=(
            f"⚠️ {service_name} 自启动重启失败，回退 stop+start（KeepAlive/Restart 可能短暂重复）"
        ),
        ok=False,
        managed=False,
    )


def coordinated_start(
    ws: Workspace, service_name: str, *, runner: SubprocessRunner = _default_runner
) -> CoordinatedResult:
    """IMP-059.03：拉起"enabled 但意外未运行"的服务时与自启动协调。

    单元已加载/启用 → 交监督器：进程未在跑时 ``start``（systemctl --user start /
    launchctl kickstart），**已在跑**时 ``restart``（BUG-614：kickstart 无 -k /
    systemctl start 对在跑单元是 no-op，不得假报"已拉起"），由监督器保证单一进程；
    ``managed=True`` 时调用方**不应**再 detached spawn（否则监督器与 detached 进程
    抢锁/端口产生双进程）。

    单元不存在或未加载未启用 → ``managed=False``，调用方按 detached
    start_manager/start_daemon/start_gateway 处理。
    """
    try:
        backend = select_backend()
    except AutostartError:
        return CoordinatedResult()
    if not backend.unit_path(service_name).is_file():
        return CoordinatedResult()
    # BUG-890：磁盘单元可能属于另一工作区——归属不明时不得经监督器拉起/重启，
    # 避免跨工作区操作别家（如生产）服务；按「非本工作区」返回，调用方走
    # detached start 管理自有进程。
    if not unit_points_to_workspace(backend, service_name, ws.root):
        log.info(
            "%s 的自启动单元指向其他工作区，coordinated_start 跳过（按 detached 启动处理）",
            service_name,
        )
        return CoordinatedResult()
    try:
        loaded = backend.is_loaded(service_name, runner)
    except Exception:  # noqa: BLE001
        loaded = False
    try:
        enabled = backend.is_enabled(service_name, runner)
    except Exception:  # noqa: BLE001
        enabled = False
    if not (loaded or enabled):
        return CoordinatedResult()
    # BUG-614：单元**已在跑**时 ``launchctl kickstart``（无 -k）/ ``systemctl start``
    # 均为 no-op——进程不换新旧代码，此前却返回 ok=True/managed=True 假报"已拉起"。
    # 已在跑 → 改走 restart（kickstart -k / systemctl restart）真正换新，与
    # coordinated_restart 语义对齐；未在跑 → start（kickstart / systemctl start）。
    try:
        running_pid = backend.main_pid(service_name, runner)
    except Exception:  # noqa: BLE001 — 探测失败按"未知"处理
        running_pid = None
    # systemd 的 is_loaded 即 is-active（active 即视为在跑）；launchd 的 loaded 只表示
    # 单元已加载，需以 MainPID 是否在为准。PID 解析失败而 systemd active 时按在跑计，
    # 宁可 restart 也不假报 start 成功。getattr 兼容无 platform 属性的测试替身后端。
    already_running = running_pid is not None or (
        loaded and getattr(backend, "platform", "") in (PLATFORM_LINUX, PLATFORM_WSL)
    )
    action = backend.restart if already_running else backend.start
    verb = "重启" if already_running else "拉起"
    try:
        _outcomes, ok = action(service_name, runner)
    except Exception as exc:  # noqa: BLE001 — 启动异常则回退 detached start
        return CoordinatedResult(
            note=f"⚠️ {service_name} 自启动单元{verb}异常（{exc}），回退 detached 启动",
            ok=False,
            managed=False,
        )
    if ok:
        return CoordinatedResult(
            note=f"已通过自启动单元{verb} {service_name}（监督器保证单一进程）",
            ok=True,
            managed=True,
        )
    return CoordinatedResult(
        note=f"⚠️ {service_name} 自启动单元{verb}失败，回退 detached 启动",
        ok=False,
        managed=False,
    )


# ---- 首次引导（IMP-061.02）--------------------------------------------------


def _stdin_is_interactive() -> bool:
    """stdin/stdout 是否均为 TTY（Agent/管道/CI 场景零阻塞，IMP-031 同模式）。"""
    import sys

    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except Exception:  # noqa: BLE001 — isatty 异常按非交互处理
        return False


@dataclass
class AutostartOfferResult:
    """init/setup 收尾自启引导结果（消息供 CLI 输出，attempted/ok 决定退出码）。"""

    messages: list[str] = field(default_factory=list)
    attempted: bool = False
    ok: bool | None = None
    services: list[str] = field(default_factory=list)


def recommended_install_cmd(config: Config) -> str:
    """按平台与网关配置给出实证修复命令（§14.1）。"""
    plat = detect_platform()
    if plat in (PLATFORM_LINUX, PLATFORM_WSL):
        if config.staticGateway == "caddy":
            return "lwa autostart install --with-caddy --linger"
        return "lwa autostart install --linger"
    if config.staticGateway == "caddy":
        return "lwa autostart install --with-caddy"
    return "lwa autostart install"


def maybe_offer_autostart_install(
    ws: Workspace,
    config: Config,
    *,
    install_flag: bool | None = None,
    confirm: Callable[[str], bool] | None = None,
    runner: SubprocessRunner = _default_runner,
) -> AutostartOfferResult:
    """IMP-061.02：``lwa init`` / ``lwa setup`` 收尾引导安装自启（缺省安全）。

    * 仅**原生 Linux 且 systemd 可用**时引导（WSL / macOS 行为不变，见 IMP-030）；
    * 交互 TTY：询问 [y/N]（仿 IMP-031 Docker 询问）；非 TTY：打印建议命令，
      **零阻塞**（Agent/脚本场景）；
    * 已装任何自启单元 → 跳过（无需引导）；
    * 不强制安装：拒绝只打印命令，靠 IMP-060 WARN 收敛。
    """
    result = AutostartOfferResult()
    plat = detect_platform()
    if plat != PLATFORM_LINUX:
        return result
    if not systemd_available():
        return result
    try:
        backend = select_backend(plat)
        installed = installed_services(ws, backend)
        own = [s for s in installed if unit_points_to_workspace(backend, s, ws.root)]
        if own:
            result.messages.append("自启动单元已安装（可 `lwa autostart check` 复核完备性）")
            return result
        if installed:
            # BUG-879：单元存在但指向其他工作区——不算「已安装」，继续引导并明确
            # 警示覆盖后果（单元名用户级全局，装本工作区会使另一工作区自启失效）。
            result.messages.append(
                "警告：已安装的自启动单元（"
                + "、".join(installed)
                + "）指向其他工作区，不是当前工作区；为本工作区安装会覆盖同名单元，"
                "另一工作区的自启动将随之失效"
            )
    except AutostartError:
        return result

    cmd = recommended_install_cmd(config)
    if install_flag is False:
        result.messages.append(f"已跳过自启动安装。需要时执行：{cmd}")
        return result

    do_install = install_flag is True
    if install_flag is None:
        if _stdin_is_interactive():
            prompt = (
                "检测到 systemd。是否安装自启动单元（daemon/manager"
                + ("/gateway" if config.staticGateway == "caddy" else "")
                + "，机器重启后自动恢复）？[y/N] "
            )
            foreign_warning = next((m for m in result.messages if m.startswith("警告：")), None)
            if foreign_warning:
                prompt = foreign_warning + "。" + prompt
            if confirm is not None:
                do_install = confirm(prompt)
            else:
                do_install = input(prompt).strip().lower() in {"y", "yes"}
        else:
            result.messages.append(
                f"非交互终端：跳过自启动询问。建议执行 `{cmd}`，"
                "否则服务为裸进程，机器重启后不会自动恢复（lwa doctor 可见 WARN）"
            )
            return result

    if not do_install:
        result.messages.append(f"已跳过自启动安装。需要时执行：{cmd}")
        return result

    result.messages.append(f"执行：{cmd}")
    install_result = install(
        ws,
        config,
        with_caddy=None,
        enable=True,
        linger=None,
        allow_foreign_overwrite=True,
        runner=runner,
    )
    result.attempted = True
    result.ok = install_result.enable_ok
    result.services = install_result.services
    result.messages.append(
        f"自启动已安装并启用（监管服务：{', '.join(install_result.services)}）；"
        "用 `lwa autostart check` 复核完备性"
    )
    for note in install_result.notes:
        result.messages.append(f"提示：{note}")
    return result


# ---- 运行模式标注（IMP-061.03）----------------------------------------------

SERVICE_MODE_SYSTEMD = "systemd 监管"
SERVICE_MODE_LAUNCHD = "launchd 监管"
#: 裸进程：合法但脆弱——机器重启/登出后不会自动恢复（§14 事故形态）
SERVICE_MODE_BARE = "裸进程（重启后不自动恢复）"


def service_supervision_mode(name: str, *, runner: SubprocessRunner = _default_runner) -> str:
    """服务运行模式：自启单元在管 → 监督器；否则裸进程。

    供 ``lwa autostart status`` / ``lwa status`` 标注每个服务的运行模式，
    让"重启后不会自动恢复"的裸进程模式自己可见（IMP-060 的 WARN 互补）。
    """
    try:
        backend = select_backend()
    except AutostartError:
        return SERVICE_MODE_BARE
    if not backend.unit_path(name).is_file():
        return SERVICE_MODE_BARE
    try:
        loaded = backend.is_loaded(name, runner)
    except Exception:  # noqa: BLE001
        loaded = False
    try:
        enabled = backend.is_enabled(name, runner)
    except Exception:  # noqa: BLE001
        enabled = False
    if not (loaded or enabled):
        return SERVICE_MODE_BARE
    plat = detect_platform()
    if plat in (PLATFORM_LINUX, PLATFORM_WSL):
        return SERVICE_MODE_SYSTEMD
    return SERVICE_MODE_LAUNCHD


# ---- linger ----------------------------------------------------------------


def _linger_username() -> str:
    """解析 linger 操作目标用户；永不回退 root（BUG-339）。"""
    user = os.environ.get("USER") or ""
    if not user:
        try:
            user = getpass.getuser()
        except Exception as exc:  # noqa: BLE001
            raise AutostartError(f"无法确定当前用户，拒绝操作 linger：{exc}") from exc
    if not user:
        raise AutostartError("无法确定当前用户，拒绝以 root 操作 linger")
    return user


def enable_linger(*, runner: SubprocessRunner = _default_runner) -> bool:
    """``loginctl enable-linger $USER``（Linux/WSL）。失败返回 False。"""
    if detect_platform() not in (PLATFORM_LINUX, PLATFORM_WSL):
        return False
    user = _linger_username()
    try:
        res = runner(["loginctl", "enable-linger", user], capture_output=True)
        return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def linger_enabled_state(*, runner: SubprocessRunner = _default_runner) -> bool | None:
    """linger 三态：True/False 已核实，None 查询失败。"""
    if detect_platform() not in (PLATFORM_LINUX, PLATFORM_WSL):
        return True  # 非 Linux 无此概念，视为满足
    user = _linger_username()
    try:
        res = runner(
            ["loginctl", "show-user", user, "--value", "-p", "Linger"],
            capture_output=True,
        )
    except Exception:  # noqa: BLE001
        return None
    if res.returncode != 0:
        return None
    value = (res.stdout or "").strip()
    if value == "yes":
        return True
    if value == "no":
        return False
    return None


def linger_enabled(*, runner: SubprocessRunner = _default_runner) -> bool | None:
    """当前用户是否已 enable-linger；查询失败返回 None。"""
    return linger_enabled_state(runner=runner)


def disable_linger(*, runner: SubprocessRunner = _default_runner) -> bool:
    """``loginctl disable-linger $USER``（Linux/WSL）。失败返回 False。"""
    if detect_platform() not in (PLATFORM_LINUX, PLATFORM_WSL):
        return True  # 非 Linux 无此概念
    user = _linger_username()
    try:
        res = runner(["loginctl", "disable-linger", user], capture_output=True)
        return res.returncode == 0
    except Exception:  # noqa: BLE001
        return False


# ---- WSL Windows 唤醒脚本 --------------------------------------------------


def render_wsl_windows_script(ws: Workspace, config: Config) -> str:
    """生成 Windows 侧登录任务用的 PowerShell 脚本（唤醒并**保活**发行版）。

    WSL 发行版不随 Windows 开机自启，且空闲超时（``vmIdleTimeout``，默认 60s）会自动
    关机——单次 ``wsl.exe --exec /bin/true`` 只能短暂唤醒，无法保住 systemd 服务
    （BUG-150）。故脚本运行一个长驻命令（``sleep infinity``）占住发行版，使其不因空闲
    关机；任务计划程序停止/登出时该命令随任务进程结束，发行版才允许空闲关机。
    """
    distro = wsl_distro() or "Ubuntu"
    encoded_distro = _encode_powershell_literal(distro, "WSL 发行版名称")
    return (
        "# lwa WSL 保活脚本（Windows 任务计划程序 → 触发器「登录时」→ 操作「启动程序」\n"
        "#   程序: powershell.exe  参数: -NoProfile -ExecutionPolicy Bypass -File <本文件>）\n"
        "# WSL 发行版不随 Windows 开机自启，且空闲会自动关机；本脚本长驻以保活 systemd。\n"
        "# 停止保活：在任务计划程序里结束本任务（发行版随后可空闲关机）。\n"
        f"$distro = {encoded_distro}\n"
        "wsl.exe -d $distro -- bash -lc 'systemctl --user start lwa-daemon.service "
        "lwa-manager.service lwa-gateway.service 2>/dev/null; exec sleep infinity'\n"
    )


# ---- 完备性检查（§10.5）----------------------------------------------------


@dataclass
class CheckItem:
    category: str
    name: str
    status: str  # ok / warn / fail
    message: str
    detail: str = ""
    fix: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "category": self.category,
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "detail": self.detail,
            "fix": self.fix,
        }


@dataclass
class CheckReport:
    platform: str
    items: list[CheckItem] = field(default_factory=list)

    @property
    def overall(self) -> str:
        if any(i.status == STATUS_FAIL for i in self.items):
            return STATUS_FAIL
        if any(i.status == STATUS_WARN for i in self.items):
            return STATUS_WARN
        return STATUS_OK

    @property
    def exit_code(self) -> int:
        if self.overall == STATUS_FAIL:
            return EXIT_INCOMPLETE
        if self.overall == STATUS_WARN:
            return EXIT_OK  # warn 不阻断
        return EXIT_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "overall": self.overall,
            "items": [i.to_dict() for i in self.items],
        }


def _python_version_ok(python_exe: str) -> tuple[bool, str]:
    """单元内解释器是否 ≥3.13 且可 import lwa。"""
    if not Path(python_exe).exists() and not shutil.which(python_exe):
        return False, f"解释器路径不存在：{python_exe}"
    try:
        res = subprocess.run(
            [
                python_exe,
                "-c",
                "import json,sys;print(json.dumps(list(sys.version_info[:2])))",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"执行解释器失败：{exc}"
    if res.returncode != 0:
        return False, "解释器无法执行"
    try:
        parsed = json.loads(res.stdout.strip())
    except Exception:  # noqa: BLE001
        return False, f"无法解析版本：{res.stdout!r}"
    if (
        not isinstance(parsed, list)
        or len(parsed) != 2
        or any(type(part) is not int for part in parsed)
    ):
        return False, f"无法解析版本：{res.stdout!r}"
    major, minor = parsed
    if (major, minor) < (3, 13):
        return False, f"Python {major}.{minor} < 3.13"
    try:
        imp = subprocess.run(
            [python_exe, "-c", "import local_webpage_access"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"import 检查失败：{exc}"
    if imp.returncode != 0:
        return False, "该解释器无法 import local_webpage_access（lwa 未装到该环境）"
    return True, f"Python {major}.{minor}，可 import lwa"



def _unescape_systemd_args(args: list[str]) -> list[str]:
    """评审-组5：systemd 单元写侧把 ``%`` 转成 ``%%``（BUG-338），读侧原先不
    反转义——工作区路径含 ``%`` 时 check 误报"单元工作区≠当前工作区"。
    ExecStart 各参数按 systemd 规范还原 ``%%``→``%``、``$$``→``$``。
    """
    return [a.replace("%%", "%").replace("$$", "$") for a in args]

def _extract_workspace_from_unit(name: str, plat: str) -> str | None:
    """从已写单元文件解析 --workspace 的值。"""
    try:
        backend = select_backend(plat)
        path = backend.unit_path(name)
        if not path.is_file():
            return None
        if plat == PLATFORM_MACOS:
            import plistlib

            data = plistlib.loads(path.read_bytes())
            args = list(data.get("ProgramArguments", []))
        else:
            args = _unescape_systemd_args(shlex.split(_grep_exec_start(path) or ""))
        if "--workspace" in args:
            i = args.index("--workspace")
            if i + 1 < len(args):
                return args[i + 1]
    except Exception:  # noqa: BLE001
        return None
    return None


def _grep_exec_start(path: Path) -> str | None:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("ExecStart="):
            return line[len("ExecStart=") :]
    return None


def _unit_python(name: str, plat: str) -> str | None:
    """从已写单元文件解析解释器路径。"""
    try:
        backend = select_backend(plat)
        path = backend.unit_path(name)
        if not path.is_file():
            return None
        if plat == PLATFORM_MACOS:
            import plistlib

            data = plistlib.loads(path.read_bytes())
            args = list(data.get("ProgramArguments", []))
            return args[0] if args else None
        es = _grep_exec_start(path)
        if es:
            parts = _unescape_systemd_args(shlex.split(es))
            return parts[0] if parts else None
    except Exception:  # noqa: BLE001
        return None
    return None


def _unit_args(name: str, plat: str) -> list[str]:
    """从已写单元文件解析完整命令参数（ProgramArguments / ExecStart）。"""
    try:
        backend = select_backend(plat)
        path = backend.unit_path(name)
        if not path.is_file():
            return []
        if plat == PLATFORM_MACOS:
            import plistlib

            return list(plistlib.loads(path.read_bytes()).get("ProgramArguments", []))
        es = _grep_exec_start(path)
        return _unescape_systemd_args(shlex.split(es)) if es else []
    except Exception:  # noqa: BLE001
        return []


def _check_unit_identity(ws: Workspace, backend: AutostartBackend, name: str) -> CheckItem:
    """单元身份：已安装 + 前台形态 + 工作区一致 + 模块正确（杜绝假绿，BUG-151）。"""
    path = backend.unit_path(name)
    if not path.is_file():
        return CheckItem(
            "unit",
            name,
            STATUS_FAIL,
            f"{name} 单元未安装",
            fix=f"lwa autostart install{' --with-caddy' if name == 'gateway' else ''}",
        )
    plat = detect_platform()
    if backend.is_legacy(name):
        return CheckItem(
            "unit",
            name,
            STATUS_FAIL,
            f"{name} 是旧 detached 启动器（… {name} on），无崩溃恢复",
            fix="lwa autostart repair",
        )
    args = _unit_args(name, plat)
    # 工作区一致
    unit_ws = _extract_workspace_from_unit(name, plat)
    if unit_ws is None or Path(unit_ws).resolve() != Path(ws.root).resolve():
        return CheckItem(
            "unit",
            name,
            STATUS_FAIL,
            f"{name} 单元工作区({unit_ws}) ≠ 当前({ws.root})",
            fix="lwa autostart repair（重写为当前工作区）",
        )
    # 模块正确（前台入口）
    expected_mod = SERVICE_MODULES.get(name)
    if expected_mod and ("-m", expected_mod) not in zip(args, args[1:]):
        return CheckItem(
            "unit",
            name,
            STATUS_FAIL,
            f"{name} 单元非预期前台模块（期望 -m {expected_mod}）",
            fix="lwa autostart repair",
        )
    return CheckItem("unit", name, STATUS_OK, f"{name} 前台监管单元，工作区一致")


def _check_enabled(backend: AutostartBackend, name: str, runner: SubprocessRunner) -> CheckItem:
    """是否被服务管理器标记为启用（is-enabled / launchctl 非 disabled）。"""
    try:
        enabled = backend.is_enabled(name, runner)
    except Exception:  # noqa: BLE001
        enabled = False
    if enabled:
        return CheckItem("enabled", name, STATUS_OK, "已启用")
    return CheckItem("enabled", name, STATUS_FAIL, "未启用", fix="lwa autostart enable")


def _service_process_running(ws: Workspace, config: Config, name: str) -> bool:
    """按服务状态判定前台进程是否在运行（daemon/manager/gateway）。"""
    if name == "daemon":
        from local_webpage_access import daemon as daemon_mod

        return bool(daemon_mod.is_running(ws))
    if name == "manager":
        from local_webpage_access.manager_service import manager_status

        st = manager_status(ws, config)
        return bool(st.get("running")) if isinstance(st, dict) else False
    from local_webpage_access.gateway_service import is_gateway_running

    return bool(is_gateway_running(ws, config))


def _check_active(
    ws: Workspace, config: Config, backend: AutostartBackend, name: str, runner: SubprocessRunner
) -> CheckItem:
    """运行态：已加载/激活 + MainPID 存活且身份正确 + 服务进程可探测。"""
    try:
        active = backend.is_loaded(name, runner)
    except Exception:  # noqa: BLE001
        active = False
    if not active:
        return CheckItem(
            "active",
            name,
            STATUS_FAIL,
            "单元未激活（未加载/未运行）",
            fix="lwa autostart enable，并查 logs/launchd-<name>.err 或 journalctl --user -u lwa-<name>",
        )
    try:
        mpid = backend.main_pid(name, runner)
    except Exception:  # noqa: BLE001
        mpid = None
    # MainPID 校验：单元 active 则应有存活主进程
    from local_webpage_access.daemon import is_pid_alive, pid_cmdline_contains

    if mpid and not is_pid_alive(mpid):
        return CheckItem(
            "active",
            name,
            STATUS_FAIL,
            f"{name} 单元标记 active 但 MainPID {mpid} 已死",
            fix="查启动日志；必要时 lwa autostart repair",
        )
    # 监管单元 active 时必须有 MainPID（BUG-156）；空 PID 无法证明由本单元拉起。
    if not mpid:
        return CheckItem(
            "active",
            name,
            STATUS_FAIL,
            f"{name} 单元标记 active 但无 MainPID",
            fix="查 logs/launchd-<name>.err 或 journalctl --user -u lwa-<name>；必要时 lwa autostart repair",
        )
    # MainPID 身份：须为本工作区对应前台模块，杜绝任意存活 PID 假绿（BUG-162）。
    expected_mod = SERVICE_MODULES.get(name, "")
    if not pid_cmdline_contains(mpid, expected_mod, str(ws.root)):
        return CheckItem(
            "active",
            name,
            STATUS_FAIL,
            f"{name} MainPID {mpid} 身份不符（非本工作区前台模块 {expected_mod}）",
            fix="lwa autostart repair；确认无外部进程占用同名服务",
        )
    try:
        proc_running = _service_process_running(ws, config, name)
    except Exception as exc:  # noqa: BLE001
        return CheckItem("active", name, STATUS_WARN, f"单元 active，但进程探测失败：{exc}")
    if not proc_running:
        # 单元标记 active 但实际无服务进程 → 假绿，按验收标准判 fail（BUG-149）。
        return CheckItem(
            "active",
            name,
            STATUS_FAIL,
            f"{name} 单元标记 active 但服务进程未运行",
            fix="查 logs/launchd-<name>.err 或 journalctl --user -u lwa-<name>；必要时 lwa autostart repair",
        )
    pid_info = f"，MainPID={mpid}"
    return CheckItem("active", name, STATUS_OK, f"{name} 运行中{pid_info}")


def _check_unit_interpreter(name: str, plat: str) -> CheckItem:
    """逐单元校验绝对 Python ≥3.13 且可执行（BUG-156）。"""
    py = _unit_python(name, plat)
    if not py:
        return CheckItem(
            "interpreter",
            name,
            STATUS_FAIL,
            f"{name} 单元无法解析解释器路径",
            fix="lwa autostart repair",
        )
    ok, msg = _python_version_ok(py)
    return CheckItem(
        "interpreter",
        name,
        STATUS_OK if ok else STATUS_FAIL,
        f"{name}: {msg}",
        fix="用 ≥3.13 且已 pip install -e . 的解释器重跑 lwa autostart repair" if not ok else "",
    )


def _unit_path_env(name: str, plat: str) -> str | None:
    """从单元文件读取 PATH 环境变量；缺失返回 None。"""
    try:
        backend = select_backend(plat)
        path = backend.unit_path(name)
        if not path.is_file():
            return None
        if plat == PLATFORM_MACOS:
            import plistlib

            data = plistlib.loads(path.read_bytes())
            env = data.get("EnvironmentVariables") or {}
            val = env.get("PATH")
            return str(val) if val else None
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.startswith("Environment="):
                continue
            raw = line.split("=", 1)[1]
            try:
                assignments = shlex.split(raw)
            except ValueError:
                assignments = [raw.strip('"')]
            for assignment in assignments:
                if assignment.startswith("PATH="):
                    return assignment[len("PATH=") :].replace("%%", "%")
    except Exception:  # noqa: BLE001
        return None
    return None


def _check_unit_path_env(name: str, plat: str) -> CheckItem:
    """单元须固化可用 PATH（解释器目录/系统目录；gateway 须能解析 caddy）（BUG-164）。"""
    path_env = _unit_path_env(name, plat)
    if not path_env:
        return CheckItem(
            "path",
            name,
            STATUS_FAIL,
            f"{name} 单元缺少 PATH 环境变量",
            fix="lwa autostart repair",
        )
    dirs = [d for d in path_env.split(os.pathsep) if d]
    if not dirs:
        return CheckItem(
            "path",
            name,
            STATUS_FAIL,
            f"{name} 单元 PATH 为空",
            fix="lwa autostart repair",
        )
    existing = [d for d in dirs if Path(d).is_dir()]
    if not existing:
        return CheckItem(
            "path",
            name,
            STATUS_FAIL,
            f"{name} 单元 PATH 目录均不存在",
            fix="lwa autostart repair",
        )
    py = _unit_python(name, plat)
    if py:
        try:
            py_dir = str(Path(py).resolve().parent)
        except OSError:
            py_dir = str(Path(py).parent)
        has_py_dir = py_dir in dirs
        has_sys = any(d in ("/usr/bin", "/bin") and Path(d).is_dir() for d in dirs)
        if not (has_py_dir or has_sys):
            return CheckItem(
                "path",
                name,
                STATUS_FAIL,
                f"{name} 单元 PATH 既无解释器目录也无基础系统目录",
                fix="lwa autostart repair",
            )
    if name == "gateway":
        if shutil.which("caddy", path=path_env) is None:
            return CheckItem(
                "path",
                name,
                STATUS_FAIL,
                f"{name} 单元 PATH 无法解析 caddy",
                fix="安装 caddy 到单元 PATH 可见目录后 lwa autostart repair",
            )
    return CheckItem("path", name, STATUS_OK, f"{name} PATH 已固化且可用")


def run_check(
    ws: Workspace,
    config: Config,
    *,
    runner: SubprocessRunner = _default_runner,
) -> CheckReport:
    """完备性深检（§10.5）。"""
    plat = detect_platform()
    report = CheckReport(platform=plat)

    # 平台
    if plat not in (PLATFORM_MACOS, PLATFORM_LINUX, PLATFORM_WSL):
        report.items.append(
            CheckItem(
                "platform",
                "platform",
                STATUS_FAIL,
                f"不支持的平台 {plat!r}",
                fix="仅 macOS / Linux / WSL 支持自启动",
            )
        )
        return report
    if plat == PLATFORM_WSL and not systemd_available():
        report.items.append(
            CheckItem(
                "platform",
                "systemd",
                STATUS_FAIL,
                "WSL 下 systemd 不可用",
                fix="/etc/wsl.conf 设置 [boot] systemd=true 后 wsl --shutdown 重启",
            )
        )
        return report
    report.items.append(CheckItem("platform", "platform", STATUS_OK, plat))

    backend = select_backend(plat)
    installed = installed_services(ws, backend)

    # 工作区
    ws_ok = ws.config_path.is_file()
    report.items.append(
        CheckItem(
            "workspace",
            "workspace",
            STATUS_OK if ws_ok else STATUS_FAIL,
            f"{ws.root}（含 local-web.yml）" if ws_ok else f"工作区未初始化：{ws.root}",
            fix="lwa init" if not ws_ok else "",
        )
    )

    # 逐服务（以"实际已安装"为准）：单元身份 + 解释器 + PATH + 启用态 + 运行态
    expected = select_services(config, with_caddy=config.staticGateway == "caddy")
    required = ["daemon"]
    if config.managerEnabled:
        required.append("manager")
    if not installed:
        # 一个自启动单元都没装 → 自启动实质未配置，按验收标准判 fail（BUG-149），
        # 不再仅以 expected-but-missing 的 warn 退出 0。
        report.items.append(
            CheckItem(
                "unit",
                "install",
                STATUS_FAIL,
                "尚未安装任何自启动单元",
                fix="lwa autostart install",
            )
        )
    else:
        for name in installed:
            report.items.append(_check_unit_identity(ws, backend, name))
            report.items.append(_check_unit_interpreter(name, plat))
            report.items.append(_check_unit_path_env(name, plat))
            report.items.append(_check_enabled(backend, name, runner))
            report.items.append(_check_active(ws, config, backend, name, runner))
        # 配置期望但未安装：daemon/manager 为必需 → fail；gateway 可选 → warn（BUG-155）。
        for name in expected:
            if name not in installed:
                status = STATUS_FAIL if name in required else STATUS_WARN
                report.items.append(
                    CheckItem(
                        "unit",
                        name,
                        status,
                        f"{name} 未纳入自启（当前配置期望）",
                        fix=f"lwa autostart install{' --with-caddy' if name == 'gateway' else ''}",
                    )
                )

    # Caddy
    if config.staticGateway == "caddy":
        report.items.append(_check_caddy(ws, config))

    # linger（Linux/WSL）
    if plat in (PLATFORM_LINUX, PLATFORM_WSL):
        if linger_enabled(runner=runner):
            report.items.append(CheckItem("linger", "linger", STATUS_OK, "Linger=yes"))
        else:
            report.items.append(
                CheckItem(
                    "linger",
                    "linger",
                    STATUS_WARN,
                    "未 enable-linger，登出后 user 服务会停止",
                    fix="sudo loginctl enable-linger $USER",
                )
            )

    # WSL 待办
    if plat == PLATFORM_WSL:
        report.items.append(_check_wsl(ws))

    # Docker（有容器实例时）
    report.items.append(_check_docker(ws))

    return report


def _port_2019_probe(ws: Workspace, config: Config) -> tuple[Ownership, list[str]]:
    """admin 端口（本工作区分配端口，未分配回退 legacy :2019）归属三态探测（S2-07）。

    返回 ``(判定, 各探测异常列表)``。判定规则：

    * 任一正向证据（服务态 pid / live pidfile / admin owner）证实本工作区持有 → OURS；
    * admin 在线但非本工作区，或端口可连且无本工作区证据 → FOREIGN；
    * 端口连通性不确定（非拒绝类的连接失败）且无正向证据 → UNKNOWN，
      调用方须阻断并列出探测异常（不能去启停可能属于其他工作区的网关）。
    """
    import socket

    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    port = read_admin_port(ws) or LEGACY_ADMIN_PORT
    errors: list[str] = []
    try:
        from local_webpage_access.daemon import is_pid_alive, pid_cmdline_contains
        from local_webpage_access.gateway_service import read_state

        st = read_state(ws)
        if st and st.pid and is_pid_alive(st.pid):
            if pid_cmdline_contains(st.pid, "caddy", str(ws.root)):
                return Ownership.OURS, errors  # 由本工作区存活 master 持有
            # PID 存活但身份不匹配 → 继续探端口，可能是陈旧复用
    except Exception as exc:  # noqa: BLE001
        errors.append(f"服务态 pid 探测异常：{exc}")
    # live pidfile：caddy start --pidfile 写入的当前 master pid（issue #4）。
    try:
        from local_webpage_access.daemon import is_pid_alive, pid_cmdline_contains

        try:
            live_pid = int((ws.run / "caddy.pid").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            live_pid = None
        if live_pid is not None and is_pid_alive(live_pid):
            if pid_cmdline_contains(live_pid, "caddy", str(ws.root)):
                return Ownership.OURS, errors  # 当前 master 由本工作区持有（json 记录陈旧）
    except Exception as exc:  # noqa: BLE001
        errors.append(f"live pidfile 探测异常：{exc}")
    # admin owner：admin 响应时直接问当前 master 的归属（issue #4）。
    try:
        from local_webpage_access.static_gateway import StaticGateway

        owner = StaticGateway(ws, config).inspect_caddy_owner()
        if owner.get("owner") == "lwa_service_user" and owner.get("workspace_match"):
            return Ownership.OURS, errors  # admin 上的 master 属于本工作区
        if owner.get("admin_alive"):
            # admin 在线但归不出本工作区 → 确证外部占用。
            return Ownership.FOREIGN, errors
    except Exception as exc:  # noqa: BLE001
        errors.append(f"admin owner 探测异常：{exc}")
    # 端口连通性：能连上即确有监听者且非经验证的本工作区 gateway；
    # 明确拒绝说明端口空闲；其余失败（超时等）归属不可判定。
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.5)
    try:
        sock.connect(("127.0.0.1", port))
        return Ownership.FOREIGN, errors
    except ConnectionRefusedError:
        return Ownership.OURS, errors  # 端口空闲，不属于外部
    except OSError as exc:
        errors.append(f"端口 :{port} 连通性探测异常：{exc}")
        return Ownership.UNKNOWN, errors
    finally:
        sock.close()


def _port_2019_foreign(ws: Workspace, config: Config) -> Ownership:
    """:2019（本工作区分配 admin 端口，未分配回退 legacy :2019）是否被**非本工作区 gateway** 的外部进程占用。

    返回归属三态（S2-07/BUG-748）：UNKNOWN 表示探测手段缺失或异常、无法确认归属。
    详细探测异常经 :func:`_port_2019_probe` 一并返回，供阻断文案列出。
    """
    ownership, _ = _port_2019_probe(ws, config)
    return ownership


def _check_caddy(ws: Workspace, config: Config) -> CheckItem:
    """Caddy：二进制在 PATH + 无系统 caddy.service/:2019 外部冲突（杜绝 :2019 争用假绿）。"""
    caddy = shutil.which("caddy")
    if not caddy:
        return CheckItem(
            "caddy",
            "caddy_binary",
            STATUS_FAIL,
            "PATH 中找不到 caddy（BUG-139：监管环境 PATH 不全）",
            fix="brew install caddy 或把 caddy 路径加入 PATH 后 lwa autostart repair",
        )
    # 系统 caddy.service 与 LWA gateway 争用 :2019（仅 Linux 可能存在发行版单元）
    if detect_platform() in (PLATFORM_LINUX, PLATFORM_WSL):
        try:
            res = subprocess.run(
                ["systemctl", "is-active", "caddy.service"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if res.returncode == 0:
                return CheckItem(
                    "caddy",
                    "caddy_conflict",
                    STATUS_FAIL,
                    "系统 caddy.service 正在运行，会与 LWA gateway 争用 :2019",
                    fix="sudo systemctl disable --now caddy.service（由 LWA 托管 Caddy）",
                )
        except Exception:  # noqa: BLE001
            pass
    # 外部 Caddy/进程占用 admin 端口（本工作区 gateway 未持存活 pid 却探测到端口在线）。
    # S2-07 三态：UNKNOWN 时仍阻断（不能去启停可能属于其他工作区的网关），
    # 但文案改为「无法确认归属」并列出各探测异常，不再说「被外部占用」。
    from local_webpage_access.admin_port import LEGACY_ADMIN_PORT, read_admin_port

    admin_port = read_admin_port(ws) or LEGACY_ADMIN_PORT
    ownership, probe_errors = _port_2019_probe(ws, config)
    if ownership is Ownership.UNKNOWN:
        detail = "；".join(probe_errors) if probe_errors else "（无明细）"
        return CheckItem(
            "caddy",
            "caddy_conflict_2019",
            STATUS_FAIL,
            f"无法确认 :{admin_port} 归属"
            f"（不能去启停可能属于其他工作区的网关）；探测异常：{detail}",
            fix="按上述探测异常逐项排查后重试 lwa autostart doctor；"
            "仍无法确认时请用 lsof -iTCP:<端口> -sTCP:LISTEN 人工核对监听进程",
        )
    if ownership is Ownership.FOREIGN:
        return CheckItem(
            "caddy",
            "caddy_conflict_2019",
            STATUS_FAIL,
            f"127.0.0.1:{admin_port} 已被外部 Caddy/进程占用，"
            "LWA gateway 无法监听",
            fix="停止占用该端口的进程（如 caddy stop / 关测试孤儿），或改其 admin 端口",
        )
    return CheckItem("caddy", "caddy_binary", STATUS_OK, f"caddy: {caddy}，无系统服务/端口冲突")


def _check_wsl(ws: Workspace) -> CheckItem:
    distro = wsl_distro() or "unknown"
    on_mnt_c = str(ws.root).startswith("/mnt/c") or str(ws.root).startswith("/mnt/")
    notes = [f"发行版：{distro}"]
    if on_mnt_c:
        notes.append(
            "工作区在 /mnt/×（Windows 文件系统）：Full/autostart 写路径 fail-closed，请迁移到 ~/lwa 等 Linux 路径"
        )
    return CheckItem(
        "wsl",
        "wsl",
        STATUS_WARN,
        "；".join(notes),
        detail="WSL 发行版不随 Windows 开机自启；需 Windows 登录任务唤醒 + 网络可能变化（lwa access refresh）",
    )


def _check_docker(ws: Workspace) -> CheckItem:
    """有容器实例时检查 Docker 引擎可达性（warn 级，只读不建库）。"""
    if not ws.db_path.is_file():
        return CheckItem("docker", "docker", STATUS_OK, "无 registry，跳过")
    try:
        from local_webpage_access.registry import Registry

        reg = Registry(ws.db_path)
        reg.open_readonly()
        try:
            # 容器实例标识在 runtime 字段（"docker-compose"），非 kind（BUG-143）。
            has_container = any(
                (i.get("runtime") if isinstance(i, dict) else getattr(i, "runtime", ""))
                == "docker-compose"
                for i in reg.list_instances()
            )
        finally:
            reg.close()
    except Exception as exc:  # noqa: BLE001
        # 评审-组5：库存在但读取失败（损坏/被锁）不得装作通过
        return CheckItem(
            "docker",
            "docker",
            STATUS_WARN,
            f"registry 读取失败，Docker 检查未完成：{exc}",
        )
    if not has_container:
        return CheckItem("docker", "docker", STATUS_OK, "无容器实例，跳过")
    if not shutil.which("docker"):
        return CheckItem(
            "docker",
            "docker",
            STATUS_WARN,
            "有容器实例但 docker 命令缺失",
            fix="安装 Docker Engine/Desktop",
        )
    try:
        res = subprocess.run(["docker", "info"], capture_output=True, timeout=10, text=True)
        if res.returncode == 0:
            return CheckItem("docker", "docker", STATUS_OK, "Docker 引擎可达")
        blob = f"{res.stderr or ''}\n{res.stdout or ''}"
        from local_webpage_access.docker_runtime import (
            DOCKER_PERMISSION_HINT,
            is_docker_permission_error,
        )

        # BUG-230：权限不足时给出 newgrp + 重启 manager/daemon 指引
        if is_docker_permission_error(blob):
            return CheckItem(
                "docker",
                "docker",
                STATUS_WARN,
                "Docker 权限不足（docker.sock），manager/daemon 无法观测容器",
                fix=DOCKER_PERMISSION_HINT,
            )
        return CheckItem(
            "docker",
            "docker",
            STATUS_WARN,
            "docker info 返回非零，引擎可能未启动",
            fix="启动 Docker Desktop/Engine（建议设为登录/开机启动）",
        )
    except Exception as exc:  # noqa: BLE001
        return CheckItem("docker", "docker", STATUS_WARN, f"探测 Docker 失败：{exc}")


# ---- repair ----------------------------------------------------------------


def repair(
    ws: Workspace,
    config: Config,
    *,
    with_caddy: bool | None = None,
    python_exe: str | None = None,
    moved_from: Path | None = None,
    runner: SubprocessRunner = _default_runner,
) -> tuple[InstallResult, list[str]]:
    """修复：重写失效路径、迁移旧启动器单元、重新 enable。返回 (结果, 修复说明)。

    默认保留磁盘上已安装的全部服务（含 gateway）；``with_caddy=None``（IMP-061
    缺省）时 caddy 在用即纳入 gateway，不会卸载已有单元（BUG-384）。启用时只
    enable 配置目标集合；config 已关闭的残留单元会 disable 而非重启用（BUG-389）。
    """
    actions: list[str] = []
    backend = select_backend()
    # 检测旧单元 → 记录迁移（含已安装但 select_services 未纳入的 gateway）
    effective_with_caddy = resolve_with_caddy(config, with_caddy)
    target = select_services(config, with_caddy=effective_with_caddy)
    installed = installed_services(ws, backend)
    check_names = [s for s in ALL_SERVICES if s in set(target) | set(installed)]
    for name in check_names:
        if backend.is_legacy(name):
            actions.append(f"迁移旧 detached 启动器单元：{name}")
    if "gateway" in installed and "gateway" not in target:
        actions.append("保留已安装的 gateway 单元（repair 默认不卸载）")
    result = install(
        ws,
        config,
        with_caddy=effective_with_caddy,
        enable=True,
        preserve_installed=True,
        allow_unknown_units=True,
        moved_from=moved_from,
        python_exe=python_exe,
        runner=runner,
    )
    for note in result.notes:
        if "保留但未启用" in note and note not in actions:
            actions.append(note)
    if not actions:
        actions.append("重写单元（固化当前解释器/工作区/Caddy 路径）并重新启用")
    return result, actions


# ---- doctor-hints ----------------------------------------------------------


def doctor_hints(ws: Workspace, config: Config) -> str:
    """输出人工待办（Docker Desktop 登录启动 / WSL 网络等），不自动改系统设置。"""
    plat = detect_platform()
    lines: list[str] = ["── 自启动人工待办 ──"]
    if plat == PLATFORM_MACOS:
        lines.append("· macOS 为用户登录触发型自启（LaunchAgent），非无人值守系统服务。")
        lines.append("· Docker Desktop：在设置里勾选“Start Docker Desktop when you sign in”。")
    elif plat in (PLATFORM_LINUX, PLATFORM_WSL):
        lines.append(
            "· Linux/WSL 为 systemd user 服务；登出后需 linger 才保活："
            "sudo loginctl enable-linger $USER"
        )
        lines.append("· Docker Engine 建议设为开机自启：sudo systemctl enable docker")
        if plat == PLATFORM_WSL:
            lines.append(
                "· WSL：发行版需 Windows 登录任务唤醒（lwa autostart install 已生成脚本）；"
                "网络可能变化，IP 变更后执行 lwa access refresh。"
            )
    else:
        lines.append(f"· 平台 {plat!r} 暂不支持自启动（参考 docs/autostart.md）。")
    if config.staticGateway == "caddy":
        lines.append("· Caddy 由 LWA 托管；切勿同时启用系统 caddy.service（争用 :2019）。")
    return "\n".join(lines)


__all__ = [
    "ALL_SERVICES",
    "AutostartBackend",
    "AutostartError",
    "CheckItem",
    "CheckReport",
    "CmdOutcome",
    "CoordinatedResult",
    "EXIT_INCOMPLETE",
    "EXIT_OK",
    "EXIT_UNSUPPORTED",
    "InstallResult",
    "MacLaunchdBackend",
    "OpResult",
    "SERVICE_MODULES",
    "SystemdUserBackend",
    "UnitGen",
    "build_launchd_plist",
    "build_systemd_unit",
    "coordinated_disable",
    "detect_platform",
    "disable",
    "disable_linger",
    "doctor_hints",
    "enable",
    "enable_linger",
    "install",
    "installed_services",
    "is_legacy_exec_start",
    "is_legacy_program_arguments",
    "is_service_loaded",
    "linger_enabled",
    "read_manifest",
    "render_wsl_windows_script",
    "repair",
    "run_check",
    "select_backend",
    "select_services",
    "uninstall",
    "write_manifest",
]
