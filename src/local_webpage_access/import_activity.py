"""导入活动互斥：避免 ``lwa update`` 重启打断进行中的导入。

跨进程文件锁 ``run/import.lock`` + 同进程可重入（文件夹导入会嵌套
``import_zip`` / ``update_zip``）。updater 在重启 manager/daemon 前调用
:func:`wait_until_import_idle`。
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from local_webpage_access.errors import LwaError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger

if TYPE_CHECKING:
    from local_webpage_access.paths import Workspace

log = get_logger("import_activity")

LOCK_FILENAME = "import.lock"
DEFAULT_ACQUIRE_TIMEOUT = 600.0
DEFAULT_IDLE_WAIT = 180.0

_workspace_locks_guard = threading.Lock()
_workspace_locks: dict[str, threading.RLock] = {}
_local = threading.local()


def _lock_path(workspace: Workspace):
    return workspace.run / LOCK_FILENAME


def _workspace_key(workspace: Workspace) -> str:
    """按规范化工作区根区分线程锁与重入记录（符号链接/相对路径归一）。"""
    root = Path(workspace.root)
    try:
        normalized = str(root.resolve())
    except OSError:
        normalized = str(root.absolute())
    return normalized


def _thread_lock_for(key: str) -> threading.RLock:
    with _workspace_locks_guard:
        lock = _workspace_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _workspace_locks[key] = lock
        return lock


def _held_map() -> dict[str, dict[str, object]]:
    held = getattr(_local, "held", None)
    if held is None:
        held = {}
        _local.held = held
    return held


@contextlib.contextmanager
def import_activity_lock(
    workspace: Workspace, *, timeout: float = DEFAULT_ACQUIRE_TIMEOUT
) -> Iterator[None]:
    """持有导入活动锁（同一工作区同线程可重入，跨工作区各自加锁）。

    超时从进入函数起统一核算：线程锁等待 + 文件锁等待共享同一截止时间。
    不同工作区使用独立线程锁与 ``run/import.lock``，可并行；同线程嵌套
    不同工作区会各自取得对应文件锁，互不覆盖重入计数。
    """
    deadline = time.monotonic() + max(0.0, float(timeout))
    key = _workspace_key(workspace)
    held = _held_map()
    existing = held.get(key)
    if existing is not None:
        existing["depth"] = int(existing.get("depth", 1)) + 1
        try:
            yield
        finally:
            current = held.get(key)
            if current is not None:
                current["depth"] = int(current.get("depth", 1)) - 1
        return

    thread_lock = _thread_lock_for(key)
    remaining = max(0.0, deadline - time.monotonic())
    if timeout <= 0:
        acquired = thread_lock.acquire(blocking=False)
    else:
        acquired = thread_lock.acquire(timeout=remaining)
    if not acquired:
        raise LwaError(
            f"导入活动锁被占用，等待超时（{timeout:g}s）",
            code="IMPORT_BUSY",
        )
    fd: int | None = None
    file_acquired = False
    try:
        lock_path = _lock_path(workspace)
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        ensure_lockable(fd)
        while True:
            try:
                try_acquire_exclusive(fd)
                write_lock_payload(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode())
                file_acquired = True
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LwaError(
                        f"导入活动锁被占用，等待超时（{timeout:g}s）",
                        code="IMPORT_BUSY",
                    )
                time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))
        held[key] = {"depth": 1, "fd": fd, "file_acquired": True}
    except BaseException:
        if file_acquired and fd is not None:
            with contextlib.suppress(OSError):
                release_exclusive(fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(Exception):
            thread_lock.release()
        raise
    try:
        yield
    finally:
        record = held.pop(key, None)
        held_fd = record.get("fd") if isinstance(record, dict) else fd
        acquired_flag = bool(record.get("file_acquired")) if isinstance(record, dict) else file_acquired
        if acquired_flag and held_fd is not None:
            with contextlib.suppress(OSError):
                release_exclusive(int(held_fd))
        if held_fd is not None:
            with contextlib.suppress(OSError):
                os.close(int(held_fd))
        with contextlib.suppress(Exception):
            thread_lock.release()


def wait_until_import_idle(
    workspace: Workspace,
    *,
    timeout: float = DEFAULT_IDLE_WAIT,
    poll: float = 0.25,
) -> float:
    """等到无导入持锁；返回已等待秒数。超时抛 ``IMPORT_BUSY``。"""
    lock_path = _lock_path(workspace)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    started = time.monotonic()
    logged = False
    while True:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            ensure_lockable(fd)
            try:
                try_acquire_exclusive(fd)
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LwaError(
                        f"仍有导入进行中，请待导入完成后再执行 lwa update（已等待 {timeout:g}s）",
                        code="IMPORT_BUSY",
                    )
                if not logged:
                    log.info("检测到导入进行中，等待其完成后再重启服务…")
                    logged = True
                time.sleep(poll)
                continue
            # 空闲：立刻释放探测锁
            release_exclusive(fd)
            return max(0.0, time.monotonic() - started)
        finally:
            with contextlib.suppress(OSError):
                os.close(fd)


__all__ = [
    "LOCK_FILENAME",
    "DEFAULT_IDLE_WAIT",
    "import_activity_lock",
    "wait_until_import_idle",
]
