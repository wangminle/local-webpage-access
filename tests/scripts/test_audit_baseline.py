"""W00 审计整改基线回归：故障复现、正常对照、既有行为锁定。

保留的既有缺陷用 ``xfail(strict=True)`` 锁定，待 W12 修复后转为正常通过；
M25 的失败后仍安装/运行行为在此锁定当前实现，待 W15 依新契约调整。
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml

from local_webpage_access.config import load_config
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.updater import migrate_config_defaults


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


# ---- H9：两个独立 Python 进程同时摄入同一内置网关日志 -------------------------


_H9_CHILD = r"""
import sys, time
from pathlib import Path
from local_webpage_access.paths import Workspace
from local_webpage_access.pageviews import (
    PageviewStore, _read_new_lines, builtin_cursor_key, parse_clf_line,
)

ws_root, role, ready_dir, log_file = sys.argv[1:5]
ws = Workspace(Path(ws_root))
store = PageviewStore.for_workspace(ws)
log_path = Path(log_file)
key = builtin_cursor_key("demo")
batch = _read_new_lines(log_path, key, store)
hits = [h for h in (parse_clf_line(ln) for ln in batch.lines) if h]
ready = Path(ready_dir)
(ready / f"{role}.ready").write_text("1", encoding="utf-8")
deadline = time.time() + 10
while not all((ready / f"{r}.ready").exists() for r in ("p1", "p2")):
    if time.time() > deadline:
        raise SystemExit(f"{role}: 等待另一进程读取超时")
    time.sleep(0.01)
if role == "p2":
    while not (ready / "p1.done").exists():
        if time.time() > deadline:
            raise SystemExit("p2: 等待 p1 记录超时")
        time.sleep(0.01)
commit = {}
store.record_file_batch(
    {"demo": hits}, "builtin", key, batch.next_offset, last_ts=batch.cursor_meta,
    expected_offset=batch.expected_offset,
    expected_meta=batch.expected_meta,
    expected_file_identity=batch.file_identity,
    expected_size=batch.expected_size,
    file_path=log_path,
    commit_result=commit,
)
if role == "p1":
    assert commit.get("committed") is True
    (ready / "p1.done").write_text("1", encoding="utf-8")
elif hits:
    # H9 新 CAS 契约：后提交者必须被识别为过期批次并丢弃，不得静默重复计数
    assert commit.get("committed") is False, commit
store.close()
"""


def test_baseline_h9_two_processes_double_count_xfail(tmp_path: Path) -> None:
    """两个进程携带完整 CAS 契约读到同一行：后提交者必须因 expected_offset 冲突丢弃。"""
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    logs = ws.app_logs("demo")
    logs.mkdir(parents=True, exist_ok=True)
    log_path = logs / "gateway.log"
    log_path.write_text(
        '127.0.0.1 - - [28/Jul/2026 00:30:00] "GET / HTTP/1.1" 200 1\n',
        encoding="utf-8",
    )
    ready = tmp_path / "ready"
    ready.mkdir()
    script = tmp_path / "h9_child.py"
    script.write_text(textwrap.dedent(_H9_CHILD), encoding="utf-8")
    env = dict(os.environ)
    repo = _repo_root()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(repo / "src"), str(repo), env.get("PYTHONPATH", "")]
    )
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), str(root), role, str(ready), str(log_path)],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for role in ("p1", "p2")
    ]
    outputs = []
    for proc in procs:
        out, err = proc.communicate(timeout=30)
        outputs.append((proc.returncode, out, err))
    assert all(code == 0 for code, _, _ in outputs), outputs
    store_hits = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sqlite3,sys;"
                "c=sqlite3.connect(sys.argv[1]);"
                "print(c.execute('SELECT COALESCE(SUM(hits),0) FROM pageviews WHERE instance_id=?', ('demo',)).fetchone()[0])"
            ),
            str(ws.run / "pageviews.db"),
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # 修复前实际输出为 2；正确语义应为 1（W12 修复后此断言会 XPASS strict 提示移除标记）
    assert int(store_hits) == 1, f"H9 修复前复现：hits={store_hits}（期望目标 1）"


def test_baseline_h9_single_process_normal_control(tmp_path: Path) -> None:
    """正常对照：单进程一次摄入只计 1 次，游标推进后不重复。"""
    from local_webpage_access.pageviews import PageviewStore, _ingest_builtin, _InstanceSource

    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    logs = ws.app_logs("demo")
    logs.mkdir(parents=True, exist_ok=True)
    (logs / "gateway.log").write_text(
        '127.0.0.1 - - [28/Jul/2026 00:30:00] "GET / HTTP/1.1" 200 1\n',
        encoding="utf-8",
    )
    store = PageviewStore.for_workspace(ws)
    try:
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        assert store.summary()["demo"]["hits"] == 1
    finally:
        store.close()


# ---- M23：嵌套事务捕获内层异常后外层提交仍保留内层写入的反例 -------------------


def test_baseline_m23_nested_txn_inner_failure_not_rolled_back_xfail(
    workspace: Workspace, registry: Registry
) -> None:
    """M23 反例：当前嵌套 txn 共享外层连接，内层异常前写入仍随外层提交。"""
    with registry.txn() as tx:
        tx.execute("CREATE TABLE IF NOT EXISTS baseline_nested(value TEXT)")
    with registry.txn() as outer:
        outer.execute("DELETE FROM baseline_nested")
        outer.execute("INSERT INTO baseline_nested VALUES ('outer')")
        with pytest.raises(RuntimeError, match="inner boom"):
            with registry.txn() as inner:
                inner.execute("INSERT INTO baseline_nested VALUES ('inner')")
                raise RuntimeError("inner boom")
    rows = [r["value"] for r in registry._fetchall("SELECT value FROM baseline_nested ORDER BY value")]
    # 修复前实际结果同时包含 outer 与 inner；目标语义应只保留 outer
    assert rows == ["outer"], f"M23 修复前反例：rows={rows}"


def test_baseline_m23_non_nested_failure_rolls_back_control(
    workspace: Workspace, registry: Registry
) -> None:
    """正常对照：外层事务异常回滚不落盘。"""
    with registry.txn() as tx:
        tx.execute("CREATE TABLE IF NOT EXISTS baseline_nested(value TEXT)")
    with pytest.raises(RuntimeError):
        with registry.txn() as outer:
            outer.execute("DELETE FROM baseline_nested")
            outer.execute("INSERT INTO baseline_nested VALUES ('rolled-back')")
            raise RuntimeError("outer boom")
    rows = registry._fetchall("SELECT value FROM baseline_nested")
    assert rows == []


# ---- M24：仅缺嵌套配置时升级需补齐默认值 --------------------------------------


def test_w05_2_m24_only_missing_nested_portpool_start_restores_and_preserves_end(
    workspace: Workspace,
) -> None:
    from local_webpage_access.config import Config
    from local_webpage_access import updater as updater_mod

    # W00/R12：用完整默认配置只删除嵌套键 portPool.start，确保顶层 missing 为空，
    # 真正只覆盖“仅缺嵌套字段”的回归场景；同时保留自定义 end。
    defaults = updater_mod._config_migration_defaults()
    data = yaml.safe_load(yaml.safe_dump(defaults, allow_unicode=True, sort_keys=False))
    data["portPool"]["end"] = 23456
    del data["portPool"]["start"]
    raw = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    plan = updater_mod._plan_config_migration(raw, defaults)
    assert plan.missing == [], "测试样本不得缺少任何顶层配置字段"
    assert plan.nested_done == {"portPool": {"start": Config().portPool.start}}
    workspace.config_path.write_text(raw, encoding="utf-8")
    cfg = load_config(workspace)
    assert cfg.portPool.start == Config().portPool.start and cfg.portPool.end == 23456
    missing, written = migrate_config_defaults(workspace, cfg)
    assert missing == [] and written is True
    parsed = yaml.safe_load(workspace.config_path.read_text(encoding="utf-8"))
    assert parsed["portPool"]["start"] == cfg.portPool.start
    assert parsed["portPool"]["end"] == 23456
    # 第二次运行无改动：不写盘、不重建备份
    before_text = workspace.config_path.read_text(encoding="utf-8")
    before_bak = workspace.config_path.with_suffix(".yml.bak").read_text(encoding="utf-8")
    missing2, written2 = migrate_config_defaults(workspace, load_config(workspace))
    assert missing2 == [] and written2 is False
    assert workspace.config_path.read_text(encoding="utf-8") == before_text
    assert workspace.config_path.with_suffix(".yml.bak").read_text(encoding="utf-8") == before_bak


def test_w05_2_m24_waiting_lock_preserves_new_value(workspace: Workspace) -> None:
    from local_webpage_access.config_edit import config_save_lock

    workspace.config_path.write_text(
        "managerPort: 17800\n"
        "portPool:\n"
        "  end: 23456\n",
        encoding="utf-8",
    )
    result: dict[str, object] = {}

    def _run_migrate() -> None:
        try:
            result["ret"] = migrate_config_defaults(workspace, load_config(workspace))
        except Exception as exc:  # noqa: BLE001
            result["error"] = exc

    with config_save_lock(workspace.config_path):
        thread = threading.Thread(target=_run_migrate)
        thread.start()
        # 等待迁移线程完成锁外读取并阻塞在保存锁上
        time.sleep(0.3)
        cfg = load_config(workspace)
        cfg.managerPort = 17899
        cfg.save(workspace.config_path)
        time.sleep(0.1)
    thread.join(timeout=15)
    assert "error" not in result, result
    parsed = yaml.safe_load(workspace.config_path.read_text(encoding="utf-8"))
    assert parsed["managerPort"] == 17899, "锁等待期间写入的新值不得被旧快照覆盖"
    assert parsed["portPool"]["start"] == load_config(workspace).portPool.start
    assert parsed["portPool"]["end"] == 23456


# ---- M25：源码更新被拒后停止安装与运行阶段（W15.1 策略已生效） ---------


def _git(repo: Path, *args: str) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if res.returncode != 0:
        raise AssertionError(f"git {args} 失败：{res.stderr}")
    return res.stdout


def _configure(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "t")


def _make_git_env(tmp_path: Path):
    from tests.scripts.test_update_source import GitEnv

    return GitEnv(tmp_path)


def _make_ws(tmp_path: Path) -> Path:
    from tests.scripts.test_update_source import _make_workspace

    return _make_workspace(tmp_path)


def _options(repo: Path, **kwargs):
    from tests.scripts.test_update_source import _flow_options

    return _flow_options(repo, **kwargs)


def test_baseline_m25_dirty_repo_blocks_install_and_runs_phase(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import update_flow

    git_env = _make_git_env(tmp_path)
    repo = git_env.repo
    git_env.push_commit("a.txt", "1", "V0.7.11")
    _git(repo, "reset", "-q", "--hard", "origin/main~1")
    (repo / "README.md").write_text("dirty local change\n", encoding="utf-8")
    head_before = _git(repo, "rev-parse", "HEAD").strip()
    ws_root = _make_ws(tmp_path)
    calls = {"pip": 0, "runtime": 0, "runtime_options": []}

    def _fake_pip(repo_arg):
        calls["pip"] += 1
        return "pip ok"

    def _fake_runtime(ws_arg, cfg_arg, reg_arg, inline_options, report):
        calls["runtime"] += 1
        calls["runtime_options"].append(inline_options)
        return None

    monkeypatch.setattr(update_flow, "run_pip_install", _fake_pip)
    monkeypatch.setattr(update_flow, "_run_runtime_phase", _fake_runtime)
    report = update_flow.run_update_flow(
        ws_root, _options(repo, restart_manager=True)
    )
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "failed"
    assert src.extra.get("errorKind") in ("dirty", "dirty_worktree", "blocked_dirty")
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before
    # W15.1/D3：工作树修改导致源码更新被拒后，在安装和运行阶段前返回失败
    assert calls["pip"] == 0
    assert calls["runtime"] == 0
    assert report.step("pip") is None
    assert (repo / "README.md").read_text(encoding="utf-8") == "dirty local change\n"


def test_baseline_m25_diverged_repo_blocks_install_and_runs_phase(
    tmp_path: Path, monkeypatch
) -> None:
    from local_webpage_access import update_flow

    git_env = _make_git_env(tmp_path)
    repo = git_env.repo
    # 远端新提交：用另一份 clone 产生分叉来源
    other = tmp_path / "other"
    subprocess.run(
        ["git", "clone", "-b", "main", str(git_env.remote), str(other)],
        capture_output=True,
        text=True,
        check=True,
    )
    _configure(other)
    (other / "README.md").write_text("remote change\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "remote side")
    _git(other, "push", "origin", "main")
    # 本地提交不同内容 → 分叉
    (repo / "README.md").write_text("local side\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "local side")
    head_before = _git(repo, "rev-parse", "HEAD").strip()
    ws_root = _make_ws(tmp_path)
    calls = {"pip": 0, "runtime": 0, "runtime_options": []}

    monkeypatch.setattr(
        update_flow,
        "run_pip_install",
        lambda repo_arg: calls.__setitem__("pip", calls["pip"] + 1) or "pip ok",
    )

    def _fake_runtime(ws_arg, cfg_arg, reg_arg, inline_options, report):
        calls["runtime"] += 1
        calls["runtime_options"].append(inline_options)

    monkeypatch.setattr(update_flow, "_run_runtime_phase", _fake_runtime)
    report = update_flow.run_update_flow(
        ws_root, _options(repo, restart_daemon=True)
    )
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "failed"
    assert src.extra.get("errorKind") not in (None, "fetch_failed")
    assert _git(repo, "rev-parse", "HEAD").strip() == head_before
    # W15.1/D3：分叉导致源码更新被拒后在安装和运行阶段前返回失败
    assert calls["pip"] == 0
    assert calls["runtime"] == 0
    assert report.step("pip") is None
