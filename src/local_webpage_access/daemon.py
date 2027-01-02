"""Daemon 双模式与 Inbox Watcher（WBS-21）。

V1 的 daemon 是一个**确定性**的轻量轮询进程，不做复杂推理（设计 §11）：

* ``lwa daemon on``  —— 持久化开关为 ``enabled``，并以独立子进程启动 watcher；
* ``lwa daemon off`` —— 持久化开关为 ``disabled``，并通知 watcher 退出；
* ``lwa daemon status`` —— 报告 watcher 是否在运行（WBS-21.03/04）。

watcher 主循环（WBS-21.05~11）：

1. 周期性扫描 ``inbox/`` 下的 ``*.zip``（WBS-21.05）；
2. 跳过尚未写完的文件（mtime/size 在稳定窗口内未变化才处理，WBS-21.06）；
3. 调用 :class:`~local_webpage_access.importer.Importer` 自动导入（WBS-21.07）；
4. 对**可确定且非重型**的实例（tiny/small，非 pending）调用
   :func:`~local_webpage_access.lifecycle.start_instance` 自动启动（WBS-21.08）；
5. uncertain（识别为 pending）与 heavy/medium 项目保持 pending/stopped，
   等待人工或大模型 skill 介入（WBS-21.09，设计 §16.5）；
6. 全过程写入 ``logs/daemon.log``（WBS-21.10）；
7. 单实例跨平台文件锁确保同一工作区只有一个 watcher（WBS-21.11 / BUG-213）。

systemd user service 安装说明见 ``docs/daemon-systemd.md``（WBS-21.12）。

**可测试性**：实际轮询循环 :func:`run_watcher` 接受注入的 ``stop_event``、
``poll_interval`` 与 ``process_fn``，单测无需启动真实子进程；子进程启停只覆盖
状态文件与锁的读写。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator

from local_webpage_access.capability import (
    CAPABILITY_RETRY_BACKOFF_BASE,
    CAPABILITY_RETRY_BACKOFF_MAX,
    capability_retry_delay,
    docker_state_pending,
)
from local_webpage_access.config import Config
from local_webpage_access.consistency import run_consistency_patrol as _run_consistency_patrol
from local_webpage_access.errors import LifecycleError, ZipImportError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.service_failures import (
    LastStartError,
    clear_start_failures,
    has_start_failures,
    parse_consecutive_failures,
    parse_last_start_error,
    record_start_failure,
)
from local_webpage_access.visibility_service import operation_locked

log = get_logger("daemon")

# ---- 常量 -------------------------------------------------------------------

DEFAULT_POLL_INTERVAL = 5.0  # 秒：inbox 扫描周期
# BUG-311：稳定窗口默认不得短于 poll，否则一次轮询间的拷贝停顿会被误判写完。
DEFAULT_STABLE_SECONDS = 5.0
# BUG-297：同一 zip 指纹连续失败超此次数后移入 inbox/failed/，停止无限重试。
DEFAULT_FAILED_ZIP_MAX_ATTEMPTS = 5
# DEV-042：周期自愈间隔——watcher 每隔该秒数跑一次 reconcile，恢复掉线的
# desired=running 实例（builtin 静态进程存活监管 + 容器轻量拉起）。
DEFAULT_SUPERVISE_INTERVAL = 60.0
# BUG-407：能力缓存周期刷新（对齐 manager/gateway 默认 300s）；启动后再延后
# capability_initial_delay 一次，吸收三 unit 同启竞态。
DEFAULT_CAPABILITY_REFRESH_INTERVAL = 300.0
DEFAULT_CAPABILITY_INITIAL_DELAY = 15.0
# S3-02 / DEV-158：副本一致性周期巡检（只读，漂移写 consistency_drift 事件）
DEFAULT_CONSISTENCY_INTERVAL = 1800.0
# issue #29 短退避常量从 capability 再导出，供测试与 __all__ 兼容。
RECONCILE_BACKOFF_BASE_SECONDS = 60.0
RECONCILE_BACKOFF_MAX_SECONDS = 3600.0
STATE_FILENAME = "daemon.json"
LOCK_FILENAME = "daemon.lock"
START_LOCK_FILENAME = "daemon-start.lock"
LOG_FILENAME = "daemon.log"
# issue #16 / BUG-603：daemon 旧进程标记（_main 启动时置 1）。S2-08 起来源
# 以 LWA_OP_SOURCE=daemon 为准，本标记仅作 current_op_source 的回退兼容。
_DAEMON_PROCESS_MARKER = "LWA_DAEMON_PROCESS"
# BUG-298：须覆盖子进程抢锁后的 Docker capability 探测（可达 10s+），
# 避免父进程把仍在探测的健康子进程误杀。
DAEMON_START_TIMEOUT = 30.0
# 心跳超时回收（BUG-030）：watcher 每轮更新锁文件心跳时间戳，
# 超过此秒数未更新即视为 watcher 卡死，即使 PID 仍在也回收锁。
LOCK_HEARTBEAT_TIMEOUT = 60.0
_LOCK_HEARTBEAT_POLL_MULTIPLE = 4  # 心跳超时至少为 poll_interval 的 N 倍

# daemon 自动启动的资源档位白名单（其余 medium/heavy 不自动启动，设计 §16.5）
AUTO_START_PROFILES = frozenset({"tiny", "small"})
_AUTO_START_PROFILES = AUTO_START_PROFILES  # 兼容旧引用
_START_LOCK_MUTEX = threading.Lock()
_reconcile_failures: dict[tuple[str, str], tuple[int, float]] = {}


def try_auto_start_after_import(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    result: Any,
    *,
    log_prefix: str = "daemon",
) -> dict[str, Any]:
    """导入成功后按档位决定是否自动启动（daemon zip 与管理页文件夹导入共用）。

    返回 ``{"action": "pending"|"started"|"imported", "note": str}``。
    ``action=imported`` 表示已导入但自动启动失败（已置期望运行，待自愈）。
    """
    from local_webpage_access.lifecycle import start_instance

    iid = result.instance_id
    manifest = result.manifest
    if result.detection.pending:
        note = (
            f"未识别（{manifest.lastError or 'detection pending'}），"
            "已标记 pending，等待人工或 skill 介入"
        )
        log.info("%s: %s → pending（%s）", log_prefix, iid, note)
        return {"action": "pending", "note": note}

    profile = (
        manifest.resourceProfile.value
        if hasattr(manifest.resourceProfile, "value")
        else str(manifest.resourceProfile)
    )
    if profile not in AUTO_START_PROFILES:
        note = f"资源档位 {profile}，不自动启动，请人工确认后 lwa start"
        log.info("%s: %s → 不自动启动（%s）", log_prefix, iid, profile)
        return {"action": "pending", "note": note}

    try:
        start_instance(workspace, config, registry, iid, from_reconcile=True)
        note = f"已自动启动（profile={profile}）"
        log.info("%s: %s → 自动启动（profile=%s）", log_prefix, iid, profile)
        return {"action": "started", "note": note}
    except Exception as exc:  # noqa: BLE001 — 导入已成功，启动失败不回滚导入
        with contextlib.suppress(Exception):
            registry.update_status(iid, "stopped", desired_state="running")
            registry.add_event(
                iid,
                "start",
                f"{log_prefix} 自动启动失败，已置期望运行待自愈重试：{exc}",
            )
        note = f"已导入；自动启动失败（待自愈重试）：{exc}"
        log.warning(
            "%s: %s 导入成功但自动启动失败，置期望运行待自愈：%s",
            log_prefix,
            iid,
            exc,
        )
        return {"action": "imported", "note": note}


# ---- 状态持久化（WBS-21.04）-------------------------------------------------


@dataclass
class DaemonState:
    """daemon 开关与运行态。

    IMP-064：``enabled`` 仅表用户意图；启动失败写 ``last_start_error`` /
    ``consecutive_start_failures`` 观测字段，不改 ``enabled``。
    """

    enabled: bool = False
    pid: int | None = None
    started_at: str | None = None
    poll_interval: float = DEFAULT_POLL_INTERVAL
    last_start_error: LastStartError | None = None
    consecutive_start_failures: int = 0
    # issue #33：进程启动时绑定的代码版本 / 提交，供 doctor 比对磁盘新代码。
    bind_version: str | None = None
    bind_revision: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def state_path(workspace: Workspace) -> Path:
    return workspace.run / STATE_FILENAME


def lock_path(workspace: Workspace) -> Path:
    return workspace.run / LOCK_FILENAME


def start_lock_path(workspace: Workspace) -> Path:
    return workspace.run / START_LOCK_FILENAME


def log_file_path(workspace: Workspace) -> Path:
    return workspace.logs / LOG_FILENAME


def attach_daemon_log_handler(workspace: Workspace, *, level: str = "INFO") -> None:
    """为 watcher 进程写入 ``logs/daemon.log``（BUG-189 / IMP-034.02）。

    与 :func:`setup_logging` 共用 formatter；挂到 ``local_webpage_access`` 命名空间。
    """
    from local_webpage_access.logging import setup_logging

    try:
        setup_logging(
            level=level,  # type: ignore[arg-type]
            log_dir=workspace.logs,
            log_filename=LOG_FILENAME,
            force=True,
        )
    except Exception:  # noqa: BLE001
        pass


def read_state(workspace: Workspace) -> DaemonState | None:
    """读取持久化的 daemon 状态；不存在或损坏返回 ``None``。"""
    path = state_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return DaemonState(
            enabled=bool(data.get("enabled", False)),
            pid=int(data["pid"]) if data.get("pid") is not None else None,
            started_at=data.get("started_at"),
            poll_interval=float(data.get("poll_interval", DEFAULT_POLL_INTERVAL)),
            # IMP-064.01：旧文件缺字段读默认值，不做 schema 迁移
            last_start_error=parse_last_start_error(data),
            consecutive_start_failures=parse_consecutive_failures(data),
            bind_version=(
                str(data["bind_version"]) if data.get("bind_version") else None
            ),
            bind_revision=(
                str(data["bind_revision"]) if data.get("bind_revision") else None
            ),
        )
    except (TypeError, ValueError):
        return None


def _bind_version() -> str:
    from local_webpage_access.version_info import bind_process_version

    return bind_process_version()


def _bind_revision() -> str | None:
    from local_webpage_access.version_info import bind_process_revision

    return bind_process_revision()


def write_state(workspace: Workspace, state: DaemonState) -> None:
    """写入 daemon 状态（WBS-21.04）。"""
    from local_webpage_access.version_info import fill_missing_bind_version

    path = state_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    from local_webpage_access.atomic_io import atomic_write_text

    payload = fill_missing_bind_version(state, path)
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def clear_state(workspace: Workspace) -> None:
    """清除状态文件（用于退出清理）。"""
    with contextlib.suppress(FileNotFoundError):
        state_path(workspace).unlink()


# ---- 进程存活探测 -----------------------------------------------------------


def is_pid_alive(pid: int) -> bool:
    """跨平台进程存活探测（通用工具；正式运行已由平台门禁拒绝 win32）。

    036.09：保留 win32 OpenProcess 仅供单测 monkeypatch / import 可移植，
    不构成 Windows 原生服务支持。
    """
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def read_pid_cmdline(pid: int) -> str | None:
    """读取进程完整命令行；不可读或进程已退出时返回 ``None``（BUG-125）。

    BUG-177：Windows 无 ``/proc`` 也无 ``ps``——旧实现落到 ``ps`` 分支恒返回
    None，导致 ``pid_cmdline_contains`` 恒 False，停止 builtin 静态服务时
    ``_kill_process`` 误判"身份不匹配"而 return True 并删 pidfile，真正的
    http.server 进程成孤儿继续占端口。改用 PowerShell ``Get-CimInstance`` 读
    ``Win32_Process.CommandLine``；pid 已强制 int，无注入风险。
    """
    if pid <= 0:
        return None
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if sys.platform.startswith("linux") and proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes()
            text = raw.replace(b"\0", b" ").decode("utf-8", "replace").strip()
            return text or None
        except OSError:
            return None
    if sys.platform == "win32":
        # Windows：用 PowerShell 读 CommandLine（BUG-177）。pid 强制 int，安全拼接。
        # BUG-250：无控制台父进程必须 CREATE_NO_WINDOW，否则每轮 reconcile 弹黑窗。
        from local_webpage_access.platform_detect import subprocess_hidden_kwargs

        try:
            result = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-NonInteractive",
                    "-Command",
                    f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
                **subprocess_hidden_kwargs(),
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.strip() or None
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-ww", "-o", "command="],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (FileNotFoundError, subprocess.SubprocessError, OSError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def pid_cmdline_contains(pid: int, *needles: str) -> bool:
    """进程命令行是否包含全部非空特征串（BUG-125）。"""
    cmdline = read_pid_cmdline(pid)
    if not cmdline:
        return False
    return all(not needle or needle in cmdline for needle in needles)


def _terminate_pid(pid: int, *, timeout: float = 5.0) -> bool:
    """best-effort 终止进程，返回是否成功（或已不存在）。"""
    if pid <= 0:
        return True
    if not is_pid_alive(pid):
        return True
    try:
        if sys.platform == "win32":
            # Windows: taskkill 整个进程树（BUG-250：隐藏控制台窗口）
            from local_webpage_access.platform_detect import subprocess_hidden_kwargs

            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=timeout,
                check=False,
                **subprocess_hidden_kwargs(),
            )
        else:
            os.kill(pid, 15)  # SIGTERM
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not is_pid_alive(pid):
                    return True
                time.sleep(0.1)
            os.kill(pid, 9)  # SIGKILL 兜底
    except (OSError, subprocess.SubprocessError):
        pass
    return not is_pid_alive(pid)


def is_running(workspace: Workspace, *, now_ts: float | None = None) -> bool:
    """watcher 是否在运行：状态 enabled、PID 存活、锁存在且心跳未超时。

    心跳超时判定见 :func:`_lock_is_stale`（BUG-030）。此前只检查 PID 存活，
    卡死的 watcher（PID 在但不再轮询）会被误判为"运行中"，导致 ``lwa daemon on``
    无法回收锁恢复服务。
    """
    state = read_state(workspace)
    if state is None or not state.enabled or not state.pid:
        return False
    if not is_pid_alive(state.pid):
        return False
    lock = lock_path(workspace)
    if not lock.is_file():
        return False
    stale_after = max(
        LOCK_HEARTBEAT_TIMEOUT,
        (state.poll_interval or DEFAULT_POLL_INTERVAL) * _LOCK_HEARTBEAT_POLL_MULTIPLE,
    )
    return not _lock_is_stale(lock, stale_after=stale_after, now_ts=now_ts)


# ---- 单实例锁（WBS-21.11）---------------------------------------------------

# file_lock 在同进程多 fd 上可重入；用进程内标志防止同进程二次持锁。
_daemon_lock_held = False
_daemon_lock_guard = threading.Lock()


class _DaemonLockBusy(OSError):
    """运行锁已由另一个 watcher 持有。"""


@contextlib.contextmanager
def daemon_lock(workspace: Workspace) -> Iterator[int]:
    """watcher 单实例文件锁（跨平台 :mod:`file_lock`）。

    持有进程 PID 与心跳写入锁文件；进程崩溃时内核自动释放锁。
    释放时**不 unlink**（BUG-213），避免新旧 inode 并行持锁。
    获取失败抛 :class:`OSError`（调用方据此判定"已有 daemon 在跑"）。
    """
    global _daemon_lock_held
    path = lock_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd: int | None = None
    acquired = False
    with _daemon_lock_guard:
        if _daemon_lock_held:
            raise _DaemonLockBusy(f"daemon 锁已被本进程持有：{path}")
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR)
            ensure_lockable(fd)
            try:
                try_acquire_exclusive(fd)
            except BlockingIOError as exc:
                os.close(fd)
                fd = None
                raise _DaemonLockBusy(f"daemon 锁被占用：{path}") from exc
            write_lock_payload(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode())
            _daemon_lock_held = True
            acquired = True
        except Exception:
            if fd is not None:
                with contextlib.suppress(OSError):
                    os.close(fd)
                fd = None
            raise
    try:
        yield os.getpid()
    finally:
        with _daemon_lock_guard:
            if acquired:
                _daemon_lock_held = False
            if fd is not None:
                release_exclusive(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)
                # BUG-213：不 unlink，保持同一 inode


def _lock_is_stale(
    path: Path,
    *,
    stale_after: float = LOCK_HEARTBEAT_TIMEOUT,
    now_ts: float | None = None,
) -> bool:
    """锁是否陈旧（可观测 / 诊断）。

    陈旧的两种情形（BUG-030）：

    1. 持有进程已死（PID 探测失败）；
    2. 进程仍存活但**心跳超时**——watcher 可能卡死/死锁，PID 在但不再轮询更新心跳。

    单行锁文件（仅 PID、无心跳）且 PID 存活时，用文件 mtime 作兜底；
    mtime 超过 ``stale_after`` 则判陈旧。

    互斥本身由 :mod:`file_lock` 保证；本函数不再用于抢锁。
    """
    try:
        content = path.read_text(encoding="utf-8").strip().splitlines()
        pid = int(content[0]) if content else 0
    except (OSError, ValueError):
        return True
    if not is_pid_alive(pid):
        return True
    now_ts = now_ts if now_ts is not None else time.time()
    if len(content) >= 2:
        try:
            heartbeat = float(content[1])
        except ValueError:
            return True
        age = now_ts - heartbeat
        if age > stale_after:
            log.warning(
                "daemon 锁 %s 持有进程 %d 存活但心跳超时（%.1fs > %.1fs），回收",
                path,
                pid,
                age,
                stale_after,
            )
            return True
        return False
    # 单行锁文件：mtime 兜底
    try:
        age = now_ts - path.stat().st_mtime
    except OSError:
        return True
    if age > stale_after:
        log.warning(
            "daemon 锁 %s 无心跳行且 mtime 超时（%.1fs > %.1fs），判陈旧",
            path,
            age,
            stale_after,
        )
        return True
    return False


def touch_lock_heartbeat(workspace: Workspace) -> None:
    """更新锁文件心跳时间戳（watcher 每轮调用）。

    原地改写同一 inode（不得 ``os.replace`` / unlink），以免打断持有者的文件锁。
    锁文件不存在或不可读时为空操作（不应在持有锁时发生，但保守跳过）。
    """
    path = lock_path(workspace)
    try:
        with open(path, "r+", encoding="utf-8") as fh:
            content = fh.read().strip().splitlines()
            pid_line = content[0] if content else str(os.getpid())
            fh.seek(0)
            fh.truncate()
            fh.write(f"{pid_line}\n{time.time():.3f}\n")
            fh.flush()
    except OSError:
        return


@contextlib.contextmanager
def _heartbeat_refresh(heartbeat: Callable[[], None], interval: float) -> Iterator[None]:
    """在耗时操作期间独立刷新 daemon 心跳，退出时等待线程结束。"""
    if interval <= 0:
        yield
        return
    stop = threading.Event()

    def _loop() -> None:
        while not stop.wait(interval):
            try:
                heartbeat()
            except Exception:  # noqa: BLE001 — 心跳失败不中断 watcher
                log.exception("daemon 心跳刷新失败")

    thread = threading.Thread(target=_loop, name="lwa-daemon-hb", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


# ---- inbox 扫描与文件稳定性（WBS-21.05/06）--------------------------------


def scan_inbox(workspace: Workspace) -> list[Path]:
    """列出 inbox/ 下所有 ``*.zip``（不保证稳定）。"""
    inbox = workspace.inbox
    if not inbox.is_dir():
        return []
    return sorted(p for p in inbox.glob("*.zip") if p.is_file())


@dataclass
class _FileFingerprint:
    mtime: float
    size: int


def _effective_stable_seconds(stable_seconds: float, poll_interval: float) -> float:
    """稳定窗口至少覆盖两次轮询，避免一次短暂停写被误判完成。"""
    return max(stable_seconds, poll_interval * 2)


def is_file_stable(
    path: Path,
    previous: _FileFingerprint | None,
    *,
    now_ts: float | None = None,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
) -> tuple[bool, _FileFingerprint]:
    """判断文件是否已写完（WBS-21.06）。

    连续两次观测的 ``mtime`` 与 ``size`` 都相同，且距上次观测已超过
    ``stable_seconds`` 时视为稳定。返回 ``(是否稳定, 当前指纹)``。
    """
    try:
        st = path.stat()
    except OSError:
        return False, _FileFingerprint(0.0, -1)
    current = _FileFingerprint(st.st_mtime, st.st_size)
    now_ts = now_ts if now_ts is not None else time.time()
    if previous is None:
        return False, current
    if current.mtime != previous.mtime or current.size != previous.size:
        return False, current
    # mtime 未变，但若文件刚出现仍可能未刷盘；要求距上次观测足够久。
    # 评审-组4：mtime 在未来（时钟偏移 / cp -p 保留未来时间戳）时差值恒负、
    # 永不稳定——钳制为 0（视为已过稳定期）；mtime 相等时两分支恒等，化简。
    age = now_ts - current.mtime
    # age<0（mtime 在未来）视为已过稳定期：mtime 与上次观测一致，文件未变
    return age >= stable_seconds or age < 0, current


# ---- 导入与自动启动决策（WBS-21.07/08/09）---------------------------------


# BUG-337：processed 指纹集合落盘上界（按处理顺序保留最近项，LRU/size cap）。
PROCESSED_SET_MAX = 2048


def _archive_processed_marker(workspace: Workspace) -> Path:
    """已处理 zip 的标记文件路径。"""
    return workspace.run / "daemon-processed.json"


def load_processed_set(workspace: Workspace) -> list[str]:
    """加载已处理 zip 指纹列表（按处理时间升序：旧 → 新）。

    返回 list 以保留顺序，供 :func:`save_processed_set` 做 LRU 裁剪；
    membership 仍可用 ``key in loaded``。
    """
    path = _archive_processed_marker(workspace)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    # 去重保序：后者覆盖前者（同指纹再次处理后视为更新）
    ordered: list[str] = []
    seen: set[str] = set()
    for item in data:
        key = str(item)
        if key in seen:
            ordered.remove(key)
        else:
            seen.add(key)
        ordered.append(key)
    return ordered


def save_processed_set(workspace: Workspace, items: list[str] | set[str]) -> None:
    """落盘 processed 指纹；超上限时丢弃最旧项（CHK-115 / BUG-337 LRU）。

    ``list`` 按出现顺序视为处理时间（末尾最新）。传入 ``set`` 时无稳定顺序，
    仅用于兼容旧测试/调用；生产路径应传有序 list。
    """
    path = _archive_processed_marker(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(items, set):
        ordered = sorted(str(x) for x in items)
    else:
        ordered = []
        seen: set[str] = set()
        for item in items:
            key = str(item)
            if key in seen:
                ordered.remove(key)
            else:
                seen.add(key)
            ordered.append(key)
    from local_webpage_access.atomic_io import atomic_write_text

    pruned = ordered[-PROCESSED_SET_MAX:]
    atomic_write_text(path, json.dumps(pruned, ensure_ascii=False, indent=2) + "\n")


def processed_key(path: Path) -> str:
    """生成 daemon 去重 key：路径 + 文件大小 + mtime_ns。

    旧实现只记录路径，用户用同名新 zip 覆盖 inbox 文件后会被永久跳过。把文件
    指纹纳入 key 后，同一路径的新内容可以重新处理。
    """
    try:
        st = path.stat()
    except OSError:
        return str(path)
    return f"{path}|{st.st_size}|{st.st_mtime_ns}"


def _archive_processed_zip(workspace: Workspace, zip_path: Path) -> Path | None:
    """IMP-011：把处理完成的 zip 移入 ``inbox/processed/``（同名加时间戳）。

    物理移出 inbox 扫描视野，替代旧"留 inbox + 指纹表去重"机制，杜绝归档后
    按旧指纹重复导入。返回归档目标路径；源文件已不存在或移动失败时返回 None。
    """
    return _move_inbox_zip(workspace.inbox_processed, zip_path)


def _archive_failed_zip(workspace: Workspace, zip_path: Path) -> Path | None:
    """BUG-297：把连续失败的 zip 移入 ``inbox/failed/`` 死信目录。"""
    return _move_inbox_zip(workspace.inbox_failed, zip_path)


def _move_inbox_zip(dest_dir: Path, zip_path: Path) -> Path | None:
    """把 inbox zip 移入目标目录（同名加时间戳）；失败返回 None。"""
    if not zip_path.is_file():
        return None
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = dest_dir / f"{zip_path.stem}-{stamp}{zip_path.suffix}"
    # 极端：同一秒归档两个同名 zip → 追加 pid 防覆盖
    if dest.exists():
        dest = dest_dir / f"{zip_path.stem}-{stamp}-{os.getpid()}{zip_path.suffix}"
    try:
        return Path(shutil.move(str(zip_path), str(dest)))
    except OSError:
        return None


def _refresh_visibility_routes_after_import(
    workspace: Workspace, config: Config, registry: Registry
) -> None:
    """新模型导入/自动启动后重新编译并实际应用工作区路由。"""
    if getattr(config, "visibility", None) is None:
        return
    from local_webpage_access.static_gateway import StaticGateway

    if StaticGateway(workspace, config).detect_backend() == "caddy":
        from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

        result = StaticVisibilityGateway(workspace, config).sync_workspace_routes()
        if not result.get("ok") or result.get("status") != "verified":
            raise LifecycleError(f"导入后的网关路由未通过核实：{result}")
        return
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )

    plan = compile_workspace_routes_from_state(workspace, config, registry)
    write_route_manifest(workspace, plan)


@operation_locked
def process_zip(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    zip_path: Path,
) -> dict[str, Any]:
    """处理单个 inbox zip：导入 + 按档位决定是否自动启动。

    返回处理摘要字典（``instance_id`` / ``action`` / ``note``）。
    任何异常都被捕获并记录，绝不向上冒泡打断 watcher 主循环。
    """
    from local_webpage_access.importer import Importer

    summary: dict[str, Any] = {
        "zip": str(zip_path),
        "action": "skipped",
        "instance_id": None,
        "note": None,
    }
    try:
        # BUG-01：daemon 常驻期间不得沿用启动时旧 config；每次导入/新建前从磁盘
        # 重新读取最新可见范围策略。读取失败/配置非法直接拒绝本次导入（fail-closed），
        # 绝不回退旧策略，也不影响已有实例。
        from local_webpage_access.config import load_config
        from local_webpage_access.errors import ConfigError

        if not Path(workspace.config_path).is_file():
            raise ConfigError(f"工作区配置文件不存在，拒绝导入：{workspace.config_path}")
        fresh_config = load_config(workspace)
        importer = Importer(workspace, fresh_config, registry)
        # IMP-011：daemon 用 on_conflict="error"——slug 冲突时不再 silent 建 -2/-3，
        # 而是抛 ZipImportError（携带 instance_id），由下方专属分支记事件并归档。
        result = importer.import_zip(str(zip_path), on_conflict="error")
        iid = result.instance_id
        summary["instance_id"] = iid
        # 可确定且轻量：自动启动（WBS-21.08）；与管理页文件夹导入共用 try_auto_start_after_import
        auto = try_auto_start_after_import(
            workspace, fresh_config, registry, result, log_prefix="daemon"
        )
        try:
            _refresh_visibility_routes_after_import(workspace, fresh_config, registry)
        except Exception as exc:  # noqa: BLE001 — 导入已完成，明确报告路由仍未生效
            summary["action"] = "imported"
            summary["note"] = f"实例已导入，但可见范围路由应用失败：{exc}"
            log.warning("daemon 导入后应用可见范围路由失败：%s", exc)
            return summary
        summary["action"] = auto["action"]
        summary["note"] = auto["note"]
        return summary
    except ZipImportError as exc:
        # IMP-011：区分"slug 冲突"（携带 instance_id）与"zip 校验/解压失败"。
        if exc.context.get("instance_id"):
            conflict_id = exc.context["instance_id"]
            summary["action"] = "conflict"
            summary["instance_id"] = conflict_id
            summary["note"] = str(exc)
            # 对已存在的实例记事件，提示用户走 --update；写事件失败不影响归档
            with contextlib.suppress(Exception):
                registry.add_event(
                    conflict_id,
                    "import_conflict",
                    f"inbox 重复导入：{exc.message or str(exc)}",
                )
            log.warning(
                "daemon: %s 与已有实例 %s 冲突，跳过（提示 --update）",
                zip_path.name,
                conflict_id,
            )
            return summary
        # 无 instance_id → 校验/解压类失败，归入 failed（watcher 下轮重试）
        summary["action"] = "failed"
        summary["note"] = f"处理失败：{exc}"
        log.warning("daemon 处理 %s 失败：%s", zip_path.name, exc)
        return summary
    except Exception as exc:  # noqa: BLE001 — watcher 不能因单个 zip 崩溃
        summary["action"] = "failed"
        summary["note"] = f"处理失败：{exc}"
        log.exception("daemon 处理 %s 失败", zip_path)
        return summary


# ---- DEV-042：开机/守护自愈 reconcile ---------------------------------------


# 这些态不应被 reconcile 强拉（进行中或人工介入中），交给对应流程收尾。
# building 仅在仍有活跃 builds 时跳过（见 reconcile 内 has_active_build，BUG-166）。
_RECONCILE_SKIP_STATUSES = {"pending", "queued"}


def _mirror_recovery_to_lwa_log(
    workspace: Workspace, message: str, *, level: str = "INFO"
) -> None:
    """issue #16 / BUG-603：把自愈起止镜像到 ``logs/lwa.log``（O_APPEND 裸写）。

    daemon 自身日志按 IMP-034 落 ``daemon.log``；但 CLI 的构建失败留在
    ``lwa.log``，运维继续盯 ``lwa.log`` 时看不到 daemon 的恢复进度（现场：
    23:22 后零日志、实际 23:35 已恢复）。镜像只写起止两三条面包屑，完整
    阶段仍在 ``daemon.log`` / registry events。失败静默，不影响自愈主流程。
    S2-08 / issue #59：非 CLI 来源的行首补 ``source=<来源>``，与阶段镜像格式一致。
    """
    from local_webpage_access.logging import append_global_log, current_op_source

    source = current_op_source()
    if source != "cli":
        message = f"source={source} {message}"
    append_global_log(workspace.logs, message, level=level)


def _load_instance_manifest(workspace: Workspace, instance_id: str):
    from local_webpage_access.models import InstanceManifest

    path = workspace.app_manifest_path(instance_id)
    if not path.is_file():
        return None
    try:
        return InstanceManifest.load(path)
    except Exception:  # noqa: BLE001
        return None


_circuit_skip_log_at: dict[str, float] = {}
_CIRCUIT_SKIP_LOG_INTERVAL = 600.0


def _reconcile_circuit_blocks(workspace: Workspace, instance_id: str) -> bool:
    from local_webpage_access.reconcile_circuit import is_blocked, status_note

    manifest = _load_instance_manifest(workspace, instance_id)
    if manifest is None or not is_blocked(manifest):
        return False
    note = status_note(manifest) or "构建熔断中"
    key = f"{workspace.root}:{instance_id}"
    now = time.monotonic()
    last = _circuit_skip_log_at.get(key, 0.0)
    if now - last >= _CIRCUIT_SKIP_LOG_INTERVAL:
        log.info("daemon reconcile: 跳过实例 %s（%s）", instance_id, note)
        _circuit_skip_log_at[key] = now
    else:
        log.debug("daemon reconcile: 跳过实例 %s（%s）", instance_id, note)
    return True


def _reconcile_failure_is_expensive(workspace: Workspace, instance_id: str) -> bool:
    """CHK-326：仅昂贵构建失败才持久化熔断；轻量 start 失败走内存退避。"""
    from local_webpage_access.lifecycle import (
        _compute_deployment_fingerprints,
        _fingerprint_change_action,
        _is_deployed_container,
    )

    manifest = _load_instance_manifest(workspace, instance_id)
    if manifest is None:
        return True
    if not _is_deployed_container(manifest):
        return True
    stored = getattr(manifest, "deploymentFingerprints", None) or {}
    if not stored:
        return True
    try:
        current = _compute_deployment_fingerprints(workspace, manifest)
        action, _changed = _fingerprint_change_action(stored, current)
    except Exception:  # noqa: BLE001
        return True
    return action == "full_rebuild"


def _reconcile_circuit_record(workspace: Workspace, instance_id: str) -> None:
    from local_webpage_access.reconcile_circuit import persist_circuit, record_failure

    if not _reconcile_failure_is_expensive(workspace, instance_id):
        log.info("daemon reconcile: 实例 %s 轻量恢复失败，不持久化构建熔断", instance_id)
        return
    manifest = _load_instance_manifest(workspace, instance_id)
    if manifest is None:
        return
    record_failure(manifest)
    persist_circuit(workspace, instance_id, manifest)


def _reconcile_circuit_clear(workspace: Workspace, instance_id: str) -> None:
    from local_webpage_access.reconcile_circuit import clear_circuit, persist_circuit

    manifest = _load_instance_manifest(workspace, instance_id)
    if manifest is None:
        return
    clear_circuit(manifest)
    persist_circuit(workspace, instance_id, manifest)


def _try_last_good_rollback(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
) -> bool:
    """S3-01 / DEV-157：自愈优先拉回上一可用镜像版本（D8：只回滚镜像与生成配置）。

    触发条件：最近一次操作失败（lastOperation.status=failed），且严格查询
    （含已退出容器）成功并确认没有任何容器。查询失败或容器只是退出时不回滚。
    返回 True 表示已恢复；任何不满足/失败返回 False，调用方回退常规 start_instance。
    """
    from local_webpage_access import rollback as rollback_mod

    try:
        row = registry.get_instance(instance_id) or {}
        raw = row.get("last_operation_json")
        op = json.loads(raw) if raw else None
        if not op or op.get("status") != "failed":
            return False
        # 容器缺失判定：必须是「查询成功且包含已退出容器在内确实没有容器」。
        # container_id() 默认只看运行中，并在内部吞掉 DockerError，无法区分
        # 容器缺失与无法观测；那会把仍在的退出容器或查询故障当成自愈回滚。
        try:
            from local_webpage_access.docker_runtime import DockerRuntime

            runtime = DockerRuntime(workspace, registry)
            if runtime.container_id_strict(instance_id, all_containers=True):
                return False
        except Exception:  # noqa: BLE001 — 无法观测时保守回退常规恢复，不回滚
            log.debug("daemon 自愈：容器状态无法确认，回退常规恢复", exc_info=True)
            return False
        target = rollback_mod.select_rollback_target(
            workspace,
            registry,
            instance_id,
            exclude_build_id=op.get("buildId"),
        )
        if target is None:
            return False
        rollback_mod.rollback_instance(
            workspace,
            config,
            registry,
            instance_id,
            to_build_id=int(target["id"]),
            yes=True,
            source="daemon-self-heal",
            run_alias_guard=False,
        )
        registry.add_event(
            instance_id,
            "rollback_self_heal",
            f"daemon 自愈：最近一次操作失败且容器缺失，已拉回上一可用版本"
            f"（构建 #{target['id']}，镜像 {target['image_ref']}）",
        )
        return True
    except Exception as exc:  # noqa: BLE001 — 回退常规恢复
        log.warning("daemon 自愈拉回上一可用版本失败（回退常规恢复）：%s", exc)
        return False


def reconcile(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    restarter: Callable[[Workspace, Config, Registry, str], None] | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[str]:
    """DEV-042 / BUG-079：开机/守护自愈——恢复 ``desired=running`` 但实际未在跑的实例。

    扫描 registry，对期望运行却掉线的实例逐一调用 ``restarter``（默认
    :func:`~local_webpage_access.lifecycle.start_instance`，幂等——已 running 则无操作，
    builtin 静态进程死了会重新 spawn，容器走轻量 ``compose start``）。返回被尝试恢复的
    instance_id 列表（成功与否各实例独立处理，单实例失败不中断整体）。

    跳过条件：

    * ``desired_state≠running``（用户已停止，不该被拉起）；
    * ``status ∈ {pending, queued}``，或 ``building`` 且仍有活跃 builds 行；
    * registry 标 ``running`` 且 :func:`~local_webpage_access.lifecycle.observe_status`
      仍判定为 running（含 BUG-079：陈旧 running 经观测验证后才恢复）；
    * Caddy 后端且网关被显式关闭（``run/gateway.json enabled=false``）——此时静态
      实例呈 ``gateway_down`` 是网关层决策，重启实例会触发 ``ensure_caddy_running``
      把 master 拉起，与用户的 ``lwa gateway off`` 冲突，故跳过。

    builtin 静态进程存活监管由本函数在 watcher 周期调用实现：进程死了 → observe 偏离 →
    下一轮 reconcile 重新 spawn。
    """
    from local_webpage_access.access_workflow import maybe_throttled_lan_refresh
    from local_webpage_access.lan_policy import config_with_latest_lan_policy
    from local_webpage_access.lifecycle import observe_status, start_instance

    config = config_with_latest_lan_policy(workspace, config)
    # daemon 为长驻进程：每轮重读磁盘最新 visibility 配置段（含应用 LAN 网段、
    # 管理范围、出口开关与默认值），配置损坏时保留上一份已验证配置。
    try:
        from local_webpage_access.config import load_config

        fresh_config = load_config(workspace)
        # 只刷新可见范围策略段，保留调用方/本进程其余运行期配置（如自愈开关）。
        config = config.model_copy(
            update={"visibility": getattr(fresh_config, "visibility", None)}
        )
    except Exception:  # noqa: BLE001
        log.debug("daemon reconcile 重读配置失败，保留当前配置", exc_info=True)

    # IMP-040 R4：无管理页时也周期自愈落盘 lanUrl（与列表旁路共用节流 helper）
    try:
        maybe_throttled_lan_refresh(workspace, config, registry)
    except Exception:  # noqa: BLE001
        log.debug("daemon reconcile LAN refresh 失败", exc_info=True)

    # start_instance 返回 Manifest；类型上宽于 Optional restarter 形参，故用局部绑定。
    if restarter is None:
        def _reconcile_start(
            ws: Workspace, cfg: Config, reg: Registry, iid: str
        ) -> object:
            return start_instance(ws, cfg, reg, iid, from_reconcile=True)

        do_restart: Callable[[Workspace, Config, Registry, str], object] = _reconcile_start
    else:
        do_restart = restarter
    # Full Profile：后台能力闭环未 ready 时，容器自动纠正整轮 fail-closed；
    # 静态实例仍可按自身网关状态恢复。
    full_containers_blocked = False
    try:
        from local_webpage_access.capability import collect_capability_report

        cap = collect_capability_report(
            workspace_root=workspace.root,
            role="daemon",
            config_profile=getattr(config, "profile", None),
        )
        full_containers_blocked = cap.profile == "full" and cap.overall != "ready"
        if full_containers_blocked:
            log.warning(
                "daemon reconcile: Full Profile 能力未闭环（overall=%s），本轮跳过容器自动纠正",
                cap.overall,
            )
    except Exception as exc:  # noqa: BLE001
        if getattr(config, "profile", None) == "full":
            full_containers_blocked = True
            log.warning("daemon reconcile: Full 能力探测失败，跳过容器自动纠正：%s", exc)

    # Caddy 后端：判断网关是否被显式关闭（避免与 lwa gateway off 冲突）
    caddy_gateway_off = False
    try:
        from local_webpage_access.static_gateway import StaticGateway

        if StaticGateway(workspace, config).detect_backend() == "caddy":
            from local_webpage_access.gateway_service import read_state as _read_gw

            gw = _read_gw(workspace)
            if gw is not None and not gw.enabled:
                caddy_gateway_off = True
    except Exception:  # noqa: BLE001 — 探测失败不影响主流程，按可恢复处理
        pass

    # IMP-033 §13.5.3：Full / 容器路径上观测失败时禁止自动纠正
    _OBS_BLOCK = {
        "permission_denied",
        "daemon_unavailable",
        "timeout",
        "unknown",
        "parse_error",
    }

    restarted: list[str] = []
    for row in registry.list_instances():
        if row.get("desired_state") != "running":
            continue
        iid = row["id"]
        failure_key = (str(workspace.root), iid)
        runtime = row.get("runtime")
        if runtime == "docker-compose" and _reconcile_circuit_blocks(workspace, iid):
            continue
        failure_state = _reconcile_failures.get(failure_key)
        if failure_state is not None and monotonic() < failure_state[1]:
            continue
        registry_status = row.get("status")
        if runtime == "docker-compose" and full_containers_blocked:
            continue
        # pending/queued：过渡态，交给对应流程收尾，不 observe 不强拉。
        # building：若仍有活跃 builds 则跳过；无活跃构建（关机打断的 host_static 等）
        # 不得永久挡住自愈（BUG-166）。
        if registry_status in ("pending", "queued"):
            continue
        if registry_status == "building":
            from local_webpage_access.status import has_active_build

            if has_active_build(registry, iid, workspace=workspace, config=config):
                continue
        # BUG-079：registry 标 running 可能陈旧（宿主机重启/进程异常退出后未刷新），
        # observe 验证真实状态——若实际已掉线则按偏离处理；其余非 running 态
        # （stopped/failed/gateway_down/config_invalid/孤儿 building）本就是已知未运行，直接恢复。
        actual_status = registry_status
        if runtime == "docker-compose" or registry_status == "running":
            try:
                actual_status = observe_status(workspace, config, registry, iid).value
            except Exception as exc:  # noqa: BLE001 — 观测失败保守视为仍 running，跳过
                log.debug("daemon reconcile: 观测 %s 失败，保守跳过：%s", iid, exc)
                continue
        elif registry_status == "building":
            # 无活跃构建的 building：先 observe；若已可探活则不必 start。
            try:
                actual_status = observe_status(workspace, config, registry, iid).value
            except Exception as exc:  # noqa: BLE001
                log.debug("daemon reconcile: 观测 building %s 失败：%s", iid, exc)
                actual_status = registry_status
        # 观测后重新读 row：permission/timeout 等不得自动 start/stop/rebuild
        fresh = registry.get_instance(iid) or row
        obs_err = fresh.get("observation_error") or fresh.get("runtime_access")
        if runtime == "docker-compose" and obs_err in _OBS_BLOCK:
            log.warning(
                "daemon reconcile: 跳过容器 %s（observationError=%s，保持 lastTrustedState）",
                iid,
                obs_err,
            )
            with contextlib.suppress(Exception):
                registry.add_event(
                    iid,
                    "reconcile_skipped",
                    f"观测失败禁止自动纠正 observationError={obs_err}",
                )
            continue
        if actual_status == "running":
            _reconcile_failures.pop(failure_key, None)
            continue
        if caddy_gateway_off and runtime == "shared-static":
            log.debug("daemon reconcile: 网关被显式关闭，跳过 caddy 静态实例 %s", iid)
            continue
        # issue#1 问题3：刚进入 failed 的实例先退避一轮（seed 一次失败计数）。
        # Gate-C 探针失败回滚后 desired 仍是 running，若下一 tick 立即自动重建，
        # 会长时间持有 lifecycle 锁，与用户手工 restart 相撞（30s 锁超时假象）。
        # 探针失败基本是确定性的，等一个 backoff 周期再自动重试更稳妥；
        # 陈旧失败（updated_at 早于退避窗口，如宿主机重启前）保持立即自愈。
        if registry_status == "failed" and failure_state is None:
            try:
                failed_at = datetime.fromisoformat(str(row.get("updated_at") or "")).timestamp()
            except (ValueError, TypeError):
                failed_at = 0.0
            if failed_at and time.time() - failed_at < RECONCILE_BACKOFF_BASE_SECONDS:
                _reconcile_failures[failure_key] = (
                    1,
                    monotonic() + RECONCILE_BACKOFF_BASE_SECONDS,
                )
                log.info(
                    "daemon reconcile: 实例 %s 刚失败，本轮退避 %ds 后再自动重试",
                    iid,
                    int(RECONCILE_BACKOFF_BASE_SECONDS),
                )
                continue
        try:
            # 评审-组4：从读取快照到此处可能已过 observe/backoff 多步；期间用户
            # 可能恰好 `lwa stop`（desired→stopped）。拉起前复核最新期望态，
            # 避免把刚停的实例又拉起来（下次 tick 才再停，违背用户意图）。
            fresh = registry.get_instance(iid) or {}
            if str(fresh.get("desired_state") or "") != "running":
                log.info("daemon reconcile: 实例 %s 期望态已变为 %s，跳过拉起",
                         iid, fresh.get("desired_state"))
                continue
            # issue #16 / BUG-603：CLI 触发的构建失败只留在 lwa.log，daemon 的
            # 自动重试恢复又只写 daemon.log（IMP-034 按进程分文件），运维盯
            # lwa.log 会误判"构建卡死"。恢复的起止在此镜像一条到 lwa.log，
            # 完整 lifecycle_stage 由 hosting._stage 镜像（见 hosting.py）。
            # S3-01 / DEV-157：最近一次操作失败且容器缺失时，优先拉回上一可用
            # 镜像版本（selfHealPreferLastGood，默认开），而不是按当前源码重建。
            from local_webpage_access.build_sources import manual_build_blocks_heal

            blocked = manual_build_blocks_heal(workspace, iid)
            if blocked:
                log.info(
                    "daemon reconcile: 实例 %s 存在手动构建（%s），自愈让路",
                    iid,
                    blocked.get("reason"),
                )
                continue
            if (
                runtime == "docker-compose"
                and getattr(config, "selfHealPreferLastGood", True)
                and _try_last_good_rollback(workspace, config, registry, iid)
            ):
                _reconcile_failures.pop(failure_key, None)
                _reconcile_circuit_clear(workspace, iid)
                restarted.append(iid)
                log.info(
                    "daemon reconcile: 实例 %s 已拉回上一可用镜像版本（selfHealPreferLastGood）",
                    iid,
                )
                _mirror_recovery_to_lwa_log(
                    workspace,
                    f"daemon 自愈：实例 {iid} 已拉回上一可用镜像版本（最近一次操作失败"
                    "且容器缺失，selfHealPreferLastGood=true；data/ 未回滚）",
                )
                continue
            _mirror_recovery_to_lwa_log(
                workspace,
                f"daemon 自动恢复开始：实例 {iid} 状态偏离（{actual_status}，"
                f"desired=running），将持有实例锁执行恢复（完整阶段日志见 logs/daemon.log）",
            )
            do_restart(workspace, config, registry, iid)
            _reconcile_failures.pop(failure_key, None)
            if runtime == "docker-compose":
                _reconcile_circuit_clear(workspace, iid)
            restarted.append(iid)
            log.info("daemon reconcile: 恢复实例 %s（%s → running）", iid, actual_status or "?")
            if actual_status == "failed":
                _mirror_recovery_to_lwa_log(
                    workspace,
                    f"daemon 自愈成功：实例 {iid}（failed → running）："
                    f"此前的失败操作（如构建失败）已由 daemon 自动重试并恢复",
                )
            else:
                _mirror_recovery_to_lwa_log(
                    workspace,
                    f"daemon 自愈成功：实例 {iid}（{actual_status} → running）",
                )
            with contextlib.suppress(Exception):
                registry.add_event(
                    iid,
                    "reconcile",
                    f"daemon 自愈：desired=running 但状态偏离（{actual_status}），已自动恢复",
                )
        except Exception as exc:  # noqa: BLE001 — 单实例恢复失败不中断
            previous_failures = _reconcile_failures.get(failure_key, (0, 0.0))[0]
            failures = previous_failures + 1
            delay = min(
                RECONCILE_BACKOFF_BASE_SECONDS * (2 ** (failures - 1)),
                RECONCILE_BACKOFF_MAX_SECONDS,
            )
            _reconcile_failures[failure_key] = (failures, monotonic() + delay)
            if runtime == "docker-compose":
                _reconcile_circuit_record(workspace, iid)
            log.warning("daemon reconcile: 恢复 %s 失败：%s", iid, exc)
            _mirror_recovery_to_lwa_log(
                workspace,
                f"daemon 自愈失败：实例 {iid}：{exc}"
                f"（daemon 将按退避周期自动重试，无需手动干预）",
                level="WARNING",
            )
    return restarted


# ---- watcher 主循环（WBS-21.05~10）-----------------------------------------


def run_watcher(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    stop_event: threading.Event | None = None,
    poll_interval: float | None = None,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
    process_fn: Callable[[Workspace, Config, Registry, Path], dict[str, Any]] | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    heartbeat: Callable[[], None] | None = None,
    supervise: Callable[[Workspace, Config, Registry], Any] | None = None,
    supervise_interval: float = DEFAULT_SUPERVISE_INTERVAL,
    heartbeat_interval: float | None = None,
    capability_refresh_interval: float = DEFAULT_CAPABILITY_REFRESH_INTERVAL,
    capability_initial_delay: float = DEFAULT_CAPABILITY_INITIAL_DELAY,
    consistency_check: Callable[[Workspace, Config, Registry], Any] | None = None,
    consistency_interval: float = DEFAULT_CONSISTENCY_INTERVAL,
) -> None:
    """watcher 主循环（可注入 stop_event/process_fn/heartbeat/supervise，便于单测）。

    退出条件：``stop_event`` 被置位，或状态文件 ``enabled`` 被外部置为 False
    （``lwa daemon off`` 设置）。每轮起始调用 ``heartbeat``（若提供），刷新
    锁心跳以供 :func:`_lock_is_stale` 超时回收判定（BUG-030）。

    BUG-190：``heartbeat`` 还由一个独立后台线程按 ``heartbeat_interval`` 周期
    调用（默认 :data:`LOCK_HEARTBEAT_TIMEOUT` / 4）。单轮 ``process_fn``
    （容器构建、多实例 reconcile）可能远超锁心跳超时（60s），仅靠轮间刷新会让
    锁被 :func:`_lock_is_stale` 误判 stale、产生重复 watcher。后台线程在
    run_watcher 生命周期内持续刷新，与每轮起始的回调互补（对照 instance_lock
    的心跳线程 BUG-046，lifecycle.py）。

    DEV-042：``supervise`` 每隔 ``supervise_interval`` 秒调用一次（默认
    :func:`reconcile`），周期恢复 ``desired=running`` 但掉线的实例，实现
    builtin 静态进程存活监管。

    BUG-407：按 ``capability_initial_delay``（默认 15s）再探一次能力，之后按
    ``capability_refresh_interval``（默认 300s）周期刷新 ``capability-daemon.json``，
    与 manager/gateway 对齐，吸收 systemd 三 unit 同启竞态。

    issue #29：探测结果显示 Docker 未就绪（unavailable/daemon_unavailable）时
    改走短退避快探（10s→20s→40s，封顶 60s），恢复 ready 后回到长周期。
    """
    stop_event = stop_event or threading.Event()
    poll_interval = poll_interval if poll_interval is not None else DEFAULT_POLL_INTERVAL
    process_fn = process_fn or process_zip
    stable_seconds = _effective_stable_seconds(stable_seconds, poll_interval)
    if heartbeat_interval is None:
        heartbeat_interval = LOCK_HEARTBEAT_TIMEOUT / 4
    fingerprints: dict[str, _FileFingerprint] = {}
    # BUG-297：按 processed_key 累计连续失败次数，超阈值进死信。
    fail_counts: dict[str, int] = {}

    log.info("daemon watcher 启动（poll=%.1fs）", poll_interval)
    last_supervise = clock()
    last_consistency = clock()
    # _main 启动时已探过一次；此处先等 initial_delay 再探，之后走 refresh 周期。
    next_capability_at = clock() + max(0.0, float(capability_initial_delay))
    capability_period = max(1.0, float(capability_refresh_interval))
    # issue #29：Docker 未就绪的连续探测次数，驱动短退避快探。
    capability_retry_streak = 0
    heartbeat_context = (
        _heartbeat_refresh(heartbeat, heartbeat_interval)
        if heartbeat is not None
        else contextlib.nullcontext()
    )
    with heartbeat_context:
        while not stop_event.is_set():
            # 每轮起始刷新心跳，让卡死可被 _lock_is_stale 探测
            if heartbeat is not None:
                heartbeat()
            # 外部 off：状态文件 enabled=False → 退出
            state = read_state(workspace)
            if state is not None and not state.enabled:
                log.info("daemon 状态为 disabled，退出 watcher")
                break

            # DEV-042：周期自愈——定期恢复 desired=running 但掉线的实例
            if supervise is not None and (clock() - last_supervise) >= supervise_interval:
                last_supervise = clock()
                try:
                    supervise(workspace, config, registry)
                except Exception:  # noqa: BLE001 — 自愈失败不中断 watcher
                    log.exception("daemon supervise（reconcile）失败")

            # S3-02：副本一致性周期巡检（只读；失败不中断 watcher）
            if consistency_check is not None and (clock() - last_consistency) >= consistency_interval:
                last_consistency = clock()
                try:
                    consistency_check(workspace, config, registry)
                except Exception:  # noqa: BLE001 — 巡检失败不中断 watcher
                    log.exception("daemon 副本一致性巡检失败")

            # BUG-407：周期刷新能力缓存（启动后 initial_delay，再按 refresh 周期）
            now_ts = clock()
            if now_ts >= next_capability_at:
                next_capability_at = now_ts + capability_period
                try:
                    docker_state = _probe_daemon_capability(workspace, config)
                except Exception:  # noqa: BLE001 — 能力探测失败不中断 watcher
                    log.exception("daemon 周期能力自检失败")
                    docker_state = None
                # issue #29：Docker 未就绪（如 macOS 重启后 Docker Desktop 晚起）
                # 改走 10s→20s→40s 短退避快探（封顶 60s），恢复 ready 回到长周期。
                if docker_state_pending(docker_state):
                    capability_retry_streak += 1
                    retry_delay = capability_retry_delay(
                        capability_retry_streak,
                        base=CAPABILITY_RETRY_BACKOFF_BASE,
                        max_delay=CAPABILITY_RETRY_BACKOFF_MAX,
                    )
                    next_capability_at = now_ts + min(retry_delay, capability_period)
                else:
                    capability_retry_streak = 0

            processed = load_processed_set(workspace)
            for zip_path in scan_inbox(workspace):
                key = processed_key(zip_path)
                if key in processed:
                    # BUG-337：命中已处理指纹时仍归档移出 inbox，避免永久滞留。
                    archived = _archive_processed_zip(workspace, zip_path)
                    if archived is not None:
                        log.info(
                            "daemon: 重复投递 %s 已归档，不再滞留 inbox",
                            zip_path.name,
                        )
                    continue
                previous = fingerprints.get(str(zip_path))
                stable, fp = is_file_stable(
                    zip_path, previous, now_ts=clock(), stable_seconds=stable_seconds
                )
                fingerprints[str(zip_path)] = fp
                if not stable:
                    log.debug("daemon: %s 尚未稳定，等待", zip_path.name)
                    continue
                log.info("daemon: 处理 %s", zip_path.name)
                summary = process_fn(workspace, config, registry, zip_path)
                if isinstance(summary, dict) and summary.get("action") == "failed":
                    # BUG-297：连续失败计数；超阈值移入 inbox/failed/ 停止无限重试。
                    count = fail_counts.get(key, 0) + 1
                    fail_counts[key] = count
                    max_attempts = DEFAULT_FAILED_ZIP_MAX_ATTEMPTS
                    if count >= max_attempts:
                        archived = _archive_failed_zip(workspace, zip_path)
                        if archived is not None:
                            fail_counts.pop(key, None)
                            log.warning(
                                "daemon: %s 连续失败 %d 次，已移入 inbox/failed/",
                                zip_path.name,
                                count,
                            )
                        else:
                            log.warning(
                                "daemon: %s 连续失败 %d 次且死信归档失败，下轮再试",
                                zip_path.name,
                                count,
                            )
                    else:
                        log.warning(
                            "daemon: %s 处理失败（%d/%d），保留待下轮重试",
                            zip_path.name,
                            count,
                            max_attempts,
                        )
                else:
                    fail_counts.pop(key, None)
                    # 先归档成功再标记 processed，避免归档失败后 zip 留在 inbox
                    # 却被永久跳过。
                    archived = _archive_processed_zip(workspace, zip_path)
                    if archived is not None:
                        processed.append(key)
                        processed.append(str(zip_path))
                        save_processed_set(workspace, processed)
                        log.info("daemon: %s 已归档至 inbox/processed/", zip_path.name)
                    else:
                        log.warning(
                            "daemon: %s 归档失败，本轮不标记 processed，下轮重试",
                            zip_path.name,
                        )
                # 处理完成后从指纹表移除，避免无界增长
                fingerprints.pop(str(zip_path), None)

            if stop_event.wait(poll_interval):
                break

    log.info("daemon watcher 已停止")


# ---- 启停子进程（WBS-21.01/02）---------------------------------------------


def _spawn_watcher(workspace: Workspace, poll_interval: float) -> int:
    """以独立子进程启动 watcher，返回 PID。"""
    root = str(workspace.root)
    cmd = [
        sys.executable,
        "-m",
        "local_webpage_access.daemon",
        "--workspace",
        root,
        "--poll",
        str(poll_interval),
    ]
    popen_kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    # 036.09：正式支持不含 Windows 原生；DETACHED_PROCESS 启动路径已删除。
    if sys.platform == "win32":
        raise RuntimeError(
            "Windows 原生不受支持；无法启动 LWA daemon，"
            "请在 WSL2 的 Ubuntu/Debian 中运行（IMP-036 / 036.09）"
        )
    popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **popen_kwargs)  # noqa: S603
    return int(proc.pid)


@contextlib.contextmanager
def daemon_start_lock(workspace: Workspace, *, timeout: float = 5.0) -> Iterator[None]:
    """串行化 ``daemon on``，避免并发父进程各自 spawn watcher。"""
    with _START_LOCK_MUTEX:
        path = start_lock_path(workspace)
        path.parent.mkdir(parents=True, exist_ok=True)
        from local_webpage_access.file_lock import (
            ensure_lockable,
            release_exclusive,
            try_acquire_exclusive,
        )

        fd: int | None = None
        acquired = False
        deadline = time.monotonic() + timeout
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            ensure_lockable(fd)
            while True:
                try:
                    try_acquire_exclusive(fd)
                    os.write(fd, f"{os.getpid()}\n".encode())
                    acquired = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise LifecycleError("daemon 启动锁被占用，稍后重试")
                    time.sleep(0.05)
            yield
        finally:
            if acquired:
                with contextlib.suppress(OSError):
                    release_exclusive(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
            with contextlib.suppress(FileNotFoundError, PermissionError):
                path.unlink()


def _lock_pid(path: Path) -> int | None:
    try:
        content = path.read_text(encoding="utf-8").strip().splitlines()
        return int(content[0]) if content else None
    except (OSError, ValueError):
        return None


def _live_watcher_lock_pid(workspace: Workspace) -> int | None:
    path = lock_path(workspace)
    if not path.is_file() or _lock_is_stale(path):
        return None
    pid = _lock_pid(path)
    return pid if pid and is_pid_alive(pid) else None


def _wait_for_watcher_start(
    workspace: Workspace, pid: int, *, timeout: float = DAEMON_START_TIMEOUT
) -> bool:
    """等待 watcher 子进程拿到运行锁；进程提前退出则返回 False。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return False
        lock_pid = _live_watcher_lock_pid(workspace)
        if lock_pid == pid:
            return True
        time.sleep(0.05)
    return False


def start_daemon(
    workspace: Workspace,
    config: Config,
    *,
    poll_interval: float | None = None,
    source: str = "manual",
) -> int:
    """``lwa daemon on``：持久化 enabled 并以子进程启动 watcher（WBS-21.01）。

    ``source`` 标记启动来源，仅写入失败观测（IMP-064.02）。

    若已有 watcher 在跑，直接返回其 PID。返回当前 watcher PID。
    """
    # BUG-235：能力缓存改由 watcher 子进程 _main 以真实身份写入，父 CLI 不得冒充
    from local_webpage_access.visibility_runtime import assert_workspace_startable

    try:
        assert_workspace_startable(workspace, config)
    except ValueError as exc:
        raise LifecycleError(str(exc)) from exc

    with daemon_start_lock(workspace):
        state = read_state(workspace)
        if state and state.enabled and state.pid and is_running(workspace):
            log.info("daemon 已在运行（pid=%s），不重复启动", state.pid)
            # IMP-064.06：已在运行早退清零连续失败计数。
            if has_start_failures(state):
                clear_start_failures(state)
                write_state(workspace, state)
            return int(state.pid)

        existing_pid = _live_watcher_lock_pid(workspace)
        if existing_pid is not None:
            poll = poll_interval if poll_interval is not None else DEFAULT_POLL_INTERVAL
            write_state(
                workspace,
                DaemonState(
                    enabled=True,
                    pid=existing_pid,
                    started_at=now_iso(),
                    poll_interval=poll,
                ),
            )
            log.info("daemon 已由运行锁恢复状态（pid=%s）", existing_pid)
            return existing_pid

        poll = poll_interval if poll_interval is not None else DEFAULT_POLL_INTERVAL
        # IMP-064.02：on 入口先断言意图（enabled=True）再 spawn——失败只写
        # 失败观测，意图保持开。
        state = DaemonState(
            enabled=True,
            pid=state.pid if state else None,
            started_at=state.started_at if state else None,
            poll_interval=poll,
            last_start_error=state.last_start_error if state else None,
            consecutive_start_failures=(
                state.consecutive_start_failures if state else 0
            ),
        )
        write_state(workspace, state)
        try:
            pid = _spawn_watcher(workspace, poll)
        except Exception as exc:  # noqa: BLE001 — spawn 失败同样写失败观测
            state.pid = None
            record_start_failure(state, f"daemon 子进程 spawn 失败：{exc}", source=source)
            write_state(workspace, state)
            raise
        state.pid = pid
        state.started_at = now_iso()
        write_state(workspace, state)
        if not _wait_for_watcher_start(workspace, pid):
            # IMP-064.02：握手失败只写失败观测 + 清 pid，绝不写 enabled=False。
            state.pid = None
            record_start_failure(
                state,
                f"daemon 子进程启动失败或已退出（pid={pid}）",
                source=source,
            )
            write_state(workspace, state)
            if is_pid_alive(pid):
                _terminate_pid(pid, timeout=1.0)
            raise LifecycleError(
                f"daemon 子进程启动失败或已退出（pid={pid}）",
                pid=pid,
            )
        # IMP-064.02/064.06：启动成功清零失败计数。
        clear_start_failures(state)
        write_state(workspace, state)
        log.info("daemon 已启动（pid=%s, poll=%.1fs）", pid, poll)
        return pid


def stop_daemon(workspace: Workspace) -> bool:
    """``lwa daemon off``：持久化 disabled 并终止 watcher（WBS-21.02）。

    W17.2：与 ``start_daemon`` 共用启动锁，避免启停并发交错。返回是否成功
    终止（或本就未运行）。
    """
    with daemon_start_lock(workspace):
        return _stop_daemon_locked(workspace)


def _stop_daemon_locked(workspace: Workspace) -> bool:
    state = read_state(workspace)
    if state is None:
        return True
    # 先把 enabled 置 False，watcher 下一轮也会自行退出
    state.enabled = False
    write_state(workspace, state)

    stopped = True
    if state.pid:
        # BUG-125：PID 可能已被系统复用。仅终止命令行同时属于 daemon 与本工作区
        # 的进程；身份不匹配视为陈旧状态，绝不误杀无关进程。
        if is_pid_alive(state.pid) and not pid_cmdline_contains(
            state.pid,
            "local_webpage_access.daemon",
            str(workspace.root),
        ):
            # BUG-776：查询失败/不可读（None）≠ 明确不属于——归属无法确认时
            # 不终止、不清 PID/锁，返回 False 由调用方阻断或重试。
            if read_pid_cmdline(state.pid) is None:
                log.warning("daemon PID %s 命令行不可读，归属无法确认，未终止", state.pid)
                return False
            log.warning("daemon PID %s 身份不匹配，按陈旧状态清理", state.pid)
            stopped = True
        else:
            stopped = _terminate_pid(state.pid)
    # BUG-192：仅当确实终止成功才清理锁文件。终止失败（进程仍存活、持锁——可能被
    # 监督器抢救）时删锁会让其他 watcher 误判无主并发启动，叠加 stuck/重复进程产生
    # 无锁 watcher。状态文件保留为 disabled 供 status 查询与重试。
    if stopped:
        with contextlib.suppress(FileNotFoundError, PermissionError):
            lock_path(workspace).unlink()
        try:
            from local_webpage_access.capability import clear_capability_cache

            clear_capability_cache(workspace.root, "daemon")
        except Exception:  # noqa: BLE001
            pass
        # IMP-064.06：用户级 off 重置失败观测。
        clear_start_failures(state)
        state.pid = None
        write_state(workspace, state)
        log.info("daemon 已停止")
    else:
        log.warning("daemon 终止失败（pid=%s 仍存活），保留锁文件供重试", state.pid)
    return stopped


def stop_daemon_internal(workspace: Workspace) -> bool:
    """IMP-064.03：内部停止原语——SIGTERM 终止 watcher 但**不改用户意图**。

    供 ``updater.restart_daemon`` 主序列使用。不得走「先写 enabled=False 赶
    watcher 自退」的用户级路径（那会污染意图）；写盘只清 ``pid``。watcher 的
    优雅信号处理会等当前轮收尾后退出。W17.2：与启动共用启动锁。
    """
    with daemon_start_lock(workspace):
        return _stop_daemon_internal_locked(workspace)


def _stop_daemon_internal_locked(workspace: Workspace) -> bool:
    state = read_state(workspace)
    if state is None:
        return True
    stopped = True
    if state.pid:
        cmdline = read_pid_cmdline(state.pid)
        if cmdline is None:
            # 身份不可读不等于已退出：保留状态，禁止把未知进程交给替换启动。
            log.warning("daemon PID %s 命令行不可读，保留状态供重试", state.pid)
            stopped = False
        elif not pid_cmdline_contains(
            state.pid,
            "local_webpage_access.daemon",
            str(workspace.root),
        ):
            log.warning("daemon PID %s 身份不匹配，按陈旧状态清理", state.pid)
            stopped = True
        else:
            stopped = _terminate_pid(state.pid)
    if stopped:
        with contextlib.suppress(FileNotFoundError, PermissionError):
            lock_path(workspace).unlink()
        try:
            from local_webpage_access.capability import clear_capability_cache

            clear_capability_cache(workspace.root, "daemon")
        except Exception:  # noqa: BLE001
            pass
        # 只清运行观测：pid=None，enabled 保持原值（064.03 核心契约）
        state.pid = None
        write_state(workspace, state)
        log.info("daemon 已内部停止（意图保持 enabled=%s）", state.enabled)
    else:
        log.warning("daemon 内部停止失败（pid=%s 仍存活）", state.pid)
    return stopped


def daemon_status(workspace: Workspace) -> dict[str, Any]:
    """``lwa daemon status``：返回状态摘要（WBS-21.03）。"""
    from local_webpage_access.service_failures import failure_note

    state = read_state(workspace)
    running = is_running(workspace)
    return {
        "running": running,
        "enabled": bool(state and state.enabled),
        "pid": state.pid if state else None,
        "startedAt": state.started_at if state else None,
        "pollInterval": state.poll_interval if state else DEFAULT_POLL_INTERVAL,
        # IMP-064.05：透出失败观测
        "lastStartError": (
            state.last_start_error.to_dict() if state and state.last_start_error else None
        ),
        "consecutiveStartFailures": (
            state.consecutive_start_failures if state else 0
        ),
        "lastStartErrorNote": failure_note(state) if state else None,
    }


# ---- CLI 入口（``python -m local_webpage_access.daemon --workspace ...``）-------


def _probe_daemon_capability(workspace: Workspace, config: Config) -> str | None:
    """以 watcher 真实身份探测并写入 daemon capability 缓存。

    返回本次探测的 ``dockerAccess``（供 issue #29 短退避快探调度判定）；
    探测失败返回 ``None``（保持原长周期）。
    """
    try:
        from local_webpage_access.capability import (
            collect_capability_report,
            log_capability_probe,
            write_capability_cache,
        )

        report = collect_capability_report(
            workspace_root=workspace.root,
            role="daemon",
            config_profile=getattr(config, "profile", None),
            # BUG-406：合并 manager/gateway 存活缓存，避免 Full overall 因 peer
            # 字段 unknown 永久假红。
            include_backend_cached=True,
        )
        level = "WARNING" if report.docker_access == "permission_denied" else "INFO"
        log_capability_probe("daemon", report, level=level)
        write_capability_cache(workspace.root, "daemon", report)
        return report.docker_access
    except Exception:  # noqa: BLE001
        log.exception("daemon 能力自检失败")
        return None


@contextlib.contextmanager
def _graceful_stop_signals(stop_event: threading.Event) -> Iterator[None]:
    """SIGTERM/SIGINT 只请求退出，等待当前轮导入/自愈自然收尾。"""
    import signal

    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous: dict[int, Any] = {}

    def _request_stop(signum: int, _frame: Any) -> None:
        log.info("daemon 收到信号 %s，等待当前任务收尾后退出", signum)
        stop_event.set()

    signals = [signal.SIGTERM, signal.SIGINT]
    try:
        for sig in signals:
            previous[sig] = signal.signal(sig, _request_stop)
        yield
    finally:
        for restore_sig, handler in previous.items():
            signal.signal(restore_sig, handler)


def run_service_main() -> int:
    """与 manager/gateway 对齐的服务入口别名（IMP-036）。"""
    return _main()


def _main() -> int:
    """watcher 子进程入口：解析参数并运行 watcher 主循环。"""
    import argparse

    from local_webpage_access.logging import setup_logging

    parser = argparse.ArgumentParser(prog="lwa-daemon", description="lwa inbox watcher")
    parser.add_argument("--workspace", "-w", required=True, help="工作区根目录")
    parser.add_argument("--poll", type=float, default=DEFAULT_POLL_INTERVAL, help="轮询间隔（秒）")
    parser.add_argument("--log-level", default="INFO", help="日志级别")
    args = parser.parse_args()

    # IMP-036：服务直入口平台门禁（防止绕过 CLI）
    from local_webpage_access.platform_support import require_supported_platform

    require_supported_platform()

    workspace = Workspace(Path(args.workspace).resolve())
    if not workspace.config_path.is_file():
        # 尚无工作区时只能控制台报错
        setup_logging(level=args.log_level.upper())
        log.error("工作区未初始化：%s", workspace.root)
        return 2

    from local_webpage_access.config import load_config

    config = load_config(workspace)
    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        uses_visibility_model,
    )
    from local_webpage_access.visibility_service import verify_workspace_host

    # W09-B16：启动守卫先于 ensure_workspace_dirs/日志落盘/Registry，旧配置的
    # recovery_required 同样拒绝启动 daemon。
    try:
        assert_workspace_startable(workspace, config)
    except Exception as exc:  # noqa: BLE001 — 恢复/冲突状态拒绝启动 daemon
        setup_logging(level=args.log_level.upper())
        log.error("工作区不可启动：%s", exc)
        return 1

    workspace.ensure_workspace_dirs()
    attach_daemon_log_handler(workspace, level=args.log_level.upper())
    # issue #16 / BUG-603、S2-08 / issue #59：标记本进程为 daemon——阶段记录
    # 按来源把 lifecycle_stage 镜像到 lwa.log，运维盯主日志也能看到恢复路径
    # 的阶段。LWA_OP_SOURCE 强制赋值（本进程由 CLI spawn，env 可能继承 cli）。
    os.environ.setdefault(_DAEMON_PROCESS_MARKER, "1")
    from local_webpage_access.logging import set_op_source

    set_op_source("daemon")
    # 抢占单实例锁；已有 daemon 在跑则直接退出
    try:
        with daemon_lock(workspace):
            # IMP-030/BUG-146：前台入口（含 launchd/systemd 监管与 detached spawn）
            # 抢到锁后立即把自身 pid 回写 daemon.json，使 is_running / `lwa daemon off`
            # 能识别前台 watcher——不再依赖 `lwa daemon on` 事后补写。
            write_state(
                workspace,
                DaemonState(
                    enabled=True,
                    pid=os.getpid(),
                    started_at=now_iso(),
                    poll_interval=args.poll,
                    bind_version=_bind_version(),
                    bind_revision=_bind_revision(),
                ),
            )
            # BUG-298：先拿运行锁再做可能阻塞 10s+ 的 Docker capability 探测，
            # 让父进程的启动握手能立即确认健康子进程。
            _probe_daemon_capability(workspace, config)
            reg = Registry(workspace.db_path)
            reg.open()
            if uses_visibility_model(config):
                try:
                    from local_webpage_access.visibility_runtime import (
                        migration_start_allowed,
                    )

                    host_check = verify_workspace_host(
                        reg,
                        workspace=workspace,
                        config=config,
                        _migration_child_lock_bypass=migration_start_allowed(workspace),
                    )
                    if host_check.get("restored"):
                        log.warning(
                            "工作区主机身份变化：已暂停公网入口 %d 个（路由撤回=%s）",
                            len(host_check.get("suspended") or []),
                            host_check.get("routesWithdrawn"),
                        )
                except Exception as exc:  # noqa: BLE001 — 核对失败不吞掉，记录并拒绝自动恢复
                    log.error("daemon 主机身份核对失败：%s", exc)
                    reg.close()
                    return 1

            def heartbeat() -> None:
                touch_lock_heartbeat(workspace)

            try:
                # DEV-042：启动即自愈一次——恢复上次退出/重启期间掉线的
                # desired=running 实例（builtin 静态进程 + 容器）。
                log.info("daemon 启动自愈开始")
                try:
                    with _heartbeat_refresh(heartbeat, LOCK_HEARTBEAT_TIMEOUT / 4):
                        recovered = reconcile(workspace, config, reg)
                    if recovered:
                        log.info("daemon 启动自愈：恢复 %d 个实例 %s", len(recovered), recovered)
                except Exception:  # noqa: BLE001 — 自愈失败不阻断 watcher
                    log.exception("daemon 启动 reconcile 失败")
                finally:
                    log.info("daemon 启动自愈结束")
                stop_event = threading.Event()
                with _graceful_stop_signals(stop_event):
                    run_watcher(
                        workspace,
                        config,
                        reg,
                        stop_event=stop_event,
                        poll_interval=args.poll,
                        heartbeat=heartbeat,
                        supervise=reconcile,
                        consistency_check=_run_consistency_patrol,
                    )
            finally:
                reg.close()
    except _DaemonLockBusy:
        log.warning("已有 daemon 实例在运行，退出")
        return 0
    except OSError:
        log.exception("daemon 运行期 IO 错误，异常退出")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(run_service_main())


__all__ = [
    "DaemonState",
    "run_service_main",
    "DEFAULT_POLL_INTERVAL",
    "DEFAULT_STABLE_SECONDS",
    "DEFAULT_SUPERVISE_INTERVAL",
    "DEFAULT_CAPABILITY_REFRESH_INTERVAL",
    "DEFAULT_CAPABILITY_INITIAL_DELAY",
    "CAPABILITY_RETRY_BACKOFF_BASE",
    "CAPABILITY_RETRY_BACKOFF_MAX",
    "read_state",
    "write_state",
    "clear_state",
    "state_path",
    "lock_path",
    "start_lock_path",
    "log_file_path",
    "is_pid_alive",
    "read_pid_cmdline",
    "pid_cmdline_contains",
    "is_running",
    "daemon_lock",
    "daemon_start_lock",
    "touch_lock_heartbeat",
    "LOCK_HEARTBEAT_TIMEOUT",
    "scan_inbox",
    "is_file_stable",
    "load_processed_set",
    "save_processed_set",
    "processed_key",
    "process_zip",
    "reconcile",
    "run_watcher",
    "start_daemon",
    "stop_daemon",
    "stop_daemon_internal",
    "daemon_status",
]
