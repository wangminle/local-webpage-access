"""静态构建产物预压缩（P1 试点）。

只处理 LWA 控制的构建产物目录（``frontend-static`` 的 ``sync_dir`` 阶段）；
用户可编辑的纯静态目录（``host_static`` / ``sync_static_to_public``）默认不调用。

流程：在临时 staging 目录中为可压缩扩展名生成 ``.gz`` / ``.zst`` / ``.br``
侧车文件；每个压缩结果先解压并与原始字节比对一致，之后才随整个目录一起原子
替换，失败时旧版本继续服务。**绝不删除构建产物原有文件**（包括 ``.tar.gz`` /
``.bin.zst`` 等下载资产及已有的同名压缩文件）；若目标侧车路径已存在，则校验其
解压结果与当前原文件一致：一致则保留原文件，不一致则中止预压缩，绝不静默覆盖。
"""

from __future__ import annotations

import gzip
import logging
import os
import shutil
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from local_webpage_access.restricted_fs import (
    RestrictedPathError,
    lstat_inside,
    open_regular_inside,
)

log = logging.getLogger(__name__)

SIDECAR_SUFFIXES: tuple[str, ...] = (".gz", ".zst", ".br")
PRECOMPRESSIBLE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".html",
        ".htm",
        ".css",
        ".js",
        ".mjs",
        ".cjs",
        ".json",
        ".map",
        ".svg",
        ".txt",
        ".xml",
        ".wasm",
        ".webmanifest",
        ".csv",
        ".md",
    }
)


class StaticPrecompressError(RuntimeError):
    """预压缩生成、校验或删除失败（应在替换目录前中止）。"""


@dataclass(frozen=True)
class PrecompressReport:
    files: int
    gzip_files: int
    zstd_files: int
    brotli_files: int
    removed: int


def is_precompressible(path: Path) -> bool:
    return path.suffix.lower() in PRECOMPRESSIBLE_EXTENSIONS


def render_file_server_directives(*, precompressed: bool, indent: str = "\t") -> str:
    """返回 Caddy ``file_server`` 配置文本；未开启时保持原有单行输出。"""
    if not precompressed:
        return f"{indent}file_server\n"
    return (
        f"{indent}file_server {{\n"
        f"{indent}\tprecompressed br zstd gzip\n"
        f"{indent}}}\n"
    )


def inject_precompressed_directive(content: str) -> str:
    """为旧/自定义模板中的 ``file_server`` 兜底注入预压缩子指令。"""
    if "precompressed" in content:
        return content
    lines = content.splitlines(keepends=True)
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        indent = line[: len(line) - len(line.lstrip())]
        if stripped == "file_server":
            newline = "\n" if line.endswith("\n") else ""
            out.append(
                f"{indent}file_server {{\n"
                f"{indent}\tprecompressed br zstd gzip\n"
                f"{indent}}}{newline}"
            )
        elif stripped.startswith("file_server {") and stripped.endswith("{"):
            out.append(line)
            out.append(f"{indent}\tprecompressed br zstd gzip\n")
        else:
            out.append(line)
    return "".join(out)


def _brotli_binary() -> str | None:
    return shutil.which("brotli")


def _zstd_cli() -> str | None:
    return shutil.which("zstd")


def available_encoders() -> tuple[str, ...]:
    result = ["gzip"]
    try:
        from compression import zstd as _zstd  # noqa: F401
    except Exception:  # noqa: BLE001
        if _zstd_cli() is None:
            pass
        else:
            result.append("zstd")
    else:
        result.append("zstd")
    if _brotli_binary() is not None:
        result.append("br")
    return tuple(result)


def _run_cli(args: list[str], data: bytes, *, what: str) -> bytes:
    proc = subprocess.run(
        args,
        input=data,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise StaticPrecompressError(
            f"{what} 失败（退出码 {proc.returncode}）："
            f"{proc.stderr.decode('utf-8', 'replace')[:200]}"
        )
    return proc.stdout


def _compress(kind: str, data: bytes) -> bytes:
    if kind == "gzip":
        return gzip.compress(data, compresslevel=9, mtime=0)
    if kind == "zstd":
        try:
            from compression import zstd
        except Exception:  # noqa: BLE001
            cli = _zstd_cli()
            if cli is None:
                raise StaticPrecompressError("缺少 zstd 压缩能力（compression.zstd 或 zstd CLI）")
            return _run_cli([cli, "-q", "-12", "-c"], data, what="zstd 压缩")
        return zstd.compress(data, level=12)
    if kind == "br":
        cli = _brotli_binary()
        if cli is None:
            raise StaticPrecompressError("缺少 brotli CLI，无法生成 .br 侧车文件")
        return _run_cli([cli, "-q", "10", "-c"], data, what="brotli 压缩")
    raise StaticPrecompressError(f"未知预压缩编码：{kind}")


def _decompress(kind: str, data: bytes) -> bytes:
    if kind == "gzip":
        return gzip.decompress(data)
    if kind == "zstd":
        try:
            from compression import zstd
        except Exception:  # noqa: BLE001
            cli = _zstd_cli()
            if cli is None:
                raise StaticPrecompressError("缺少 zstd 解压能力（compression.zstd 或 zstd CLI）")
            return _run_cli([cli, "-d", "-q", "-c"], data, what="zstd 校验解压")
        return zstd.decompress(data)
    if kind == "br":
        cli = _brotli_binary()
        if cli is None:
            raise StaticPrecompressError("缺少 brotli CLI，无法校验 .br 侧车文件")
        return _run_cli([cli, "-d", "-c"], data, what="brotli 校验解压")
    raise StaticPrecompressError(f"未知预压缩编码：{kind}")


_ENCODER_SUFFIX = {"gzip": ".gz", "zstd": ".zst", "br": ".br"}


def _sidecar_path(original: Path, kind: str) -> Path:
    return original.with_name(original.name + _ENCODER_SUFFIX[kind])


def _probe_inside(root: Path, rel: str) -> os.stat_result | None:
    try:
        return lstat_inside(root, rel)
    except RestrictedPathError as exc:
        if exc.reason == "missing":
            return None
        raise StaticPrecompressError(f"受限读取被拒绝：{exc}") from exc


def _open_restricted(root: Path, rel: str):
    try:
        fd = open_regular_inside(root, rel)
    except RestrictedPathError as exc:
        raise StaticPrecompressError(f"拒绝读取不受信任路径 {rel}：{exc}") from exc
    return os.fdopen(fd, "rb")


def _iter_bounded(stream, max_output: int, kind: str, label: str) -> Iterator[bytes]:
    """流式读取解压输出；超过原文件长度预算立即中止，绝不无界读入内存。"""
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            return
        total += len(chunk)
        if total > max_output:
            raise StaticPrecompressError(
                f"{kind} 压缩文件解压输出超出预算（原文件长度 {max_output} 字节）：{label}"
            )
        yield chunk


def _iter_cli_stream(
    args: list[str], stdin_fh, max_output: int, kind: str, label: str, what: str
) -> Iterator[bytes]:  # noqa: ANN001
    try:
        proc = subprocess.Popen(
            args,
            stdin=stdin_fh,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise StaticPrecompressError(f"{what} 启动失败：{exc}") from exc
    assert proc.stdout is not None and proc.stderr is not None
    total = 0
    finished = False
    try:
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_output:
                raise StaticPrecompressError(
                    f"{kind} 压缩文件解压输出超出预算（原文件长度 {max_output} 字节）：{label}"
                )
            yield chunk
        proc.stdout.close()
        err = proc.stderr.read()
        code = proc.wait()
        finished = True
        if code != 0:
            detail = err.decode("utf-8", "replace")[:200]
            raise StaticPrecompressError(f"{what} 失败（退出码 {code}）：{detail}")
    finally:
        if not finished and proc.poll() is None:
            proc.kill()
            with __import__("contextlib").suppress(Exception):
                proc.wait(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            with __import__("contextlib").suppress(Exception):
                if stream is not None:
                    stream.close()


def _decompress_stream(
    kind: str, fh, max_output: int, label: str
) -> Iterator[bytes]:  # noqa: ANN001
    """按编码流式解压 ``fh``；``max_output`` 是允许的最大解压字节数（原件长度）。"""
    if kind == "gzip":
        gz = gzip.GzipFile(fileobj=fh)
        try:
            yield from _iter_bounded(gz, max_output, kind, label)
        finally:
            with __import__("contextlib").suppress(Exception):
                gz.close()
        return
    if kind == "zstd":
        try:
            from compression import zstd
        except Exception:  # noqa: BLE001
            cli = _zstd_cli()
            if cli is None:
                raise StaticPrecompressError(
                    "缺少 zstd 解压能力（compression.zstd 或 zstd CLI）"
                ) from None
            yield from _iter_cli_stream(
                [cli, "-d", "-q", "-c"], fh, max_output, kind, label, "zstd 校验解压"
            )
        else:
            stream = zstd.ZstdFile(fh, "rb")
            try:
                yield from _iter_bounded(stream, max_output, kind, label)
            finally:
                with __import__("contextlib").suppress(Exception):
                    stream.close()
        return
    if kind == "br":
        cli = _brotli_binary()
        if cli is None:
            raise StaticPrecompressError("缺少 brotli CLI，无法校验 .br 侧车文件")
        yield from _iter_cli_stream(
            [cli, "-d", "-c"], fh, max_output, kind, label, "brotli 校验解压"
        )
        return
    raise StaticPrecompressError(f"未知预压缩编码：{kind}")


def _validate_existing_sidecar_restricted(
    root: Path, original_rel: str, sidecar_rel: str, kind: str
) -> None:
    """流式校验已有压缩副本：受限打开原件与副本，限制输出并核对长度与内容。"""
    original_st = _probe_inside(root, original_rel)
    if original_st is None:
        raise StaticPrecompressError(f"读取原始文件失败：{original_rel}：文件不存在")
    if stat.S_ISLNK(original_st.st_mode) or not stat.S_ISREG(original_st.st_mode):
        raise StaticPrecompressError(
            f"拒绝校验链接或非普通原件：{original_rel}"
        )
    original_size = int(original_st.st_size)
    try:
        with _open_restricted(root, original_rel) as original_fh, _open_restricted(
            root, sidecar_rel
        ) as sidecar_fh:
            remaining = original_size
            try:
                for chunk in _decompress_stream(kind, sidecar_fh, original_size, sidecar_rel):
                    expected = original_fh.read(len(chunk))
                    if len(expected) != len(chunk) or expected != chunk:
                        raise StaticPrecompressError(
                            f"{kind} 已有同名压缩文件但内容与原文件不一致：{sidecar_rel}"
                            f"（原文件 {original_rel}）"
                        )
                    remaining -= len(chunk)
                if remaining != 0:
                    raise StaticPrecompressError(
                        f"{kind} 已有同名压缩文件但内容与原文件不一致：{sidecar_rel}"
                        f"（原文件 {original_rel}）"
                    )
            except StaticPrecompressError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise StaticPrecompressError(
                    f"{kind} 已有同名压缩文件但无法校验：{sidecar_rel}：{exc}"
                ) from exc
    except OSError as exc:
        raise StaticPrecompressError(f"读取已有压缩文件失败：{sidecar_rel}：{exc}") from exc


def _regular_files_inside(root: Path) -> list[str]:
    """枚举根内普通文件相对路径（跳过符号链接目录与文件本身）。"""
    found: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode):
                kept_dirs.append(name)
        dirnames[:] = kept_dirs
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            rel = os.path.relpath(full, root).replace("\\", "/")
            found.append(rel)
    return sorted(found)


def precompress_directory(
    root: Path,
    *,
    encoders: tuple[str, ...] | None = None,
) -> PrecompressReport:
    """就地（通常是 staging 目录）生成并校验预压缩侧车文件。"""
    root = Path(root)
    if not root.is_dir():
        raise StaticPrecompressError(f"预压缩目录不存在：{root}")
    selected = tuple(encoders) if encoders is not None else available_encoders()
    for kind in selected:
        if kind not in _ENCODER_SUFFIX:
            raise StaticPrecompressError(f"未知预压缩编码：{kind}")
    # 显式指定编码但环境缺失时直接失败，避免静默生成不完整结果。
    for kind in selected:
        if kind == "br" and _brotli_binary() is None:
            raise StaticPrecompressError("缺少 brotli CLI，无法生成 .br 侧车文件")
        if kind == "zstd":
            try:
                from compression import zstd  # noqa: F401
            except Exception:  # noqa: BLE001
                if _zstd_cli() is None:
                    raise StaticPrecompressError("缺少 zstd 压缩能力") from None

    # BUG-1605：Caddy 对所有文件扩展名协商编码，生成白名单不能限制已有副本的校验。
    # 从已有副本反查原件，孤立下载资产不动，也无需为校验读取没有副本的大文件。
    # W03/H3：已有副本与原件一律受限打开（不跟随链接），解压输出限制为原件长度。
    root = Path(root)
    regular = _regular_files_inside(root)
    originals: list[str] = []
    by_suffix = {suffix: kind for kind, suffix in _ENCODER_SUFFIX.items()}
    for rel in regular:
        rel_path = Path(rel)
        if is_precompressible(rel_path):
            originals.append(rel)
        kind = by_suffix.get(rel_path.suffix.lower())
        if kind is None:
            continue
        suffix = _ENCODER_SUFFIX[kind]
        original_rel = rel_path.with_suffix("").as_posix()
        if not original_rel or original_rel == rel:
            continue
        original_st = _probe_inside(root, original_rel)
        if original_st is None:
            continue  # 孤立下载资产（如 release.tar.gz）：无原件，不解析
        if stat.S_ISLNK(original_st.st_mode) or not stat.S_ISREG(original_st.st_mode):
            raise StaticPrecompressError(f"拒绝校验链接或非普通原件：{original_rel}")
        if rel_path.suffix != suffix:
            # 在大小写敏感的卷上，.BR 是独立资产；仅校验按 .br 查找会命中的同一文件。
            # 大小写不敏感卷上 app.js.br 与 app.js.BR 指向同一 inode，需要按 sidecar 自身比较。
            sidecar_st = _probe_inside(root, rel)
            lookup_rel = original_rel + suffix
            lookup_st = _probe_inside(root, lookup_rel)
            if (
                lookup_st is None
                or sidecar_st is None
                or not stat.S_ISREG(lookup_st.st_mode)
                or (lookup_st.st_dev, lookup_st.st_ino)
                != (sidecar_st.st_dev, sidecar_st.st_ino)
            ):
                continue
        _validate_existing_sidecar_restricted(root, original_rel, rel, kind)
    counts = {kind: 0 for kind in selected}
    for rel in originals:
        path = root / rel
        try:
            with _open_restricted(root, rel) as fh:
                data = fh.read()
        except StaticPrecompressError:
            raise
        except OSError as exc:
            raise StaticPrecompressError(f"读取原始文件失败：{path}：{exc}") from exc
        for kind in selected:
            sidecar_rel = rel + _ENCODER_SUFFIX[kind]
            sidecar = root / sidecar_rel
            sidecar_st = _probe_inside(root, sidecar_rel)
            if sidecar_st is not None:
                if stat.S_ISLNK(sidecar_st.st_mode) or not stat.S_ISREG(sidecar_st.st_mode):
                    raise StaticPrecompressError(f"拒绝写入链接或非普通压缩副本：{sidecar}")
                continue
            compressed = _compress(kind, data)
            try:
                restored = _decompress(kind, compressed)
            except Exception as exc:  # noqa: BLE001
                raise StaticPrecompressError(
                    f"{kind} 校验解压失败：{path}：{exc}"
                ) from exc
            if restored != data:
                raise StaticPrecompressError(f"{kind} 预压缩内容与原文件不一致：{path}")
            try:
                sidecar.parent.mkdir(parents=True, exist_ok=True)
                out_fd = os.open(
                    str(sidecar),
                    os.O_WRONLY
                    | os.O_CREAT
                    | os.O_EXCL
                    | getattr(os, "O_NOFOLLOW", 0),
                    0o644,
                )
                with os.fdopen(out_fd, "wb") as handle:
                    handle.write(compressed)
                    handle.flush()
                    os.fsync(handle.fileno())
            except OSError as exc:
                raise StaticPrecompressError(f"写入压缩副本失败：{sidecar}：{exc}") from exc
            counts[kind] += 1
    report = PrecompressReport(
        files=len(originals),
        gzip_files=counts.get("gzip", 0),
        zstd_files=counts.get("zstd", 0),
        brotli_files=counts.get("br", 0),
        # 兼容字段：构建产物原始文件永不清理。
        removed=0,
    )
    log.info(
        "静态预压缩完成：%d 个文件（gzip %d、zstd %d、br %d），清理旧侧车 %d",
        report.files,
        report.gzip_files,
        report.zstd_files,
        report.brotli_files,
        report.removed,
    )
    return report
