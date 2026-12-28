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
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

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


def _validate_existing_sidecar(
    sidecar: Path, original: Path, original_data: bytes, kind: str
) -> None:
    try:
        restored = _decompress(kind, sidecar.read_bytes())
    except OSError as exc:
        raise StaticPrecompressError(f"读取已有压缩文件失败：{sidecar}：{exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise StaticPrecompressError(
            f"{kind} 已有同名压缩文件但无法校验：{sidecar}：{exc}"
        ) from exc
    if restored != original_data:
        raise StaticPrecompressError(
            f"{kind} 已有同名压缩文件但内容与原文件不一致：{sidecar}（原文件 {original}）"
        )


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
    originals: list[Path] = []
    by_suffix = {suffix: kind for kind, suffix in _ENCODER_SUFFIX.items()}
    for path in sorted(root.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if is_precompressible(path):
            originals.append(path)
        kind = by_suffix.get(path.suffix.lower())
        if kind is None:
            continue
        original = path.with_suffix("")
        if not original.is_file():
            continue
        if path.suffix != _ENCODER_SUFFIX[kind]:
            # 在大小写敏感的卷上，.BR 是独立资产；仅校验按 .br 查找会命中的同一文件。
            lookup = _sidecar_path(original, kind)
            if not lookup.is_file() or not lookup.samefile(path):
                continue
        try:
            data = original.read_bytes()
        except OSError as exc:
            raise StaticPrecompressError(f"读取原始文件失败：{original}：{exc}") from exc
        _validate_existing_sidecar(path, original, data, kind)
    counts = {kind: 0 for kind in selected}
    for path in originals:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise StaticPrecompressError(f"读取原始文件失败：{path}：{exc}") from exc
        for kind in selected:
            sidecar = _sidecar_path(path, kind)
            if sidecar.exists():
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
                sidecar.write_bytes(compressed)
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
