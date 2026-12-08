"""Tests for scripts/compact_checkpoint.py."""

from __future__ import annotations

import json
import os
import tarfile
from pathlib import Path

import pytest

from scripts import compact_checkpoint as cc


def _build_sample_run(root: Path) -> Path:
    run = root / "sample-run"
    # results.tsv
    (run / "H-MAC").mkdir(parents=True)
    (run / "H-MAC" / "results.tsv").write_text(
        "A01\tDEP\tPASS\tok\n"
        "A07\tDEP-START\tFAIL\tproxy http://alice:secret123@127.0.0.1:8080 failed\n",
        encoding="utf-8",
    )
    # passed attempt + failed attempt
    ok_att = run / "H-MAC" / "A01" / "DEP" / "attempt-1"
    ok_att.mkdir(parents=True)
    (ok_att / "meta.json").write_text(json.dumps({"exitCode": 0, "elapsedSeconds": 2}), encoding="utf-8")
    (ok_att / "stdout.log").write_text("all good\n", encoding="utf-8")

    bad_att = run / "H-MAC" / "A07" / "DEP-START" / "attempt-1"
    bad_att.mkdir(parents=True)
    (bad_att / "meta.json").write_text(json.dumps({"exitCode": 1, "elapsedSeconds": 11}), encoding="utf-8")
    (bad_att / "command.json").write_text(
        json.dumps({"argv": ["lwa", "start", "eval-a07", "--url", "https://bob:pw@example.com"]}),
        encoding="utf-8",
    )
    (bad_att / "stderr.log").write_text(
        "Authorization: Bearer supersecrettoken12345\n"
        "error: engines incompatible\n",
        encoding="utf-8",
    )

    # status.json & SHA256SUMS & final-cleanup
    (run / "final-cleanup").mkdir(parents=True)
    (run / "final-cleanup" / "report.json").write_text(
        json.dumps({"ok": True, "summary": "all clean"}), encoding="utf-8"
    )
    (run / "SHA256SUMS").write_text("deadbeef  H-MAC/results.tsv\n", encoding="utf-8")

    # prunable heavy dirs
    (run / "venv" / "lib").mkdir(parents=True)
    (run / "venv" / "lib" / "big.bin").write_bytes(b"x" * 2048)
    (run / "sub" / "workspace" / "apps").mkdir(parents=True)
    (run / "sub" / "workspace" / "apps" / "cache.dat").write_bytes(b"y" * 4096)
    (run / "sub" / "evidence").mkdir(parents=True)
    (run / "sub" / "evidence" / "raw.txt").write_bytes(b"z" * 1024)
    return run


def test_dry_run_is_read_only_and_redacts_secrets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = _build_sample_run(tmp_path)
    out = tmp_path / "out-checkpoint"

    rc = cc.main([str(run), "--output", str(out), "--json"])
    assert rc == 0
    assert not out.exists()
    assert (run / "venv" / "lib" / "big.bin").exists()

    payload = json.loads(capsys.readouterr().out)
    assert payload["reclaimable"]["candidateCount"] == 2
    assert len(payload["failedAttempts"]) == 1
    assert payload["passedAttemptCount"] == 1
    fail = payload["failedAttempts"][0]
    assert "pw@example.com" not in fail["command"]
    assert "***:***@" in fail["command"]
    assert "supersecrettoken12345" not in fail["stderrTail"]
    assert "<REDACTED>" in fail["stderrTail"]
    assert "secret123" not in json.dumps(payload["resultsTsv"])


def test_write_report_archive_and_prune_preserves_protected_files(tmp_path: Path) -> None:
    run = _build_sample_run(tmp_path)
    out = tmp_path / "checkpoint-out"
    archive = tmp_path / "cold" / "sample-run.tar.gz"

    rc = cc.main(
        [
            str(run),
            "--output",
            str(out),
            "--write-report",
            "--prune-passed-attempts",
            "--prune-raw-evidence",
            "--archive-to",
            str(archive),
            "--prune",
        ]
    )
    assert rc == 0
    assert (out / "REPORT.md").is_file()
    assert (out / "summary.json").is_file()
    report_md = (out / "REPORT.md").read_text(encoding="utf-8")
    assert "A07" in report_md
    assert "SHA256SUMS" in report_md

    # Heavy dirs & passed attempt pruned; protected & failed evidence retained
    assert not (run / "venv").exists()
    assert not (run / "sub" / "workspace").exists()
    assert not (run / "sub" / "evidence").exists()
    assert not (run / "H-MAC" / "A01" / "DEP" / "attempt-1").exists()
    assert (run / "H-MAC" / "A07" / "DEP-START" / "attempt-1" / "stderr.log").is_file()
    assert (run / "final-cleanup" / "report.json").is_file()
    assert (run / "SHA256SUMS").is_file()

    # Cold archive contains pruned heavy dirs
    assert archive.is_file()
    with tarfile.open(archive, "r:gz") as tar:
        names = tar.getnames()
    assert any(n.startswith("venv") for n in names)
    assert any(n.startswith("sub/workspace") for n in names)


def test_prune_requires_report_and_blocks_active_pid(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    run = _build_sample_run(tmp_path)
    out = tmp_path / "out"

    # Refuses --prune without report
    rc_no_report = cc.main([str(run), "--output", str(out), "--prune"])
    assert rc_no_report == 2
    assert (run / "venv").exists()
    assert "未汇总" in capsys.readouterr().err

    # Refuses --prune when active pid exists
    (run / "runner.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    rc_pid = cc.main([str(run), "--output", str(out), "--write-report", "--prune"])
    assert rc_pid == 2
    assert (run / "venv").exists()
    assert "活跃测试进程" in capsys.readouterr().err


def test_guardrails_block_runtime_and_checkpoints_archive(tmp_path: Path) -> None:
    fake_repo = tmp_path / "repo"
    (fake_repo / "runtime" / "lwa-eval").mkdir(parents=True)
    (fake_repo / "design" / "5-checkpoints").mkdir(parents=True)

    with pytest.raises(ValueError, match="runtime"):
        cc.validate_safe_source(fake_repo / "runtime", repo_root=fake_repo)
    with pytest.raises(ValueError, match="runtime"):
        cc.validate_safe_source(fake_repo / "runtime" / "lwa-eval", repo_root=fake_repo)
    with pytest.raises(ValueError, match="5-checkpoints"):
        cc.validate_safe_source(fake_repo / "design" / "5-checkpoints", repo_root=fake_repo)
    with pytest.raises(ValueError, match="Syncthing"):
        cc.validate_archive_path(
            fake_repo / "design" / "5-checkpoints" / "bad.tar.gz", repo_root=fake_repo
        )
