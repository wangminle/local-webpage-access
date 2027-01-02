"""受限文件读取与复制（W03：H1/H2/H3）。

统一约束：只读取给定源根内部的对象，**逐级以 ``O_NOFOLLOW`` 打开**目录与文件，
不跟随符号链接；任何链接、断链、循环、特殊文件或越界路径都直接拒绝。
目录树复制先写入独立暂存目录，整棵树通过后才由调用方替换目标。
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from collections.abc import Collection
from pathlib import Path

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_READ_FLAGS = os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY
_DIR_FLAGS = os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC | _BINARY
_HAVE_DIR_FD = os.open in os.supports_dir_fd


class RestrictedPathError(OSError):
    """路径越界、为符号链接或不是普通文件。

    ``reason`` 取值：``outside`` / ``symlink`` / ``missing`` / ``not_regular`` /
    ``special`` / ``unreadable``。
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _normalize_relative(relative: str | Path | None) -> tuple[str, ...]:
    if relative is None:
        return ()
    text = os.fspath(relative)
    if isinstance(text, bytes):
        text = text.decode("utf-8", "surrogateescape")
    if "\x00" in text:
        raise RestrictedPathError(f"路径包含 NUL：{text!r}", reason="outside")
    if os.path.isabs(text) or (
        len(text) >= 2 and text[1] == ":" and text[0].isalpha()
    ):
        raise RestrictedPathError(f"不允许绝对路径：{text!r}", reason="outside")
    parts: list[str] = []
    for part in text.replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise RestrictedPathError(f"路径越出源码根：{text!r}", reason="outside")
        parts.append(part)
    return tuple(parts)


def _root_path(root: str | Path) -> Path:
    try:
        resolved = Path(root).resolve(strict=True)
    except FileNotFoundError as exc:
        raise RestrictedPathError(f"源根不存在：{root}", reason="missing") from exc
    except OSError as exc:
        raise RestrictedPathError(f"源根不可读：{root}：{exc}", reason="unreadable") from exc
    if not resolved.is_dir():
        raise RestrictedPathError(f"源根不是目录：{root}", reason="not_regular")
    return resolved


def _raise_for_oserror(exc: OSError, label: str) -> RestrictedPathError:
    if exc.errno in (errno.ELOOP, errno.EMLINK):
        return RestrictedPathError(f"拒绝访问符号链接：{label}", reason="symlink")
    if exc.errno == errno.ENOENT:
        return RestrictedPathError(f"文件不存在：{label}", reason="missing")
    if exc.errno in (errno.ENOTDIR, errno.EISDIR):
        return RestrictedPathError(f"路径类型不符：{label}", reason="not_regular")
    return RestrictedPathError(f"无法读取 {label}：{exc}", reason="unreadable")


def _open_dir_posix(root: Path, parts: tuple[str, ...], *, label: str) -> int:
    try:
        fd = os.open(str(root), os.O_RDONLY | _DIRECTORY | _CLOEXEC | _BINARY)
    except OSError as exc:
        raise _raise_for_oserror(exc, label or str(root)) from exc
    walked: list[str] = []
    try:
        for part in parts:
            walked.append(part)
            try:
                child = os.open(
                    part,
                    _DIR_FLAGS,
                    dir_fd=fd,
                )
            except OSError as exc:
                raise _raise_for_oserror(exc, "/".join(walked)) from exc
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _fallback_walk(root: Path, parts: tuple[str, ...], *, want_dir: bool) -> Path:
    """Windows 等无 dir_fd 平台：逐级 lstat 拒绝链接，并复核真实路径在根内。"""
    current = root
    for index, part in enumerate(parts):
        candidate = current / part
        try:
            st = os.lstat(candidate)
        except FileNotFoundError as exc:
            raise RestrictedPathError(
                f"文件不存在：{'/'.join(parts[: index + 1])}", reason="missing"
            ) from exc
        except OSError as exc:
            raise RestrictedPathError(f"无法读取 {candidate}：{exc}", reason="unreadable") from exc
        if stat.S_ISLNK(st.st_mode):
            raise RestrictedPathError(
                f"拒绝访问符号链接：{'/'.join(parts[: index + 1])}", reason="symlink"
            )
        is_last = index == len(parts) - 1
        if is_last and not want_dir:
            if not stat.S_ISREG(st.st_mode):
                raise RestrictedPathError(
                    f"不是普通文件：{'/'.join(parts)}", reason="not_regular"
                )
        elif not stat.S_ISDIR(st.st_mode):
            raise RestrictedPathError(
                f"不是目录：{'/'.join(parts[: index + 1])}", reason="not_regular"
            )
        current = candidate
    try:
        if not current.resolve().is_relative_to(root):
            raise RestrictedPathError(f"路径越出源码根：{'/'.join(parts)}", reason="outside")
    except OSError as exc:
        raise RestrictedPathError(f"路径无法核实：{exc}", reason="unreadable") from exc
    return current


def open_directory_inside(root: str | Path, relative: str | Path | None = None) -> int:
    """打开源根内的目录并返回 fd；拒绝符号链接与越界路径。"""
    base = _root_path(root)
    parts = _normalize_relative(relative)
    if _HAVE_DIR_FD:
        return _open_dir_posix(base, parts, label="/".join(parts))
    # 无 dir_fd 平台走 lstat 校验后返回目录 fd。
    path = _fallback_walk(base, parts, want_dir=True)
    try:
        return os.open(str(path), os.O_RDONLY | _BINARY)
    except OSError as exc:
        raise _raise_for_oserror(exc, "/".join(parts)) from exc


def open_regular_inside(root: str | Path, relative: str | Path) -> int:
    """以只读 fd 打开源根内的普通文件；链接、特殊文件、越界均拒绝。"""
    base = _root_path(root)
    parts = _normalize_relative(relative)
    if not parts:
        raise RestrictedPathError("目标不是文件：源根本身", reason="not_regular")
    label = "/".join(parts)
    if _HAVE_DIR_FD:
        parent = _open_dir_posix(base, parts[:-1], label=label)
        try:
            try:
                fd = os.open(parts[-1], _READ_FLAGS, dir_fd=parent)
            except OSError as exc:
                raise _raise_for_oserror(exc, label) from exc
        finally:
            os.close(parent)
    else:
        path = _fallback_walk(base, parts, want_dir=False)
        try:
            # 无 O_NOFOLLOW 平台只能依赖上面的逐级 lstat；打开后再复核是普通文件。
            fd = os.open(str(path), os.O_RDONLY | _BINARY)
        except OSError as exc:
            raise _raise_for_oserror(exc, label) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise RestrictedPathError(f"不是普通文件：{label}", reason="not_regular")
    except BaseException:
        os.close(fd)
        raise
    return fd


def lstat_inside(root: str | Path, relative: str | Path) -> os.stat_result:
    """返回源根内条目的 lstat（不跟随最后一级链接）。"""
    base = _root_path(root)
    parts = _normalize_relative(relative)
    if not parts:
        return os.stat(base, follow_symlinks=False)
    label = "/".join(parts)
    if _HAVE_DIR_FD:
        parent = _open_dir_posix(base, parts[:-1], label=label)
        try:
            try:
                return os.stat(parts[-1], dir_fd=parent, follow_symlinks=False)
            except OSError as exc:
                raise _raise_for_oserror(exc, label) from exc
        finally:
            os.close(parent)
    path = base.joinpath(*parts)
    try:
        return os.lstat(path)
    except FileNotFoundError as exc:
        raise RestrictedPathError(f"文件不存在：{label}", reason="missing") from exc
    except OSError as exc:
        raise RestrictedPathError(f"无法读取 {label}：{exc}", reason="unreadable") from exc


def copy_regular_file_fd(src_fd: int, dst: Path, *, st: os.stat_result | None = None) -> None:
    """把已打开的受限 fd 内容完整写入新文件，并复制权限位与时间戳。

    读取/写入/字节数校验失败时删除本次新建的 ``dst``，绝不留下半写文件。
    """
    info = st or os.fstat(src_fd)
    expected_size = int(info.st_size)
    dst.parent.mkdir(parents=True, exist_ok=True)
    out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _CLOEXEC | _BINARY, 0o600)
    written = 0
    try:
        with os.fdopen(out, "wb") as fh:
            out = -1
            while True:
                chunk = os.read(src_fd, 1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                written += len(chunk)
            fh.flush()
            os.fsync(fh.fileno())
        if written != expected_size:
            raise RestrictedPathError(
                f"源文件读取不完整（{written}/{expected_size} 字节）：{dst}",
                reason="unreadable",
            )
        mode = stat.S_IMODE(info.st_mode) & 0o777
        if mode:
            os.chmod(dst, mode)
        os.utime(dst, ns=(info.st_atime_ns, info.st_mtime_ns))
    except BaseException:
        if out >= 0:
            os.close(out)
            out = -1
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise
    finally:
        if out >= 0:
            os.close(out)


def copy_file_inside(
    root: str | Path,
    relative: str | Path,
    dst: Path,
) -> None:
    """受限读取 ``root/relative`` 并写入 ``dst``（``dst`` 必须不存在）。"""
    fd = open_regular_inside(root, relative)
    try:
        copy_regular_file_fd(fd, dst)
    finally:
        os.close(fd)


def _copy_dir_fd(
    root: Path,
    dir_fd: int,
    rel_parts: tuple[str, ...],
    dst_dir: Path,
    *,
    skip_root_names: Collection[str],
    ignore_names: Collection[str],
) -> None:
    for name in sorted(os.listdir(dir_fd)):
        rel = (*rel_parts, name)
        if rel_parts == () and name in skip_root_names:
            continue
        if name in ignore_names:
            continue
        label = "/".join(rel)
        try:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError as exc:
            raise _raise_for_oserror(exc, label) from exc
        if stat.S_ISLNK(st.st_mode):
            raise RestrictedPathError(f"源包含符号链接，拒绝复制：{label}", reason="symlink")
        target = dst_dir / name
        if stat.S_ISDIR(st.st_mode):
            target.mkdir(exist_ok=False)
            try:
                child_fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise _raise_for_oserror(exc, label) from exc
            try:
                _copy_dir_fd(
                    root,
                    child_fd,
                    rel,
                    target,
                    skip_root_names=skip_root_names,
                    ignore_names=ignore_names,
                )
            finally:
                os.close(child_fd)
        elif stat.S_ISREG(st.st_mode):
            try:
                fd = os.open(name, _READ_FLAGS, dir_fd=dir_fd)
            except OSError as exc:
                raise _raise_for_oserror(exc, label) from exc
            try:
                copy_regular_file_fd(fd, target, st=os.fstat(fd))
            finally:
                os.close(fd)
        else:
            raise RestrictedPathError(
                f"源包含特殊文件（非普通文件/目录），拒绝复制：{label}",
                reason="special",
            )


def _copy_tree_fallback(
    src_root: Path,
    rel_parts: tuple[str, ...],
    dst_dir: Path,
    *,
    skip_root_names: Collection[str],
    ignore_names: Collection[str],
) -> None:
    current = src_root.joinpath(*rel_parts)
    for entry in sorted(os.listdir(current)):
        if rel_parts == () and entry in skip_root_names:
            continue
        if entry in ignore_names:
            continue
        rel = (*rel_parts, entry)
        label = "/".join(rel)
        st = lstat_inside(src_root, label)
        if stat.S_ISLNK(st.st_mode):
            raise RestrictedPathError(f"源包含符号链接，拒绝复制：{label}", reason="symlink")
        target = dst_dir / entry
        if stat.S_ISDIR(st.st_mode):
            target.mkdir(exist_ok=False)
            _copy_tree_fallback(
                src_root,
                rel,
                target,
                skip_root_names=skip_root_names,
                ignore_names=ignore_names,
            )
        elif stat.S_ISREG(st.st_mode):
            copy_file_inside(src_root, label, target)
        else:
            raise RestrictedPathError(
                f"源包含特殊文件（非普通文件/目录），拒绝复制：{label}",
                reason="special",
            )


def copy_tree_restricted(
    src_root: str | Path,
    dst_root: Path,
    *,
    skip_root_names: Collection[str] = (),
    ignore_names: Collection[str] = (),
) -> None:
    """把源根整棵树复制到不存在的 ``dst_root``；不跟随链接，遇链接即拒绝。

    失败时已写入的部分由调用方清理（调用方负责暂存目录的删除）。
    """
    base = _root_path(src_root)
    skip = frozenset(skip_root_names)
    ignore = frozenset(ignore_names)
    dst_root.mkdir(parents=True, exist_ok=False)
    if _HAVE_DIR_FD:
        fd = open_directory_inside(base)
        try:
            _copy_dir_fd(
                base,
                fd,
                (),
                dst_root,
                skip_root_names=skip,
                ignore_names=ignore,
            )
        finally:
            os.close(fd)
    else:
        _copy_tree_fallback(
            base, (), dst_root, skip_root_names=skip, ignore_names=ignore
        )
    # 复核暂存树中不存在链接（复制过程已拒绝，这里保证空目录也一致）。
    for dirpath, dirnames, filenames in os.walk(dst_root, followlinks=False):
        for name in (*dirnames, *filenames):
            if os.path.islink(os.path.join(dirpath, name)):
                raise RestrictedPathError(
                    f"暂存目录出现链接：{os.path.join(dirpath, name)}", reason="symlink"
                )


def copy_entry_inside(root: str | Path, relative: str | Path, dst_parent: Path) -> Path:
    """把源根内的单个条目（文件或目录树）复制到 ``dst_parent/<name>``。

    目标必须不存在；不跟随链接。返回写入的目标路径。
    """
    base = _root_path(root)
    parts = _normalize_relative(relative)
    if not parts:
        raise RestrictedPathError("不能复制源根本身作为单个条目", reason="outside")
    label = "/".join(parts)
    st = lstat_inside(base, label)
    target = dst_parent / parts[-1]
    if stat.S_ISLNK(st.st_mode):
        raise RestrictedPathError(f"源包含符号链接，拒绝复制：{label}", reason="symlink")
    if stat.S_ISDIR(st.st_mode):
        if _HAVE_DIR_FD:
            parent = _open_dir_posix(base, parts[:-1], label=label)
            try:
                try:
                    child = os.open(parts[-1], _DIR_FLAGS, dir_fd=parent)
                except OSError as exc:
                    raise _raise_for_oserror(exc, label) from exc
            finally:
                os.close(parent)
            try:
                target.mkdir(parents=True, exist_ok=False)
                _copy_dir_fd(
                    base, child, parts, target, skip_root_names=(), ignore_names=()
                )
            finally:
                os.close(child)
        else:
            target.mkdir(parents=True, exist_ok=False)
            _copy_tree_fallback(
                base, parts, target, skip_root_names=(), ignore_names=()
            )
        return target
    if stat.S_ISREG(st.st_mode):
        copy_file_inside(base, label, target)
        return target
    raise RestrictedPathError(
        f"源包含特殊文件（非普通文件/目录），拒绝复制：{label}", reason="special"
    )


def directory_relative_if_nonempty(
    root: str | Path, relative: str | Path
) -> str | None:
    """从已核实源根按相对路径逐级打开目录（拒绝链接/越界），返回非空目录相对路径。"""
    try:
        parts = _normalize_relative(relative)
    except RestrictedPathError:
        return None
    if not parts:
        return None
    label = "/".join(parts)
    try:
        base = _root_path(root)
    except RestrictedPathError:
        return None
    try:
        if _HAVE_DIR_FD:
            fd = _open_dir_posix(base, parts, label=label)
            try:
                nonempty = bool(os.listdir(fd))
            finally:
                os.close(fd)
        else:
            path = _fallback_walk(base, parts, want_dir=True)
            nonempty = bool(os.listdir(path))
    except (OSError, RestrictedPathError):
        return None
    return label if nonempty else None


def copy_tree_from_root(
    src_root: str | Path,
    relative: str | Path,
    dst_root: Path,
    *,
    skip_root_names: Collection[str] = (),
    ignore_names: Collection[str] = (),
) -> None:
    """从已核实源根按相对路径逐级打开目录句柄，再从该句柄复制整棵树。

    候选根自身不得是符号链接或经链接跳转；复制期间复用已打开的目录句柄，
    后续路径替换不会把信任根换成解析后的外部目录。
    """
    base = _root_path(src_root)
    parts = _normalize_relative(relative)
    label = "/".join(parts)
    skip = frozenset(skip_root_names)
    ignore = frozenset(ignore_names)
    if _HAVE_DIR_FD:
        fd = _open_dir_posix(base, parts, label=label)
    else:
        path = _fallback_walk(base, parts, want_dir=True)
        try:
            fd = os.open(str(path), _DIR_FLAGS)
        except OSError as exc:
            raise _raise_for_oserror(exc, label) from exc
    try:
        dst_root.mkdir(parents=True, exist_ok=False)
        if _HAVE_DIR_FD:
            _copy_dir_fd(
                base,
                fd,
                (),
                dst_root,
                skip_root_names=skip,
                ignore_names=ignore,
            )
        else:
            _copy_tree_fallback(
                base, parts, dst_root, skip_root_names=skip, ignore_names=ignore
            )
    finally:
        os.close(fd)
    for dirpath, dirnames, filenames in os.walk(dst_root, followlinks=False):
        for name in (*dirnames, *filenames):
            if os.path.islink(os.path.join(dirpath, name)):
                raise RestrictedPathError(
                    f"暂存目录出现链接：{os.path.join(dirpath, name)}", reason="symlink"
                )


def publish_new_file_no_overwrite(temp: Path, target: Path) -> bool:
    """把已完整写入的同目录临时文件以不覆盖方式发布为 ``target``。

    返回 ``True`` 表示已发布（临时文件被消费）；``False`` 表示目标已被并发
    创建，未覆盖且调用方需清理临时文件。其他发布失败直接上抛。
    """
    if os.name == "nt":
        try:
            os.rename(temp, target)
        except FileExistsError:
            return False
        return True
    try:
        os.link(temp, target)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV):
            raise
        # 文件系统不支持硬链接：以 O_EXCL 创建目标，仍保证绝不覆盖已有库。
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | _CLOEXEC | _BINARY
        try:
            out = os.open(target, flags, 0o600)
        except FileExistsError:
            return False
        try:
            with os.fdopen(out, "wb") as dst_fh:
                out = -1
                with temp.open("rb") as src_fh:
                    while True:
                        chunk = src_fh.read(1024 * 1024)
                        if not chunk:
                            break
                        dst_fh.write(chunk)
                dst_fh.flush()
                os.fsync(dst_fh.fileno())
        except BaseException:
            if out >= 0:
                os.close(out)
                out = -1
            try:
                os.unlink(target)
            except OSError:
                pass
            raise
        with contextlib.suppress(OSError):
            temp.unlink()
        return True
    with contextlib.suppress(OSError):
        temp.unlink()
    return True


def verify_tree_no_links(root: str | Path) -> None:
    """校验目录树（不存在的路径视为通过）内不含任何符号链接或特殊文件。"""
    path = Path(root)
    if not path.exists() and not path.is_symlink():
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise RestrictedPathError(f"无法核实 {path}：{exc}", reason="unreadable") from exc
    if stat.S_ISLNK(st.st_mode):
        raise RestrictedPathError(f"路径为符号链接：{path}", reason="symlink")
    if not stat.S_ISDIR(st.st_mode):
        if not stat.S_ISREG(st.st_mode):
            raise RestrictedPathError(f"路径不是普通文件：{path}", reason="special")
        return
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in (*dirnames, *filenames):
            full = os.path.join(dirpath, name)
            entry_st = os.lstat(full)
            if stat.S_ISLNK(entry_st.st_mode):
                raise RestrictedPathError(f"目录树含符号链接：{full}", reason="symlink")
            if not (stat.S_ISDIR(entry_st.st_mode) or stat.S_ISREG(entry_st.st_mode)):
                raise RestrictedPathError(f"目录树含特殊文件：{full}", reason="special")


__all__ = [
    "RestrictedPathError",
    "copy_entry_inside",
    "copy_file_inside",
    "copy_regular_file_fd",
    "copy_tree_from_root",
    "copy_tree_restricted",
    "directory_relative_if_nonempty",
    "lstat_inside",
    "open_directory_inside",
    "open_regular_inside",
    "publish_new_file_no_overwrite",
    "verify_tree_no_links",
]