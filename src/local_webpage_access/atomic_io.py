"""原子文件写入（W05/H6）。

同一目录唯一临时文件先以私有权限创建，再写入、fsync、按目标权限收紧后替换；
POSIX 上同步父目录保证替换耐久，Windows 依赖 ``os.replace`` 的平台语义。
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path


def _desired_mode(path: Path, mode: int | None) -> int:
    if mode is not None:
        return mode
    try:
        existing = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return 0o600
    # 已有宽权限（如 0644）收紧为仅属主可读写；已有 0400/0600 等保持其属主位。
    return (existing & 0o600) or 0o600


def _sync_directory(directory: Path) -> None:
    """POSIX：fsync 父目录使 rename 耐久；不支持的平台/文件系统忽略。"""
    if os.name != "posix":
        return
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        dir_fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(8).hex()}.tmp")
    target_mode = _desired_mode(path, mode)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, target_mode)
        os.replace(tmp, path)
        _sync_directory(path.parent)
    finally:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        with contextlib.suppress(OSError):
            if tmp.exists() or tmp.is_symlink():
                tmp.unlink()


def atomic_write_text(
    path: Path, text: str, *, encoding: str = "utf-8", mode: int | None = None
) -> None:
    atomic_write_bytes(path, text.encode(encoding), mode=mode)


__all__ = ["atomic_write_bytes", "atomic_write_text"]