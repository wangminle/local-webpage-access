#!/usr/bin/env python3
"""LWA 检查点与本地评测现场的汇总报告与安全瘦身脚本。

典型用法：
1. 只读预览（默认，不写不删）：
   python3 scripts/compact_checkpoint.py design/5-checkpoints/2026-12-08-eval16

2. 生成精简报告到 design/5-checkpoints/<run-id>/（不删除原文件）：
   python3 scripts/compact_checkpoint.py local-eval/20261208-r6 \
     --output design/5-checkpoints/20261208-r6 --write-report

3. 生成报告并清理重型中间目录（可先 --archive-to 打包到同步树外冷存）：
   python3 scripts/compact_checkpoint.py design/5-checkpoints/2026-12-08-eval16 \
     --write-report --archive-to ~/lwa-eval-archive/2026-12-08-eval16.tar.gz --prune
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import tarfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

# 可再生的重型中间目录名（精确匹配目录名；不递归深入已命中的重型目录）
PRUNABLE_DIR_NAMES: frozenset[str] = frozenset(
    {
        "venv",
        ".venv",
        "checkout",
        "upstream.git",
        "wheels",
        "wheelhouse",
        "workspace",
        "node_modules",
        "npm-cache",
        "npm-lock-cache",
        "pkg-cache",
        "corepack-home",
        "host-bin",
        "node24",
        "samples",
        "samples-raw",
        "inputs",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)

# 任何情况下都不允许被当成重型垃圾删除的核心保留目录名
PROTECTED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "final-cleanup",
        "scripts",
    }
)

_USERINFO_URL_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@", re.IGNORECASE)
_AUTH_HEADER_RE = re.compile(
    r"(?im)^(\s*(?:authorization|x-lwa-token|x-api-key)\s*:\s*)(.+)$"
)
_BEARER_RE = re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}")


def redact_text(text: str) -> str:
    """对 URL 凭据与常见鉴权头/Bearer token 做脱敏。"""
    text = _USERINFO_URL_RE.sub(r"\1***:***@", text)
    text = _AUTH_HEADER_RE.sub(r"\1<REDACTED>", text)
    text = _BEARER_RE.sub(r"\1<REDACTED>", text)
    return text


def format_bytes(size: int) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(size)
    for unit in units:
        if value < 1024.0 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{size} B"


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _dir_stats(root: Path) -> tuple[int, int]:
    """统计目录总文件数与字节数（不跟随符号链接）。"""
    files = 0
    total_bytes = 0
    if root.is_symlink():
        return 0, 0
    if root.is_file():
        try:
            return 1, root.lstat().st_size
        except OSError:
            return 0, 0
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for fn in filenames:
            fp = os.path.join(dirpath, fn)
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            files += 1
            total_bytes += st.st_size
    return files, total_bytes


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def find_active_pids(root: Path) -> list[tuple[Path, int]]:
    """检查源目录内是否存在仍存活的 .pid 进程记录。"""
    active: list[tuple[Path, int]] = []
    for dirpath, _dirnames, filenames in os.walk(root, followlinks=False):
        for fn in filenames:
            if not fn.endswith(".pid"):
                continue
            p = Path(dirpath) / fn
            try:
                raw = p.read_text(encoding="utf-8", errors="ignore").strip()
                pid = int(raw.splitlines()[0].strip())
            except (OSError, ValueError, IndexError):
                continue
            if _is_pid_alive(pid):
                active.append((p, pid))
    return active


def validate_safe_source(source: Path, repo_root: Path | None = None) -> None:
    """安全护栏：拒绝操作生产 runtime/、仓库根或用户家目录。"""
    root = (repo_root or _repo_root()).resolve()
    resolved = source.resolve()
    if not resolved.is_dir():
        raise ValueError(f"源目录不存在或不是目录：{source}")
    home = Path.home().resolve()
    runtime_dir = (root / "runtime").resolve()
    forbidden = {root, home, Path("/").resolve(), runtime_dir}
    if resolved in forbidden:
        raise ValueError(f"安全护栏拒绝操作受保护路径：{resolved}")
    if resolved.is_relative_to(runtime_dir):
        raise ValueError(f"安全护栏禁止触碰生产 runtime 目录：{resolved}")
    if resolved == (root / "design" / "5-checkpoints").resolve():
        raise ValueError("安全护栏拒绝直接操作整个 design/5-checkpoints 根目录，请指定单个子目录")


def validate_archive_path(archive_path: Path, repo_root: Path | None = None) -> None:
    """确保冷存归档包不会反向落入 Syncthing 同步目录 design/5-checkpoints/。"""
    root = (repo_root or _repo_root()).resolve()
    resolved = archive_path.resolve()
    checkpoints_dir = (root / "design" / "5-checkpoints").resolve()
    if resolved.is_relative_to(checkpoints_dir):
        raise ValueError(
            f"归档包不应放进 design/5-checkpoints/（会被 Syncthing 同步到 NAS）：{resolved}"
        )


@dataclass
class PruneCandidate:
    path: Path
    rel_path: str
    reason: str
    files: int
    bytes: int


@dataclass
class ScanReport:
    source: Path
    total_files: int = 0
    total_bytes: int = 0
    results_tsv: list[dict[str, Any]] = field(default_factory=list)
    failed_attempts: list[dict[str, Any]] = field(default_factory=list)
    passed_attempt_dirs: list[Path] = field(default_factory=list)
    status_files: list[dict[str, Any]] = field(default_factory=list)
    sha_manifests: list[dict[str, Any]] = field(default_factory=list)
    prune_candidates: list[PruneCandidate] = field(default_factory=list)
    active_pids: list[tuple[Path, int]] = field(default_factory=list)


def _parse_results_tsv(path: Path, rel: str) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    samples: dict[str, Counter[str]] = defaultdict(Counter)
    failures: list[dict[str, str]] = []
    total_rows = 0
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return {"path": rel, "rows": 0, "statusCounts": {}, "failures": []}
    for line in lines:
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        sample, step, status = parts[0].strip(), parts[1].strip(), parts[2].strip()
        detail = redact_text(parts[3].strip()) if len(parts) >= 4 else ""
        total_rows += 1
        counts[status] += 1
        samples[sample][status] += 1
        if status.upper() in {"FAIL", "ERROR", "TIMEOUT"}:
            failures.append(
                {"sample": sample, "step": step, "status": status, "detail": detail[:240]}
            )
    return {
        "path": rel,
        "rows": total_rows,
        "statusCounts": dict(counts),
        "sampleCounts": {k: dict(v) for k, v in sorted(samples.items())},
        "failures": failures,
    }


def _extract_attempt_failure(meta_path: Path, source: Path) -> dict[str, Any] | None:
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(meta, dict):
        return None
    rc = meta.get("exitCode", meta.get("exit_code", meta.get("returncode", 0)))
    if rc == 0:
        return None
    attempt_dir = meta_path.parent
    rel = attempt_dir.relative_to(source).as_posix()
    cmd_text = ""
    cmd_path = attempt_dir / "command.json"
    if cmd_path.is_file():
        try:
            cmd_obj = json.loads(cmd_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(cmd_obj, dict) and isinstance(cmd_obj.get("argv"), list):
                cmd_text = " ".join(str(x) for x in cmd_obj["argv"])
            else:
                cmd_text = str(cmd_obj)
        except (OSError, json.JSONDecodeError):
            cmd_text = ""
    err_tail = ""
    for err_name in ("stderr.log", "stderr.txt"):
        ep = attempt_dir / err_name
        if ep.is_file():
            try:
                lines = ep.read_text(encoding="utf-8", errors="replace").strip().splitlines()
                err_tail = "\n".join(lines[-12:])
            except OSError:
                pass
            break
    return {
        "path": rel,
        "exitCode": rc,
        "elapsedSeconds": meta.get("elapsedSeconds", meta.get("duration_sec")),
        "command": redact_text(cmd_text)[:300],
        "stderrTail": redact_text(err_tail)[-1000:],
    }


def _summarize_status_json(path: Path, rel: str) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    summary: dict[str, Any] = {"path": rel}
    for key in ("ok", "status", "result", "phase", "frozen_oid", "target_oid", "generated_at"):
        if key in data and isinstance(data[key], (bool, str, int, float)):
            summary[key] = data[key]
    if "summary" in data and isinstance(data["summary"], str):
        summary["summary"] = redact_text(data["summary"])[:240]
    if "error" in data and data["error"]:
        summary["error"] = redact_text(str(data["error"]))[:240]
    return summary


def _summarize_sha_manifest(path: Path, rel: str) -> dict[str, Any]:
    entries = 0
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                entries += 1
        digest = _sha256_file(path)
    except OSError:
        digest = ""
    return {"path": rel, "entries": entries, "sha256": digest}


def scan_source(
    source: Path,
    *,
    prune_passed_attempts: bool = False,
    prune_raw_evidence: bool = False,
) -> ScanReport:
    """只读扫描测试源目录，提取结构化核心结果与可安全瘦身候选列表。"""
    source = source.resolve()
    report = ScanReport(source=source)
    report.total_files, report.total_bytes = _dir_stats(source)
    report.active_pids = find_active_pids(source)

    prune_seen: set[Path] = set()

    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        cur = Path(dirpath)
        dirnames.sort()

        # 识别可再生的重型中间目录，命中后不再继续深入递归其内部
        kept_dirs: list[str] = []
        for d in dirnames:
            child = cur / d
            if child.is_symlink():
                kept_dirs.append(d)
                continue
            if d in PRUNABLE_DIR_NAMES:
                files, size = _dir_stats(child)
                report.prune_candidates.append(
                    PruneCandidate(
                        path=child,
                        rel_path=child.relative_to(source).as_posix(),
                        reason=f"可再生中间目录（{d}/）",
                        files=files,
                        bytes=size,
                    )
                )
                prune_seen.add(child)
                continue
            if prune_raw_evidence and d == "evidence" and cur.name not in PROTECTED_DIR_NAMES:
                files, size = _dir_stats(child)
                report.prune_candidates.append(
                    PruneCandidate(
                        path=child,
                        rel_path=child.relative_to(source).as_posix(),
                        reason="原始逐命令证据目录（--prune-raw-evidence）",
                        files=files,
                        bytes=size,
                    )
                )
                prune_seen.add(child)
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs

        for fn in sorted(filenames):
            fp = cur / fn
            if fp.is_symlink():
                continue
            rel = fp.relative_to(source).as_posix()
            if fn.endswith(".tsv") and "result" in fn.lower():
                report.results_tsv.append(_parse_results_tsv(fp, rel))
            elif fn == "meta.json" and cur.name.startswith("attempt-"):
                failure = _extract_attempt_failure(fp, source)
                if failure is not None:
                    report.failed_attempts.append(failure)
                else:
                    report.passed_attempt_dirs.append(cur)
            elif fn in {"status.json", "report.json"}:
                st = _summarize_status_json(fp, rel)
                if st is not None:
                    report.status_files.append(st)
            elif fn == "SHA256SUMS" or fn.startswith("SHA256SUMS."):
                report.sha_manifests.append(_summarize_sha_manifest(fp, rel))

    if prune_passed_attempts:
        for attempt_dir in sorted(report.passed_attempt_dirs):
            if any(attempt_dir == p or attempt_dir.is_relative_to(p) for p in prune_seen):
                continue
            files, size = _dir_stats(attempt_dir)
            report.prune_candidates.append(
                PruneCandidate(
                    path=attempt_dir,
                    rel_path=attempt_dir.relative_to(source).as_posix(),
                    reason="已通过的 attempt 原始输出（exitCode=0）",
                    files=files,
                    bytes=size,
                )
            )
            prune_seen.add(attempt_dir)

    report.prune_candidates.sort(key=lambda item: item.bytes, reverse=True)
    return report


def build_summary_dict(report: ScanReport, *, output_dir: Path) -> dict[str, Any]:
    prune_files = sum(c.files for c in report.prune_candidates)
    prune_bytes = sum(c.bytes for c in report.prune_candidates)
    return {
        "generatedAt": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
        "sourceDir": str(report.source),
        "outputDir": str(output_dir.resolve()),
        "totals": {
            "files": report.total_files,
            "bytes": report.total_bytes,
            "humanSize": format_bytes(report.total_bytes),
        },
        "reclaimable": {
            "candidateCount": len(report.prune_candidates),
            "files": prune_files,
            "bytes": prune_bytes,
            "humanSize": format_bytes(prune_bytes),
            "retainedBytesEstimate": max(0, report.total_bytes - prune_bytes),
            "retainedHumanSizeEstimate": format_bytes(max(0, report.total_bytes - prune_bytes)),
        },
        "activePids": [
            {"path": p.relative_to(report.source).as_posix(), "pid": pid}
            for p, pid in report.active_pids
        ],
        "resultsTsv": report.results_tsv,
        "failedAttempts": report.failed_attempts,
        "passedAttemptCount": len(report.passed_attempt_dirs),
        "statusFiles": report.status_files,
        "shaManifests": report.sha_manifests,
        "pruneCandidates": [
            {
                "relPath": c.rel_path,
                "reason": c.reason,
                "files": c.files,
                "bytes": c.bytes,
                "humanSize": format_bytes(c.bytes),
            }
            for c in report.prune_candidates
        ],
    }


def render_markdown_report(summary: dict[str, Any]) -> str:
    lines: list[str] = [
        f"# 检查点汇总报告：{Path(summary['sourceDir']).name}",
        "",
        f"- 生成时间：`{summary['generatedAt']}`",
        f"- 源目录：`{summary['sourceDir']}`",
        f"- 归档输出目录：`{summary['outputDir']}`",
        f"- 扫描总量：**{summary['totals']['humanSize']}**（{summary['totals']['files']} 个文件）",
        f"- 可安全瘦身：**{summary['reclaimable']['humanSize']}**"
        f"（{summary['reclaimable']['files']} 个文件，{summary['reclaimable']['candidateCount']} 个目录）"
        f"，瘦身后预计保留：**{summary['reclaimable']['retainedHumanSizeEstimate']}**",
        "",
    ]

    if summary["activePids"]:
        lines.append("## 活跃进程提醒")
        lines.append("")
        for item in summary["activePids"]:
            lines.append(f"- 存活 PID `{item['pid']}`（`{item['path']}`）")
        lines.append("")

    if summary["resultsTsv"]:
        lines.append("## 结果汇总（results.tsv）")
        lines.append("")
        for tsv in summary["resultsTsv"]:
            counts = " / ".join(f"{k}={v}" for k, v in sorted(tsv["statusCounts"].items()))
            lines.append(f"### `{tsv['path']}`（共 {tsv['rows']} 条：{counts or '空'}）")
            lines.append("")
            if tsv["failures"]:
                lines.append("| 样本 | 步骤 | 状态 | 说明 |")
                lines.append("| --- | --- | --- | --- |")
                for row in tsv["failures"][:40]:
                    detail = row["detail"].replace("|", "\\|")
                    lines.append(f"| {row['sample']} | {row['step']} | {row['status']} | {detail} |")
                if len(tsv["failures"]) > 40:
                    lines.append("\n> 仅展示前 40 条失败记录，完整列表见 `summary.json`。")
                lines.append("")

    if summary["failedAttempts"]:
        lines.append(
            f"## 失败 Attempt 摘录（非零退出 {len(summary['failedAttempts'])} 项，"
            f"通过 {summary['passedAttemptCount']} 项）"
        )
        lines.append("")
        for item in summary["failedAttempts"][:30]:
            dur = f"{item['elapsedSeconds']}s" if item.get("elapsedSeconds") is not None else "-"
            lines.append(f"### `{item['path']}`（exit={item['exitCode']}，耗时 {dur}）")
            lines.append("")
            if item["command"]:
                lines.append(f"- 命令：`{item['command']}`")
            if item["stderrTail"]:
                lines.append("")
                lines.append("```text")
                lines.append(item["stderrTail"])
                lines.append("```")
            lines.append("")
        if len(summary["failedAttempts"]) > 30:
            lines.append(
                f"> 共 {len(summary['failedAttempts'])} 项失败，仅内嵌前 30 项，全部见 `summary.json`。"
            )
            lines.append("")

    if summary["statusFiles"]:
        lines.append(f"## 状态与对账文件摘要（共 {len(summary['statusFiles'])} 份）")
        lines.append("")
        lines.append("| 文件 | ok | 状态/阶段 | 摘要 |")
        lines.append("| --- | --- | --- | --- |")
        for st in summary["statusFiles"][:50]:
            ok_val = "-" if "ok" not in st else str(st["ok"])
            state = str(st.get("status") or st.get("result") or st.get("phase") or "-")
            note = str(st.get("summary") or st.get("error") or "-").replace("|", "\\|")
            lines.append(f"| `{st['path']}` | {ok_val} | {state} | {note} |")
        if len(summary["statusFiles"]) > 50:
            lines.append("\n> 仅展示前 50 份，完整列表见 `summary.json`。")
        lines.append("")

    if summary["shaManifests"]:
        total_entries = sum(m["entries"] for m in summary["shaManifests"])
        lines.append(
            f"## 证据校验清单索引（{len(summary['shaManifests'])} 份，合计 {total_entries} 条）"
        )
        lines.append("")
        lines.append("| 清单路径 | 条目数 | 清单自身 SHA-256 |")
        lines.append("| --- | ---: | --- |")
        for m in summary["shaManifests"][:60]:
            lines.append(f"| `{m['path']}` | {m['entries']} | `{m['sha256'][:16]}…` |")
        if len(summary["shaManifests"]) > 60:
            lines.append(f"\n> 共 {len(summary['shaManifests'])} 份清单，完整哈希见 `summary.json`。")
        lines.append("")

    if summary["pruneCandidates"]:
        lines.append("## 可清理中间目录清单（按体积降序）")
        lines.append("")
        lines.append("| 目录 | 体积 | 文件数 | 判定原因 |")
        lines.append("| --- | ---: | ---: | --- |")
        for item in summary["pruneCandidates"][:40]:
            lines.append(
                f"| `{item['relPath']}` | {item['humanSize']} | {item['files']} | {item['reason']} |"
            )
        if len(summary["pruneCandidates"]) > 40:
            lines.append(
                f"\n> 共 {len(summary['pruneCandidates'])} 个可清理目录，其余较小项见 `summary.json`。"
            )
        lines.append("")

    return "\n".join(lines)


def archive_candidates(source: Path, candidates: list[PruneCandidate], archive_path: Path) -> None:
    """将待清理目录打包为单个 tar.gz 冷存归档（不跟随符号链接）。"""
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, "w:gz") as tar:
        for item in candidates:
            if item.path.exists() and not item.path.is_symlink():
                tar.add(item.path, arcname=item.rel_path, recursive=True)


def prune_candidates(candidates: list[PruneCandidate], source: Path) -> tuple[int, int]:
    """安全删除候选目录（二次确认均严格位于 source 下且非符号链接）。"""
    removed_dirs = 0
    reclaimed_bytes = 0
    resolved_source = source.resolve()
    for item in candidates:
        target = item.path
        if target.is_symlink() or not target.exists():
            continue
        if not target.resolve().is_relative_to(resolved_source):
            raise ValueError(f"安全护栏拒绝删除源目录外的路径：{target}")
        shutil.rmtree(target)
        removed_dirs += 1
        reclaimed_bytes += item.bytes
    return removed_dirs, reclaimed_bytes


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="汇总 LWA 测试/检查点核心报告，并安全瘦身可再生中间目录（默认仅只读预览）。"
    )
    parser.add_argument("source", type=Path, help="源测试目录或检查点目录")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="精简报告输出目录（默认：源在 design/5-checkpoints/ 内则就地写入，否则写入 design/5-checkpoints/<名称>）",
    )
    parser.add_argument(
        "--write-report",
        action="store_true",
        help="将 REPORT.md 与 summary.json 写入输出目录（不带此项则为纯只读预览）",
    )
    parser.add_argument(
        "--prune",
        action="store_true",
        help="删除可再生的重型中间目录（需配合 --write-report，或输出目录已存在 REPORT.md）",
    )
    parser.add_argument(
        "--prune-passed-attempts",
        action="store_true",
        help="同时将已通过（exitCode=0）的 attempt-* 目录纳入清理候选",
    )
    parser.add_argument(
        "--prune-raw-evidence",
        action="store_true",
        help="同时将各子目录下的原始 evidence/ 目录纳入清理候选（汇总报告与 SHA 索引已提取）",
    )
    parser.add_argument(
        "--archive-to",
        type=Path,
        default=None,
        help="在 --prune 前将待清理目录打包为单个 .tar.gz（不可位于 design/5-checkpoints/ 内）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使检测到存活 .pid 也允许执行 --prune（默认拒绝）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="在标准输出打印机器可读的 JSON 摘要",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    repo_root = _repo_root()
    source = args.source.expanduser().resolve()

    try:
        validate_safe_source(source, repo_root=repo_root)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    checkpoints_root = (repo_root / "design" / "5-checkpoints").resolve()
    if args.output is not None:
        output_dir = args.output.expanduser().resolve()
    elif source.is_relative_to(checkpoints_root):
        output_dir = source
    else:
        output_dir = checkpoints_root / source.name

    if args.archive_to is not None:
        try:
            validate_archive_path(args.archive_to.expanduser(), repo_root=repo_root)
        except ValueError as exc:
            print(f"[ERROR] {exc}", file=sys.stderr)
            return 2

    report = scan_source(
        source,
        prune_passed_attempts=args.prune_passed_attempts,
        prune_raw_evidence=args.prune_raw_evidence,
    )
    summary = build_summary_dict(report, output_dir=output_dir)
    md_text = render_markdown_report(summary)

    if args.write_report:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "REPORT.md").write_text(md_text, encoding="utf-8")
        (output_dir / "summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    if args.prune:
        if not args.write_report and not (output_dir / "REPORT.md").is_file():
            print(
                "[ERROR] 为防止未汇总先删数据，--prune 要求配合 --write-report，"
                f"或目标目录已有 REPORT.md：{output_dir / 'REPORT.md'}",
                file=sys.stderr,
            )
            return 2
        if report.active_pids and not args.force:
            pids = ", ".join(f"{pid} ({p.name})" for p, pid in report.active_pids)
            print(
                f"[ERROR] 检测到活跃测试进程（{pids}），已中止清理；确认停止后重试或加 --force。",
                file=sys.stderr,
            )
            return 2
        if args.archive_to is not None and report.prune_candidates:
            archive_target = args.archive_to.expanduser().resolve()
            archive_candidates(source, report.prune_candidates, archive_target)
            print(f"[ARCHIVE] 已打包 {len(report.prune_candidates)} 个目录 -> {archive_target}")
        removed, reclaimed = prune_candidates(report.prune_candidates, source)
        print(
            f"[PRUNE] 已清理 {removed} 个中间目录，释放 {format_bytes(reclaimed)}（源目录：{source}）"
        )

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        mode = "DRY-RUN 预览" if (not args.write_report and not args.prune) else "执行完成"
        print(f"=== [{mode}] {source.name} ===")
        print(f"源目录：{source}")
        print(f"报告目录：{output_dir}")
        print(f"当前总量：{summary['totals']['humanSize']}（{summary['totals']['files']} 文件）")
        print(
            f"可瘦身量：{summary['reclaimable']['humanSize']}（{summary['reclaimable']['files']} 文件，"
            f"{summary['reclaimable']['candidateCount']} 目录）"
        )
        print(f"瘦身后预计保留：{summary['reclaimable']['retainedHumanSizeEstimate']}")
        print(
            f"结构化摘录：results.tsv={len(report.results_tsv)} 份，"
            f"失败 attempt={len(report.failed_attempts)} 项（通过 {len(report.passed_attempt_dirs)} 项），"
            f"status/report={len(report.status_files)} 份，SHA 清单={len(report.sha_manifests)} 份"
        )
        if report.active_pids:
            print(f"[WARN] 检测到存活 PID：{len(report.active_pids)} 个")
        if report.prune_candidates:
            print("Top 可清理目录：")
            for c in report.prune_candidates[:10]:
                print(f"  - {c.rel_path}: {format_bytes(c.bytes)} ({c.files} files) [{c.reason}]")
        if args.write_report:
            print(f"已写出：{output_dir / 'REPORT.md'} 与 {output_dir / 'summary.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
