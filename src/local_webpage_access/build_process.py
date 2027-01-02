"""构建子进程登记与可取消终止（IMP-039 / DEV-084）。

构建命令（npm / pip / docker compose）必须以独立进程组运行；取消时先 TERM
再 KILL 整棵树。进程内用登记表持有 ``Popen``；跨进程靠持久化的
worker_pid / pgid + 身份指纹，避免 PID 复用误杀无关进程。
"""

from __future__ import annotations

import codecs
import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import IO, Callable

from local_webpage_access.logging import get_logger

log = get_logger("build_process")

# 温和终止后等待秒数，再强制 KILL。
_TERM_GRACE_SECONDS = 5.0

# 线程局部：当前正在执行的构建实例（供 run_command / docker 执行器登记）。
_tls = threading.local()


@dataclass
class ActiveBuildProc:
    instance_id: str
    proc: subprocess.Popen
    identity: str
    registered_at: float
    pgid: int | None = None
    start_identity: str | None = None
    build_token: str | None = None


class BuildProcessHub:
    """进程内活动构建子进程登记表。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._procs: dict[str, ActiveBuildProc] = {}
        self._cancel_flags: dict[str, bool] = {}

    def request_cancel(
        self, instance_id: str, *, expected_token: str | None = None
    ) -> bool:
        """标记取消并尽力终止已登记子进程。返回是否找到本地进程。"""
        with self._lock:
            self._cancel_flags[instance_id] = True
            active = self._procs.get(instance_id)
        if active is None:
            return False
        if expected_token is not None and active.build_token != expected_token:
            log.warning(
                "跳过取消实例 %s：任务代次不匹配（期望 %s，实际 %s）",
                instance_id,
                expected_token,
                active.build_token,
            )
            return False
        if not (active.identity or "").strip():
            log.warning("未核实实例 %s 的进程身份（缺少启动标识），不发送终止信号", instance_id)
            return False
        kill_process_tree(active.proc, grace_seconds=_TERM_GRACE_SECONDS)
        return True

    def is_cancel_requested(self, instance_id: str) -> bool:
        with self._lock:
            return bool(self._cancel_flags.get(instance_id))

    def clear_cancel(self, instance_id: str) -> None:
        with self._lock:
            self._cancel_flags.pop(instance_id, None)

    def register(
        self,
        instance_id: str,
        proc: subprocess.Popen,
        *,
        identity: str = "",
        start_identity: str | None = None,
        build_token: str | None = None,
    ) -> None:
        pgid = None
        if sys.platform != "win32":
            with contextlib.suppress(Exception):
                pgid = os.getpgid(proc.pid)
        if start_identity is None:
            start_identity = process_start_identity(proc.pid)
        if build_token is None:
            build_token = current_build_token()
        with self._lock:
            self._procs[instance_id] = ActiveBuildProc(
                instance_id=instance_id,
                proc=proc,
                identity=identity or _proc_identity(proc.pid),
                registered_at=time.time(),
                pgid=pgid,
                start_identity=start_identity or None,
                build_token=build_token,
            )

    def unregister(self, instance_id: str, proc: subprocess.Popen | None = None) -> None:
        with self._lock:
            active = self._procs.get(instance_id)
            if active is None:
                return
            if proc is not None and active.proc is not proc:
                return
            self._procs.pop(instance_id, None)

    def get(self, instance_id: str) -> ActiveBuildProc | None:
        with self._lock:
            return self._procs.get(instance_id)

    def clear(self, instance_id: str) -> None:
        with self._lock:
            self._procs.pop(instance_id, None)
            self._cancel_flags.pop(instance_id, None)


_hub = BuildProcessHub()


def get_build_process_hub() -> BuildProcessHub:
    return _hub


def enter_build_context(instance_id: str, *, build_token: str | None = None) -> None:
    _tls.instance_id = instance_id
    _tls.build_token = build_token
    _hub.clear_cancel(instance_id)


def exit_build_context(instance_id: str | None = None) -> None:
    current = getattr(_tls, "instance_id", None)
    if instance_id is None or current == instance_id:
        _tls.instance_id = None
        _tls.build_token = None
    if instance_id:
        _hub.clear(instance_id)


def current_build_instance_id() -> str | None:
    return getattr(_tls, "instance_id", None)


def current_build_token() -> str | None:
    """返回当前线程构建代次令牌，供跨进程 CAS 更新使用。"""
    return getattr(_tls, "build_token", None)


def popen_new_session_kwargs() -> dict:
    """创建独立进程组/会话的 Popen kwargs（可被整树终止）。"""
    if sys.platform == "win32":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


#: 流式输出保留在内存中的诊断尾部上限（字符）。日志本身仍完整落盘。
STREAM_TAIL_MAX_CHARS = 32768

#: 每次从管道读取的块大小（字节），保证单行超长输出也不会无界占用内存。
_STREAM_CHUNK_BYTES = 8192


class BoundedOutputTail:
    """有界诊断尾部：只保留最近 ``max_chars`` 个字符，内存不随输出增长。"""

    def __init__(self, max_chars: int = STREAM_TAIL_MAX_CHARS) -> None:
        self._max_chars = max(0, int(max_chars))
        self._text = ""

    def append(self, text: str) -> None:
        if not text or self._max_chars <= 0:
            return
        if len(text) >= self._max_chars:
            self._text = text[-self._max_chars :]
            return
        self._text += text
        overflow = len(self._text) - self._max_chars
        if overflow > 0:
            self._text = self._text[overflow:]

    def text(self) -> str:
        return self._text


@dataclass
class StreamedProcessResult:
    """流式执行 + 回收的统一结果（W13.1 / M30）。"""

    returncode: int | None
    timed_out: bool
    cancelled: bool
    tail: str
    first_error: BaseException | None = None
    log_error: BaseException | None = None
    reader_error: BaseException | None = None
    killed: bool = False


def _read_output_chunk(stream: object) -> bytes:
    """从 Popen 输出管道读入下一块（不按行等待，单行再长也有界）。"""
    read1 = getattr(stream, "read1", None)
    if callable(read1):
        data = read1(_STREAM_CHUNK_BYTES)
    else:
        try:
            fd = stream.fileno()  # type: ignore[attr-defined]
            data = os.read(fd, _STREAM_CHUNK_BYTES)
        except Exception:  # noqa: BLE001
            data = stream.read(_STREAM_CHUNK_BYTES)  # type: ignore[attr-defined]
    if data is None:
        return b""
    if isinstance(data, str):
        return data.encode("utf-8", errors="replace")
    return data


def _verified_running(proc: subprocess.Popen) -> bool | None:
    """核实子进程是否仍存活；无法核实时返回 None（调用方不得发信号）。"""
    try:
        return proc.poll() is None
    except Exception:  # noqa: BLE001
        return None


def _terminate_verified_process(proc: subprocess.Popen) -> bool:
    """先核实状态，再终止、等待；仅在确认仍存活时发送信号。"""
    state = _verified_running(proc)
    if state is None:
        log.warning("跳过终止 PID %s：无法核实子进程状态", getattr(proc, "pid", "?"))
        return False
    if not state:
        return False
    try:
        kill_process_tree(proc)
    except Exception:  # noqa: BLE001
        log.warning("终止子进程树失败", exc_info=True)
    try:
        proc.wait(timeout=10)
        return True
    except subprocess.TimeoutExpired:
        pass
    except Exception:  # noqa: BLE001
        pass
    if _verified_running(proc) is True:
        try:
            kill_process_tree(proc, grace_seconds=2.0)
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=5)
            return True
        except Exception:  # noqa: BLE001
            pass
    if _verified_running(proc) is True:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=2)
        except Exception:  # noqa: BLE001
            pass
    return True


def stream_process_output(
    proc: subprocess.Popen,
    *,
    fh: IO[str],
    timeout: float,
    should_cancel: Callable[[], bool],
    max_tail_chars: int | None = None,
) -> StreamedProcessResult:
    """流式读取子进程输出写入日志，内存仅保留有界尾部，并隔离日志与回收。

    - 日志写入失败只记录首个错误，继续排空管道/回收进程，不打断清理；
    - 超时/取消/读取异常时先 ``poll()`` 核实子进程状态，仍在运行才终止；
    - 清理阶段异常不会覆盖已经记录的首个错误。
    """
    tail = BoundedOutputTail(
        STREAM_TAIL_MAX_CHARS if max_tail_chars is None else max_tail_chars
    )
    errors_lock = threading.Lock()
    first_error: BaseException | None = None
    log_error: BaseException | None = None
    reader_error: BaseException | None = None
    done = threading.Event()
    stdout = proc.stdout

    def _record_error(exc: BaseException, *, log_failure: bool) -> None:
        nonlocal first_error, log_error, reader_error
        with errors_lock:
            if first_error is None:
                first_error = exc
            if log_failure:
                if log_error is None:
                    log_error = exc
            elif reader_error is None:
                reader_error = exc

    def _write_log(text: str) -> None:
        with errors_lock:
            if log_error is not None:
                return
        try:
            fh.write(text)
            fh.flush()
        except Exception as exc:  # noqa: BLE001 — 日志失败必须与进程回收隔离
            _record_error(exc, log_failure=True)

    def _reader() -> None:
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        try:
            if stdout is not None:
                while True:
                    try:
                        chunk = _read_output_chunk(stdout)
                    except Exception as exc:  # noqa: BLE001
                        _record_error(exc, log_failure=False)
                        break
                    if not chunk:
                        break
                    text = decoder.decode(chunk, final=False)
                    if text:
                        tail.append(text)
                        _write_log(text)
                final_text = decoder.decode(b"", final=True)
                if final_text:
                    tail.append(final_text)
                    _write_log(final_text)
        except Exception as exc:  # noqa: BLE001 — 防御性兜底
            _record_error(exc, log_failure=False)
        finally:
            if stdout is not None:
                with contextlib.suppress(Exception):
                    stdout.close()
            done.set()

    reader = threading.Thread(target=_reader, name="lwa-process-stream-reader", daemon=True)
    reader.start()

    deadline = time.monotonic() + timeout
    timed_out = False
    cancelled = False
    killed = False
    try:
        while True:
            if should_cancel():
                cancelled = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            state = _verified_running(proc)
            with errors_lock:
                read_failed = reader_error is not None
            if read_failed:
                break
            if state is not None and not state and done.is_set():
                break
            done.wait(timeout=min(0.05, max(0.0, remaining)))
    finally:
        if timed_out or cancelled or reader_error is not None:
            killed = _terminate_verified_process(proc)
        else:
            # 正常路径也可能在读者提前 EOF 后仍需等待子进程退出
            if _verified_running(proc) is True:
                try:
                    proc.wait(timeout=max(0.1, deadline - time.monotonic()))
                except Exception:  # noqa: BLE001
                    killed = _terminate_verified_process(proc)
        reader.join(timeout=5.0)
        if reader.is_alive() and stdout is not None:
            with contextlib.suppress(Exception):
                stdout.close()
            reader.join(timeout=1.0)

    with errors_lock:
        return StreamedProcessResult(
            returncode=proc.returncode,
            timed_out=timed_out,
            cancelled=cancelled,
            tail=tail.text(),
            first_error=first_error,
            log_error=log_error,
            reader_error=reader_error,
            killed=killed,
        )


def kill_process_tree(
    proc: subprocess.Popen,
    *,
    grace_seconds: float = _TERM_GRACE_SECONDS,
) -> None:
    """先温和终止再强制终止完整进程树（IMP-039 / BUG-183）。"""
    if proc.poll() is not None:
        return
    pid = proc.pid
    try:
        if sys.platform == "win32":
            from local_webpage_access.platform_detect import subprocess_hidden_kwargs

            # Windows：taskkill /T 杀整树；先尝试无 /F，再强制。
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T"],
                capture_output=True,
                timeout=15,
                check=False,
                **subprocess_hidden_kwargs(),
            )
            try:
                proc.wait(timeout=grace_seconds)
                return
            except subprocess.TimeoutExpired:
                pass
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                check=False,
                **subprocess_hidden_kwargs(),
            )
            with contextlib_suppress():
                proc.wait(timeout=5)
            return

        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return
        for sig, wait_s in (
            (signal.SIGTERM, grace_seconds),
            (signal.SIGKILL, 5.0),
        ):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                return
            except PermissionError:
                # 评审-组3：跨用户权限边界时 break 会连 SIGKILL/proc.kill 兜底都
                # 跳过；改为尽力后仍走外层 proc.kill 兜底
                break
            try:
                proc.wait(timeout=wait_s)
                return
            except subprocess.TimeoutExpired:
                continue
        # killpg 未能确认终止（含 PermissionError break）：兜底单点 kill
    except Exception:  # noqa: BLE001 — best-effort
        pass
    try:
        proc.kill()
    except Exception:  # noqa: BLE001
        pass


@dataclass(frozen=True)
class ProcessKillVerdict:
    """进程归属核实与终止结果（W13.3 / M32）。

    ``status`` 取值：``signaled``、``already_gone``、``identity_mismatch``、
    ``pgid_mismatch``、``unverified``、``kill_failed``。
    """

    status: str
    signaled: bool = False
    reason: str = ""

    @property
    def safe_to_release(self) -> bool:
        """已终止或已核实原进程不在（含 PID 被无关进程复用）。"""
        return self.status in (
            "signaled",
            "already_gone",
            "identity_mismatch",
            "pgid_mismatch",
        )


def process_start_identity(pid: int) -> str | None:
    """读取进程启动标识（PID 复用防护）；读取失败返回 None。"""
    if pid <= 0:
        return None
    try:
        from local_webpage_access.visibility_runtime import _process_start_identity

        return _process_start_identity(pid)
    except Exception:  # noqa: BLE001
        return None


def verify_pid_ownership(
    pid: int,
    *,
    expected_pgid: int | None,
    expected_identity: str,
    expected_start_identity: str = "",
) -> ProcessKillVerdict:
    """在发信号前核实 PID 身份、启动标识与进程组（只读，不发信号）。"""
    if pid <= 0 or not _pid_alive(pid):
        return ProcessKillVerdict("already_gone", reason="进程已不存在")
    if not (expected_identity or "").strip():
        return ProcessKillVerdict("unverified", reason="缺少期望的命令身份")
    actual_identity = (_proc_identity(pid) or "").strip()
    if not actual_identity:
        return ProcessKillVerdict("unverified", reason="无法读取进程命令身份")
    if expected_identity not in actual_identity:
        return ProcessKillVerdict(
            "identity_mismatch",
            reason=f"期望含 {expected_identity!r}，实际 {actual_identity!r}",
        )
    if not (expected_start_identity or "").strip():
        return ProcessKillVerdict("unverified", reason="缺少期望的启动标识")
    actual_start = process_start_identity(pid)
    if not actual_start:
        return ProcessKillVerdict("unverified", reason="无法读取进程启动标识")
    if actual_start != expected_start_identity:
        return ProcessKillVerdict(
            "identity_mismatch",
            reason="启动标识不一致（疑似 PID 复用）",
        )
    if sys.platform != "win32":
        if expected_pgid is None:
            return ProcessKillVerdict("unverified", reason="缺少期望的进程组")
        try:
            actual_pgid = os.getpgid(pid)
        except ProcessLookupError:
            return ProcessKillVerdict("already_gone", reason="进程已不存在")
        except PermissionError:
            return ProcessKillVerdict("unverified", reason="getpgid 权限不足")
        except Exception as exc:  # noqa: BLE001
            return ProcessKillVerdict("unverified", reason=f"getpgid 失败：{exc}")
        if actual_pgid != expected_pgid:
            return ProcessKillVerdict(
                "pgid_mismatch",
                reason=f"期望 {expected_pgid}，实际 {actual_pgid}",
            )
    return ProcessKillVerdict("match", reason="核实通过")


def kill_pid_tree_verified(
    pid: int,
    *,
    expected_pgid: int | None,
    expected_identity: str,
    expected_start_identity: str = "",
    grace_seconds: float = _TERM_GRACE_SECONDS,
) -> ProcessKillVerdict:
    """仅当身份、启动标识、进程组均核实匹配时终止；否则保留未核实结论。"""
    check = verify_pid_ownership(
        pid,
        expected_pgid=expected_pgid,
        expected_identity=expected_identity,
        expected_start_identity=expected_start_identity,
    )
    if check.status != "match":
        if check.status not in ("already_gone",):
            log.warning("跳过终止 PID %s：%s", pid, check.reason)
        return check

    if sys.platform == "win32":
        from local_webpage_access.platform_detect import subprocess_hidden_kwargs

        try:
            subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                timeout=15,
                check=False,
                **subprocess_hidden_kwargs(),
            )
        except Exception as exc:  # noqa: BLE001
            return ProcessKillVerdict("kill_failed", reason=str(exc))
        if not _pid_alive(pid):
            return ProcessKillVerdict("signaled", signaled=True)
        return ProcessKillVerdict("kill_failed", reason="taskkill 后进程仍存活")

    assert expected_pgid is not None
    for sig, wait_s in (
        (signal.SIGTERM, grace_seconds),
        (signal.SIGKILL, 5.0),
    ):
        if sig == signal.SIGKILL:
            recheck = verify_pid_ownership(
                pid,
                expected_pgid=expected_pgid,
                expected_identity=expected_identity,
                expected_start_identity=expected_start_identity,
            )
            if recheck.status != "match":
                return recheck
        try:
            os.killpg(expected_pgid, sig)
        except ProcessLookupError:
            return ProcessKillVerdict("already_gone", reason="进程组已不存在")
        except PermissionError as exc:
            return ProcessKillVerdict(
                "kill_failed", reason=f"信号权限不足：{exc}"
            )
        except Exception as exc:  # noqa: BLE001
            return ProcessKillVerdict("kill_failed", reason=str(exc))
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            # 评审-组3：已退出但未回收的僵尸对 os.kill(pid,0) 恒存活 →
            # 误报未杀死并补 SIGKILL；先尽力 waitpid 回收（非子进程忽略）
            with contextlib.suppress(ChildProcessError, PermissionError, OSError):
                os.waitpid(pid, os.WNOHANG)
            if not _pid_alive(pid):
                return ProcessKillVerdict("signaled", signaled=True)
            time.sleep(0.05)
    return ProcessKillVerdict("kill_failed", reason="终止等待超时，进程仍存活")


def kill_pid_tree_if_matches(
    pid: int,
    *,
    expected_pgid: int | None,
    expected_identity: str,
    expected_start_identity: str = "",
    grace_seconds: float = _TERM_GRACE_SECONDS,
) -> bool:
    """跨进程取消：仅当 PID 存活且身份/启动标识/进程组匹配时发信号。"""
    return kill_pid_tree_verified(
        pid,
        expected_pgid=expected_pgid,
        expected_identity=expected_identity,
        expected_start_identity=expected_start_identity,
        grace_seconds=grace_seconds,
    ).signaled

def _proc_identity(pid: int) -> str:
    """进程身份指纹（cmdline）；失败返回空串。"""
    try:
        from local_webpage_access.daemon import read_pid_cmdline

        return (read_pid_cmdline(pid) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def owner_process_identity() -> str:
    """当前进程身份，用于持久化后防 PID 复用。"""
    return _proc_identity(os.getpid()) or f"pid:{os.getpid()}"


def worker_identity_token(cmdline: str) -> str:
    """从命令行提取稳定身份片段（用于跨进程比对）。"""
    text = (cmdline or "").strip()
    if not text:
        return ""
    # 取前 120 字符足够区分常见构建命令，又避免过长。
    return text[:120]


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # SYNCHRONIZE
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


class contextlib_suppress:
    """无依赖的 suppress 上下文（避免循环 import）。"""

    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> bool:
        return True


def wait_with_cancel(
    proc: subprocess.Popen,
    *,
    timeout: float,
    should_cancel: Callable[[], bool],
    poll_interval: float = 0.25,
) -> str:
    """``communicate`` 循环；取消或超时由调用方处理。

    返回已收集的 stdout 文本。若进程仍在跑且 ``should_cancel()`` 为真，
    调用方应杀树并抛取消异常；若超时同样由调用方处理。

    注意：``communicate(timeout=)`` 超时时 ``TimeoutExpired.stdout`` 是累计
    partial，而重试成功时 ``communicate()`` 返回的是【全量累计】输出（含该
    partial）。因此不能两边都 append，否则 partial 被重复计算（BUG-273）。
    这里只在成功时返回 communicate 的全量；取消/超时退出时返回最后一次 partial。
    """
    deadline = time.monotonic() + timeout
    last_partial = ""
    while True:
        if should_cancel():
            return last_partial
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return last_partial
        try:
            out, _ = proc.communicate(timeout=min(poll_interval, remaining))
            # 成功：communicate 返回全量累计输出（含此前 partial），直接返回。
            return out or ""
        except subprocess.TimeoutExpired as exc:
            if exc.stdout:
                last_partial = (
                    exc.stdout
                    if isinstance(exc.stdout, str)
                    else exc.stdout.decode(errors="replace")
                )
            continue


__all__ = [
    "ActiveBuildProc",
    "BoundedOutputTail",
    "BuildProcessHub",
    "ProcessKillVerdict",
    "STREAM_TAIL_MAX_CHARS",
    "StreamedProcessResult",
    "current_build_instance_id",
    "current_build_token",
    "enter_build_context",
    "exit_build_context",
    "get_build_process_hub",
    "kill_pid_tree_if_matches",
    "kill_pid_tree_verified",
    "kill_process_tree",
    "owner_process_identity",
    "popen_new_session_kwargs",
    "process_start_identity",
    "stream_process_output",
    "verify_pid_ownership",
    "wait_with_cancel",
    "worker_identity_token",
]
