"""IMP-063 ``lwa update`` 一键 GitHub 更新通道测试。

git 测试统一用**临时 bare remote + clone 夹具**，禁止依赖外网与真实 GitHub。
覆盖 063.01-06.12：目标解析、互斥锁、九态关系、SourceCheckReport v1、固定 OID
快进、skip-pip 门控、handoff 接力与 CLI check/dry-run 契约。
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from local_webpage_access import update_source as us
from local_webpage_access.paths import Workspace
from local_webpage_access.update_flow import run_update_flow
from local_webpage_access.updater import UpdateOptions, UpdateReport, StepResult

# ---- merged imports ----
from datetime import datetime
from datetime import timedelta
from local_webpage_access.config import Config
from local_webpage_access.doctor import check_version_freshness
from local_webpage_access.config import default_config
from local_webpage_access.doctor import STATUS_OK
from local_webpage_access.doctor import STATUS_WARN
from local_webpage_access.doctor import check_service_version_drift


# ---- git 夹具 ---------------------------------------------------------------


def _git(repo: Path, *args: str, check: bool = True) -> str:
    res = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    if check and res.returncode != 0:
        raise AssertionError(f"git {args} 失败：{res.stderr}")
    return res.stdout


def _commit(repo: Path, filename: str, content: str, subject: str) -> str:
    (repo / filename).write_text(content, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-m", subject)
    return _git(repo, "rev-parse", "HEAD").strip()


class GitEnv:
    """bare remote + clone（remote 名 origin，分支 main）。"""

    def __init__(self, tmp: Path, *, clone_depth: int | None = None) -> None:
        self.remote = tmp / "remote.git"
        self.remote.mkdir(parents=True)
        _git(self.remote, "init", "--bare", "-b", "main")
        # 种子提交（先在工作区做好再推）——两个提交保证 depth=1 克隆真正截断
        seed = tmp / "seed"
        _git_run(["git", "init", "-b", "main", str(seed)])
        _configure(seed)
        _commit(seed, "pyproject.toml", "[project]\nname='local-webpage-access'\n", "init")
        _commit(seed, "README.md", "# t\n", "V0.7.9-Build1")
        _git(seed, "remote", "add", "origin", str(self.remote))
        _git(seed, "push", "origin", "main")
        depth_args = ["--depth", str(clone_depth), "--no-local"] if clone_depth else []
        self.repo = tmp / "repo"
        _git_run(["git", "clone", *depth_args, "-b", "main", str(self.remote), str(self.repo)])
        _configure(self.repo)

    def push_commit(self, filename: str, content: str, subject: str) -> str:
        oid = _commit(self.repo, filename, content, subject)
        _git(self.repo, "push", "origin", "main")
        return oid


    @classmethod
    def from_template(cls, template: GitEnv, tmp: Path) -> GitEnv:
        """从模块级模板目录拷贝 bare remote + clone，避免每用例重复跑 12+ 次 git。"""
        obj = cls.__new__(cls)
        obj.remote = tmp / "remote.git"
        obj.repo = tmp / "repo"
        shutil.copytree(template.remote, obj.remote)
        shutil.copytree(template.repo, obj.repo)
        cfg_path = obj.repo / ".git" / "config"
        cfg_text = cfg_path.read_text(encoding="utf-8")
        cfg_text = cfg_text.replace(str(template.remote), str(obj.remote)).replace(
            template.remote.as_posix(), obj.remote.as_posix()
        )
        cfg_path.write_text(cfg_text, encoding="utf-8")
        return obj


def _git_run(cmd: list[str]) -> None:
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"{cmd} 失败：{res.stderr}"


def _configure(repo: Path) -> None:
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "t")


@pytest.fixture(scope="module")
def _git_env_template(tmp_path_factory: pytest.TempPathFactory) -> GitEnv:
    return GitEnv(tmp_path_factory.mktemp("update_source_git_template"))


@pytest.fixture()
def git_env(tmp_path: Path, _git_env_template: GitEnv) -> GitEnv:
    return GitEnv.from_template(_git_env_template, tmp_path)


# ---- 063.01 目标解析 ---------------------------------------------------------


def test_resolve_target_from_upstream(git_env: GitEnv) -> None:
    target = us.resolve_source_target(git_env.repo)
    assert target.remote == "origin"
    assert target.branch == "main"
    assert target.from_upstream is True
    assert target.head == _git(git_env.repo, "rev-parse", "HEAD").strip()


def test_resolve_target_no_upstream_requires_both(git_env: GitEnv) -> None:
    _git(git_env.repo, "branch", "--unset-upstream")
    with pytest.raises(us.SourceUpdateError, match="upstream") as ei:
        us.resolve_source_target(git_env.repo)
    assert ei.value.kind == "target_incomplete"
    with pytest.raises(us.SourceUpdateError) as ei2:
        us.resolve_source_target(git_env.repo, remote="origin")
    assert ei2.value.kind == "target_incomplete"
    with pytest.raises(us.SourceUpdateError) as ei3:
        us.resolve_source_target(git_env.repo, ref="main")
    assert ei3.value.kind == "target_incomplete"
    # 显式给全则正常（验收：不因缺 upstream 拒绝）
    target = us.resolve_source_target(git_env.repo, remote="origin", ref="main")
    assert target.remote == "origin" and target.branch == "main"


def test_resolve_target_rejects_sha_and_refs(git_env: GitEnv) -> None:
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    with pytest.raises(us.SourceUpdateError) as ei:
        us.resolve_source_target(git_env.repo, remote="origin", ref=head)
    assert ei.value.kind == "invalid_ref"
    with pytest.raises(us.SourceUpdateError) as ei2:
        us.resolve_source_target(git_env.repo, remote="origin", ref="refs/heads/main")
    assert ei2.value.kind == "invalid_ref"


def test_resolve_target_rejects_invalid_remote_name(git_env: GitEnv) -> None:
    """CHK-225 低危：--remote 含斜杠或前导 - 必须拒绝。

    旧条件 ``startswith("-") or "/" in remote and not remote`` 因 and 优先于
    or，斜杠检查对非空字符串恒为 False，``origin/main`` 会被当成合法远端名。
    """
    with pytest.raises(us.SourceUpdateError) as ei:
        us.resolve_source_target(git_env.repo, remote="origin/main", ref="main")
    assert ei.value.kind == "invalid_ref"
    with pytest.raises(us.SourceUpdateError) as ei2:
        us.resolve_source_target(git_env.repo, remote="-origin", ref="main")
    assert ei2.value.kind == "invalid_ref"


def test_resolve_target_not_git_repo(tmp_path: Path) -> None:
    with pytest.raises(us.SourceUpdateError) as ei:
        us.resolve_source_target(tmp_path)
    assert ei.value.kind == "not_a_git_repo"


def test_resolve_target_detached(git_env: GitEnv) -> None:
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    _git(git_env.repo, "checkout", "-q", "--detach", head)
    with pytest.raises(us.SourceUpdateError) as ei:
        us.resolve_source_target(git_env.repo)
    assert ei.value.kind == "detached"


# ---- 063.02 互斥锁 -----------------------------------------------------------


def test_repo_lock_rejects_non_git_dir(tmp_path: Path) -> None:
    """CHK-225：非 git 目录取 repo 锁应报错，且不得在用户目录创建 .git/。"""
    with pytest.raises(us.SourceUpdateError) as ei:
        us.acquire_repo_lock(tmp_path)
    assert ei.value.kind == "not_a_git_repo"
    assert not (tmp_path / ".git").exists()


def test_repo_lock_mutual_exclusion(git_env: GitEnv, tmp_path: Path) -> None:
    fd = us.acquire_repo_lock(git_env.repo, tmp_path)
    try:
        with pytest.raises(us.UpdateLockBusy) as ei:
            us.acquire_repo_lock(git_env.repo, tmp_path)
        assert ei.value.scope == "repo"
        assert ei.value.holder and ei.value.holder.get("pid") > 0
    finally:
        from local_webpage_access.file_lock import release_exclusive
        import os

        release_exclusive(fd)
        os.close(fd)


def test_update_locks_order_and_close(git_env: GitEnv, tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    locks = us.acquire_update_locks(git_env.repo, ws)
    try:
        assert locks.repo_fd >= 0 and locks.ws_fd >= 0
    finally:
        locks.close()
    # 关闭后可重新获取
    locks2 = us.acquire_update_locks(git_env.repo, ws)
    locks2.close()


# ---- 063.03 状态与九态关系 ------------------------------------------------------


def test_inspect_clean_equal(git_env: GitEnv) -> None:
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    status = us.inspect_repo(git_env.repo, head)
    assert status.relation == "equal"
    assert status.dirty_files == []
    assert status.detached is False


def test_inspect_dirty_only_tracked(git_env: GitEnv) -> None:
    (git_env.repo / "pyproject.toml").write_text("modified", encoding="utf-8")
    (git_env.repo / "untracked.txt").write_text("x", encoding="utf-8")
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    status = us.inspect_repo(git_env.repo, head)
    assert status.dirty is True
    assert "pyproject.toml" in status.dirty_files
    assert "untracked.txt" in status.untracked_files
    assert status.untracked_files not in status.dirty_files


def test_inspect_relations(git_env: GitEnv) -> None:
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    candidate = git_env.push_commit("a.txt", "1", "V0.7.10-Build1")
    # 本地退回旧提交构造 behind
    _git(git_env.repo, "reset", "-q", "--hard", head)
    status = us.inspect_repo(git_env.repo, candidate)
    assert status.relation == "behind"
    assert status.behind_by == 1
    # behind 基础上本地再提交 → diverged
    _commit(git_env.repo, "b.txt", "1", "local")
    status2 = us.inspect_repo(git_env.repo, candidate)
    assert status2.relation == "diverged"
    # 本地先对齐远端再提交 → ahead
    _git(git_env.repo, "reset", "-q", "--hard", candidate)
    _commit(git_env.repo, "c.txt", "1", "local-only")
    status3 = us.inspect_repo(git_env.repo, candidate)
    assert status3.relation == "ahead"


def test_inspect_shallow_unknown_not_diverged(tmp_path: Path) -> None:
    """shallow 历史不足 → unknown（history_insufficient），不冒充 diverged。

    现代 git 在 fetch 时会自动加深；这里用"已知是浅克隆 + 无法证明祖先关系
    的候选"构造判定输入：两个 --is-ancestor 都失败且 shallow=True → unknown。
    """
    env = GitEnv(tmp_path, clone_depth=1)
    assert us.inspect_repo(env.repo).shallow is True
    unknown_candidate = "e" * 40  # 本地不存在的对象 → 祖先关系不可证
    status = us.inspect_repo(env.repo, unknown_candidate)
    assert status.shallow is True
    assert status.relation == "unknown"


# ---- 063.05 fetch + --check ----------------------------------------------------


def test_fetch_candidate_fixed_oid(git_env: GitEnv) -> None:
    git_env.push_commit("a.txt", "1", "V0.7.10-Build1")
    git_env.push_commit("b.txt", "2", "V0.7.11-Build2")
    target = us.resolve_source_target(git_env.repo)
    oid = us.fetch_candidate(git_env.repo, target)
    expected = _git(git_env.repo, "rev-parse", "refs/remotes/origin/main").strip()
    assert oid == expected


def test_fetch_candidate_invalid_branch(git_env: GitEnv) -> None:
    target = us.resolve_source_target(git_env.repo, remote="origin", ref="no-such")
    with pytest.raises(us.SourceUpdateError) as ei:
        us.fetch_candidate(git_env.repo, target)
    assert ei.value.kind == "invalid_ref"


def test_git_env_forces_c_locale_and_no_terminal_prompt() -> None:
    """BUG-775：git 子进程环境固定 C locale 且禁终端提示——失败分类依赖英文
    stderr，本地化文案会把 invalid_ref 误判为 FetchError；无 TTY 场景认证
    失败不得挂起等待输入（BUG-554）。"""
    env = us._git_env()
    assert env["LC_ALL"] == "C"
    assert env["LANG"] == "C"
    assert env["LANGUAGE"] == "C"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_source_check_update_available(git_env: GitEnv) -> None:
    git_env.push_commit("a.txt", "1", "V0.7.10-Build100")
    git_env.push_commit("b.txt", "2", "V0.7.11-Build200")
    _commit(git_env.repo, "local.txt", "keep-uncommitted? no", "x")  # 推进 HEAD?
    # 上面 _commit 已推进本地 HEAD —— 为保持 behind 场景，重置回 origin/main 之前
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    report = us.run_source_check(git_env.repo)
    d = report.to_dict()
    assert d["status"] == "updateAvailable"
    assert d["relation"] == "behind"
    assert d["behindBy"] == 1
    assert d["behind"][0]["subject"] == "V0.7.11-Build200"
    assert d["target"]["version"] == "0.7.11"
    assert d["fresh"] is True
    assert d["schemaVersion"] == 1
    assert report.exit_code() == 0


def test_source_check_up_to_date(git_env: GitEnv) -> None:
    report = us.run_source_check(git_env.repo)
    assert report.status == "upToDate"
    assert report.relation == "equal"
    assert report.exit_code() == 0


def test_source_check_blocked_dirty(git_env: GitEnv) -> None:
    git_env.push_commit("a.txt", "1", "V0.7.10")
    (git_env.repo / "pyproject.toml").write_text("dirty", encoding="utf-8")
    report = us.run_source_check(git_env.repo)
    assert report.status == "blocked"
    kinds = [b["kind"] for b in report.blockers]
    assert "dirty" in kinds
    assert report.exit_code() == 0


def test_source_check_unavailable_bad_remote(git_env: GitEnv) -> None:
    _git(git_env.repo, "remote", "set-url", "origin", str(git_env.repo.parent / "missing.git"))
    report = us.run_source_check(git_env.repo)
    assert report.status == "unavailable"
    assert report.error and report.error["kind"] == "fetch_failed"
    assert report.exit_code() == 2


def test_source_check_invalid_params_exit1(tmp_path: Path) -> None:
    report = us.run_source_check(tmp_path)
    assert report.status == "blocked"
    assert report.error is not None
    assert report.exit_code() == 1


def test_behind_truncation_json_limit(git_env: GitEnv) -> None:
    original = _git(git_env.repo, "rev-parse", "HEAD").strip()
    for i in range(3):
        git_env.push_commit(f"f{i}.txt", "1", f"V0.7.9-Build{i}")
    _git(git_env.repo, "reset", "-q", "--hard", original)
    report = us.run_source_check(git_env.repo)
    assert report.status == "updateAvailable"
    assert report.behind_by == 3
    assert len(report.behind) == 3
    assert report.truncated is False


# ---- 063.06 固定 OID 快进 -------------------------------------------------------


def test_fast_forward_applies_candidate(git_env: GitEnv) -> None:
    candidate = git_env.push_commit("a.txt", "1", "V0.7.11-Build2888")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    target = us.resolve_source_target(git_env.repo)
    fetched = us.fetch_candidate(git_env.repo, target)
    assert fetched == candidate
    status = us.inspect_repo(git_env.repo, fetched)
    result = us.apply_fast_forward(git_env.repo, target, fetched, status)
    assert result.new_head == candidate
    assert result.descriptor.version == "0.7.11"
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == candidate


def test_fast_forward_rejects_dirty(git_env: GitEnv) -> None:
    candidate = git_env.push_commit("a.txt", "1", "V0.7.11")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    (git_env.repo / "pyproject.toml").write_text("dirty", encoding="utf-8")
    target = us.resolve_source_target(git_env.repo)
    status = us.inspect_repo(git_env.repo, candidate)
    with pytest.raises(us.SourceUpdateError) as ei:
        us.apply_fast_forward(git_env.repo, target, candidate, status)
    assert ei.value.kind == "dirty"
    # 工作树零改动（拒绝路径）
    assert "dirty" in (git_env.repo / "pyproject.toml").read_text()


def test_fast_forward_rejects_behind_plus_skip_pip(git_env: GitEnv) -> None:
    """behind + --skip-pip：快进前拒绝且工作树不变（§15.1.6）。"""
    candidate = git_env.push_commit("a.txt", "1", "V0.7.11")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    target = us.resolve_source_target(git_env.repo)
    status = us.inspect_repo(git_env.repo, candidate)
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()
    with pytest.raises(us.SourceUpdateError) as ei:
        us.apply_fast_forward(git_env.repo, target, candidate, status, skip_pip=True)
    assert ei.value.kind == "skip_pip_conflict"
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before


def test_fast_forward_equal_is_noop(git_env: GitEnv) -> None:
    target = us.resolve_source_target(git_env.repo)
    head = _git(git_env.repo, "rev-parse", "HEAD").strip()
    status = us.inspect_repo(git_env.repo, head)
    result = us.apply_fast_forward(git_env.repo, target, head, status)
    assert result.old_head == result.new_head == head


def test_fast_forward_untracked_collision_diagnosable(git_env: GitEnv) -> None:
    candidate = git_env.push_commit("new-file.txt", "remote", "V0.7.11")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    # 本地 untracked 同名文件与远端新增冲突（不阻断判定，由 ff 阶段拒绝）
    (git_env.repo / "new-file.txt").write_text("local-untracked", encoding="utf-8")
    target = us.resolve_source_target(git_env.repo)
    status = us.inspect_repo(git_env.repo, candidate)
    assert status.dirty is False  # untracked 不算脏
    with pytest.raises(us.SourceUpdateError) as ei:
        us.apply_fast_forward(git_env.repo, target, candidate, status)
    assert ei.value.kind == "ff_failed"
    assert (git_env.repo / "new-file.txt").read_text() == "local-untracked"


# ---- 063.07/08 bootstrap 编排与接力 ------------------------------------------------


def _make_workspace(tmp_path: Path) -> Path:
    from local_webpage_access.paths import Workspace

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "managerPort: 17801\n"
        "managerHost: 127.0.0.1\n"
        "managerEnabled: false\n"
        "portPool:\n"
        "  start: 21100\n"
        "  end: 21150\n"
        "staticGateway: builtin\n",
        encoding="utf-8",
    )
    return ws.root


def _flow_options(repo: Path, **kw) -> UpdateOptions:
    base = dict(
        dry_run=False,
        skip_pip=False,
        sync_skills=False,
        sync_templates=False,
        restart_manager=False,
        restart_daemon=False,
        restart_gateway=False,
        restart_instances=False,
        run_doctor=False,
        review_access=False,
        repo=str(repo),
        pull=True,
        remote=None,
        ref=None,
    )
    base.update(kw)
    return UpdateOptions(**base)


def test_flow_up_to_date_inline(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """已是最新：sourceUpdate skipped，Runtime 步骤照旧（HEAD 未变不接力）。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    calls = []
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: calls.append("pip") or "pip ok"
    )
    launched = []
    monkeypatch.setattr(
        update_flow,
        "_launch_continuation",
        lambda *a, **k: launched.append(1) or (None, "不应接力"),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "skipped"
    assert "已是最新" in src.message
    assert calls == ["pip"]
    assert launched == []  # 未改 HEAD 不接力


def test_flow_fetch_warning_degrades_offline(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """断网/代理失效：sourceUpdate warning，仍以本地代码完成全部步骤。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    monkeypatch.setattr(
        update_flow.us,
        "fetch_candidate",
        lambda repo, target, **kw: (_ for _ in ()).throw(us.FetchError("网络不可达")),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src.status == "warning"
    assert report.step("pip").status == "ok"
    assert not report.has_failures
    assert report.has_warnings
    # 不带语境的裸消息仍由流程补上「git fetch 失败」
    assert src.message.startswith("git fetch 失败（网络不可达）：不改工作树")


#: eval16 现场的 git stderr（BUG-1059）：多段说明以无前缀句子收尾，旧实现取最后一行只剩它。
_GIT_FETCH_STDERR = (
    "fatal: '/srv/git/lwa.git' does not appear to be a git repository\n"
    "fatal: Could not read from remote repository.\n"
    "\n"
    "Please make sure you have the correct access rights\n"
    "and the repository exists.\n"
)


def test_fetch_candidate_reports_primary_git_error_line(monkeypatch) -> None:
    """fetch 失败消息取首个 ``fatal:`` 行（主因），不再丢成「…and the repository exists.」。"""
    target = us.SourceTarget(
        repo=Path("."), remote="origin", branch="main", from_upstream=False, head="0" * 40
    )

    class _Failed:
        returncode = 128
        stdout = ""
        stderr = _GIT_FETCH_STDERR

    monkeypatch.setattr(us.subprocess, "run", lambda *a, **k: _Failed())

    with pytest.raises(us.FetchError) as excinfo:
        us.fetch_candidate(Path("."), target)

    assert excinfo.value.message == (
        "git fetch 失败：fatal: '/srv/git/lwa.git' does not appear to be a git repository"
    )
    assert excinfo.value.stderr == _GIT_FETCH_STDERR.strip()  # 完整 stderr 仍随异常保留


def test_fetch_candidate_without_fatal_line_falls_back_to_last_line(monkeypatch) -> None:
    target = us.SourceTarget(
        repo=Path("."), remote="origin", branch="main", from_upstream=False, head="0" * 40
    )

    class _Failed:
        returncode = 1
        stdout = ""
        stderr = "remote: something went wrong\nremote: access denied\n"

    monkeypatch.setattr(us.subprocess, "run", lambda *a, **k: _Failed())

    with pytest.raises(us.FetchError) as excinfo:
        us.fetch_candidate(Path("."), target)

    assert excinfo.value.message == "git fetch 失败：remote: access denied"


def test_flow_fetch_warning_has_single_prefix_and_primary_cause(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """流程层不再把已带「git fetch 失败」的消息再包一层，主因留在 warning 里。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    message = "git fetch 失败：fatal: '/srv/git/lwa.git' does not appear to be a git repository"
    monkeypatch.setattr(
        update_flow.us,
        "fetch_candidate",
        lambda repo, target, **kw: (_ for _ in ()).throw(us.FetchError(message)),
    )

    report = run_update_flow(ws_root, _flow_options(git_env.repo))

    src = report.step("sourceUpdate")
    assert src.status == "warning"
    assert src.message.count("git fetch 失败") == 1
    assert src.message.startswith(message + "：不改工作树")
    assert "and the repository exists" not in src.message


def test_flow_dirty_rejected_blocks_install_and_runtime(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """M25/D3：tracked 脏拒绝快进后必须在安装/重启前失败返回。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.11")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")  # 构造 behind
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()
    # tracked 修改（勿弄脏 pyproject.toml——locate_repo 依赖其 TOML 可解析）
    (git_env.repo / "README.md").write_text("dirty", encoding="utf-8")
    calls: list[str] = []
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: calls.append("pip") or "pip ok"
    )
    monkeypatch.setattr(
        update_flow,
        "_run_runtime_phase",
        lambda *a, **k: calls.append("runtime") or pytest.fail("不应执行 Runtime 阶段"),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src.status == "failed"
    assert src.extra.get("errorKind") == "dirty"
    assert report.has_failures
    assert calls == []
    assert report.step("pip") is None
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before
    assert (git_env.repo / "README.md").read_text(encoding="utf-8") == "dirty"


def test_flow_skip_pip_conflict_before_ff(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """behind + --skip-pip：快进前拒绝、工作树不变。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.11")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: pytest.fail("不应执行 pip"))
    report = run_update_flow(ws_root, _flow_options(git_env.repo, skip_pip=True))
    src = report.step("sourceUpdate")
    assert src.status == "failed"
    assert src.extra.get("errorKind") == "skip_pip_conflict"
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before
    assert report.step("pip").status == "skipped"


def test_flow_head_changed_launches_continuation(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """HEAD 变化：pip 后必须交新解释器接力；旧进程不跑 Runtime 后半段。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    candidate = git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")

    runtime_called = []
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")

    def fake_runtime_phase(ws, config, registry, options, report):
        runtime_called.append("parent")
        report.steps.append(StepResult("syncSkills", "ok", "parent ran (BAD)"))

    monkeypatch.setattr(update_flow, "_run_runtime_phase", fake_runtime_phase)

    captured: dict = {}

    def fake_launch(ws, options, locks, *, old_head, new_head, timeout):
        captured.update(old_head=old_head, new_head=new_head)
        child = UpdateReport(
            workspace=str(ws.root),
            repo=None,
            version_before="0.7.11",
            version_after="0.7.12",
            steps=[StepResult("syncSkills", "ok", "child ran (GOOD)")],
        )
        return child, None

    monkeypatch.setattr(update_flow, "_launch_continuation", fake_launch)
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    assert runtime_called == []  # 旧进程绝不执行 Runtime 后半段
    assert captured.get("new_head") == candidate
    assert report.step("sourceUpdate").status == "ok"
    assert report.step("pip").status == "ok"
    assert any("child ran" in s.message for s in report.steps)
    assert report.version_after == "0.7.12"


def test_flow_pip_failure_after_ff_blocks_continuation(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """快进后 pip 失败：阻断 continuation，附恢复链。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: (_ for _ in ()).throw(RuntimeError("pip boom"))
    )
    launched = []
    monkeypatch.setattr(
        update_flow,
        "_launch_continuation",
        lambda *a, **k: launched.append(1) or (None, "不应接力"),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    cont = report.step("continuation")
    assert cont is not None and cont.status == "failed"
    assert "git reset --keep" in cont.message
    assert launched == []


def test_flow_no_pull_keeps_old_semantics(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """--no-pull：步骤集合/语义与旧基线兼容，不联网。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    fetches = []
    real_fetch = update_flow.us.fetch_candidate

    def spy(repo, target, **kw):
        fetches.append(1)
        return real_fetch(repo, target, **kw)

    monkeypatch.setattr(update_flow.us, "fetch_candidate", spy)
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    from local_webpage_access import updater as updater_mod

    monkeypatch.setattr(updater_mod, "run_pip_install", lambda repo: "pip ok")
    report = run_update_flow(ws_root, _flow_options(git_env.repo, pull=False))
    assert report.step("sourceUpdate").status == "skipped"
    assert fetches == []
    assert report.step("pip").status == "ok"


def test_flow_dry_run_zero_write(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """dry-run：不联网、不 fetch、不取锁、零写入，标记 fresh=false。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")  # 刷新 tracking ref 后不 reset
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()

    fetches = []
    monkeypatch.setattr(update_flow.us, "fetch_candidate", lambda *a, **k: fetches.append(1) or "")
    locks_taken = []
    monkeypatch.setattr(
        update_flow.us,
        "acquire_update_locks",
        lambda repo, ws: locks_taken.append(1) or us.UpdateLocks(-1, Path("/x"), -1, Path("/y")),
    )
    # BUG-530：dry-run 零写入——不创建/迁移 registry SQLite
    db_path = Workspace(ws_root).db_path
    assert not db_path.exists()
    report = run_update_flow(ws_root, _flow_options(git_env.repo, dry_run=True))
    assert fetches == [] and locks_taken == []
    src = report.step("sourceUpdate")
    assert src.status == "skipped"
    assert src.extra.get("fresh") is False
    assert not db_path.exists(), "dry-run 不得创建 registry DB"
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before


def test_flow_dry_run_missing_tracking_ref(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """dry-run 缺缓存 ref：sourceUpdate=skipped + reason=tracking_ref_missing，退出 0。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    # 显式 --remote/--ref + 删除远端跟踪 ref（@{upstream} 解析依赖该 ref，故用显式目标）
    _git(git_env.repo, "update-ref", "-d", "refs/remotes/origin/main")
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    report = run_update_flow(
        ws_root, _flow_options(git_env.repo, dry_run=True, remote="origin", ref="main")
    )
    src = report.step("sourceUpdate")
    assert src.status == "skipped"
    assert src.extra.get("reason") == "tracking_ref_missing"
    assert src.extra.get("fresh") is False
    assert not report.has_failures


def test_flow_lock_busy_fail_fast(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """双 update 竞争：后者 fail-fast，不触碰 pip/进程/registry。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    locks = us.acquire_update_locks(git_env.repo, ws_root)
    try:
        # 双层 mock：新编排层与 updater 内联层都不得执行 pip（CHK-223 加强）
        monkeypatch.setattr(
            update_flow, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        from local_webpage_access import updater as updater_mod

        monkeypatch.setattr(
            updater_mod, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        report = run_update_flow(ws_root, _flow_options(git_env.repo))
        src = report.step("sourceUpdate")
        assert src.status == "failed"
        assert "锁" in src.message
        # BUG-529：锁忙后不得进入 Runtime 后半段（无 pip/重启/同步步骤）
        runtime_steps = [s.name for s in report.steps if s.name not in ("sourceUpdate",)]
        assert runtime_steps == []
    finally:
        locks.close()


def test_flow_non_git_install_skips_source(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """非 git 安装：skipped + 迁移指引，不自动 clone。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").write_text(
        "[project]\nname='local-webpage-access'\n", encoding="utf-8"
    )
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    from local_webpage_access import updater as updater_mod

    monkeypatch.setattr(updater_mod, "run_pip_install", lambda repo: "pip ok")
    report = run_update_flow(ws_root, _flow_options(plain))
    src = report.step("sourceUpdate")
    assert src.status == "skipped"
    assert "clone" in src.message
    assert report.step("pip").status == "ok"


# ---- issue #27：venv 缺 pip 的恢复链死循环修复 ------------------------------------


def test_run_pip_install_raises_pip_missing_before_install(monkeypatch, tmp_path) -> None:
    """预探测发现 No module named pip：直接抛 PipMissingError，不执行 pip install。"""
    from local_webpage_access import updater as upd

    monkeypatch.setattr(
        upd, "_pip_probe", lambda exe: (False, "/x/.venv/bin/python3: No module named pip")
    )
    monkeypatch.setattr(
        upd.subprocess,
        "run",
        lambda *a, **k: pytest.fail("pip 缺失时应直接抛错，不得执行 pip install"),
    )
    with pytest.raises(upd.PipMissingError, match="ensurepip"):
        upd.run_pip_install(tmp_path)


def test_run_pip_install_classifies_missing_pip_from_install_output(
    monkeypatch, tmp_path
) -> None:
    """探测通过但安装输出带 No module named pip（探测与安装之间被删）：同样归类。"""

    class FakeCompleted:
        returncode = 1
        stdout = ""
        stderr = "/x/.venv/bin/python3: No module named pip"

    from local_webpage_access import updater as upd

    monkeypatch.setattr(upd, "_pip_probe", lambda exe: (True, "pip 25.0 from ..."))
    monkeypatch.setattr(upd.subprocess, "run", lambda *a, **k: FakeCompleted())
    with pytest.raises(upd.PipMissingError, match="ensurepip"):
        upd.run_pip_install(tmp_path)


def test_run_pip_install_generic_failure_stays_runtime_error(monkeypatch, tmp_path) -> None:
    """普通 pip 失败（网络等）：维持 RuntimeError，不误判为 pip 缺失。"""

    class FakeCompleted:
        returncode = 1
        stdout = ""
        stderr = "ERROR: Could not find a version..."

    from local_webpage_access import updater as upd

    monkeypatch.setattr(upd, "_pip_probe", lambda exe: (True, "pip 25.0 from ..."))
    monkeypatch.setattr(upd.subprocess, "run", lambda *a, **k: FakeCompleted())
    with pytest.raises(RuntimeError) as ei:
        upd.run_pip_install(tmp_path)
    assert not isinstance(ei.value, upd.PipMissingError)


def test_recovery_hint_pip_missing_targets_ensurepip() -> None:
    """issue #27：pip 缺失的恢复链以 ensurepip 打头，移除依赖 pip 的死循环指引。"""
    hint = us.recovery_hint(
        "abc123def456", pip_missing=True, python_executable="/opt/ws/.venv/bin/python3"
    )
    assert "ensurepip --upgrade" in hint
    assert "/opt/ws/.venv/bin/python3" in hint
    assert "git reset --keep" in hint  # 回退代码仍可用，仅降级
    assert "（或 pip install -e .）" not in hint  # 死循环指引必须移除


def test_recovery_hint_pip_missing_installs_editable_before_lwa_cli(
    tmp_path: Path,
) -> None:
    """BUG-624：快进后新源码可能新增 CLI 启动期依赖，恢复不得先跑 lwa。

    场景：预检成功、源码已快进、随后 pip 模块消失。ensurepip 之后若立刻
    ``lwa update``，新代码可能在进入 update 命令前因缺依赖崩溃。恢复链必须
    先用同一解释器对明确仓库路径做 ``pip install -e``，再跑 ``lwa update``。
    """
    repo = tmp_path / "checkout"
    repo.mkdir()
    py = "/opt/ws/.venv/bin/python3"
    hint = us.recovery_hint(
        "abc123def456",
        pip_missing=True,
        python_executable=py,
        repo_path=repo,
    )
    quoted_py = shlex.quote(py)
    quoted_repo = shlex.quote(str(repo))
    assert f"{quoted_py} -m ensurepip --upgrade" in hint
    assert f"{quoted_py} -m pip install -e {quoted_repo}" in hint
    assert hint.index("ensurepip") < hint.index("pip install -e") < hint.index("lwa update")
    assert "② 重跑 `lwa update`" not in hint


def test_recovery_hint_generic_chain_unchanged() -> None:
    hint = us.recovery_hint("abc123def456")
    assert "重跑 `lwa update`（或 pip install -e .）" in hint
    assert "ensurepip" not in hint


def test_flow_pip_preflight_blocks_before_ff(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """issue #27：venv 缺 pip 时预检阻断——不 fetch、不快进、工作树零变更。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()

    fetches = []
    monkeypatch.setattr(update_flow.us, "fetch_candidate", lambda *a, **k: fetches.append(1))
    monkeypatch.setattr(
        update_flow,
        "pip_missing_preflight",
        lambda: "当前解释器缺少 pip 模块（No module named pip）。"
        "先恢复 pip：/x/.venv/bin/python3 -m ensurepip --upgrade，再重跑 lwa update。",
    )
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: pytest.fail("预检未过不得执行 pip")
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "skipped"
    assert "预检" in src.message
    pip_step = report.step("pip")
    assert pip_step is not None and pip_step.status == "failed"
    assert "ensurepip" in pip_step.message
    assert fetches == []  # 预检先于 fetch
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before  # 未快进
    assert report.step("continuation") is None
    assert report.has_failures


def test_flow_pip_missing_after_ff_targets_ensurepip_chain(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """快进后 pip 因模块缺失失败（预检后的竞态窗口）：恢复链走 ensurepip 版。"""
    from local_webpage_access import update_flow
    from local_webpage_access.updater import PipMissingError

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")

    def raise_missing(repo):
        raise PipMissingError("当前解释器缺少 pip 模块（No module named pip）。")

    monkeypatch.setattr(update_flow, "run_pip_install", raise_missing)
    launched = []
    monkeypatch.setattr(
        update_flow,
        "_launch_continuation",
        lambda *a, **k: launched.append(1) or (None, "不应接力"),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    cont = report.step("continuation")
    assert cont is not None and cont.status == "failed"
    assert "ensurepip --upgrade" in cont.message
    assert f"-m pip install -e {shlex.quote(str(git_env.repo))}" in cont.message
    assert cont.message.index("ensurepip") < cont.message.index("pip install -e")
    assert cont.message.index("pip install -e") < cont.message.index("lwa update")
    assert "（或 pip install -e .）" not in cont.message
    assert launched == []


def test_flow_dry_run_flags_pip_missing_risk(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """issue #27（可选增强）：dry-run 计划标注 pip 缺失风险（warning）。"""
    from local_webpage_access import updater as updater_mod

    ws_root = _make_workspace(tmp_path)
    monkeypatch.setattr(
        updater_mod,
        "pip_missing_preflight",
        lambda: "当前解释器缺少 pip 模块（No module named pip）。"
        "先恢复 pip：ensurepip --upgrade，再重跑 lwa update。",
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo, dry_run=True))
    pip_step = report.step("pip")
    assert pip_step is not None and pip_step.status == "warning"
    assert "ensurepip" in pip_step.message
    assert not report.has_failures  # warning 不改 dry-run 退出码语义


# ---- 063.08 continuation 拒绝路径（真实子进程） ------------------------------------


def test_continuation_refuses_without_env_marker(tmp_path: Path) -> None:
    """缺协议/环境标记：在任何 Runtime 写入前拒绝（exit 3）。"""
    import os
    import sys

    payload = {
        "schemaVersion": 1,
        "oldHead": "0" * 40,
        "newHead": "1" * 40,
        "workspace": str(tmp_path),
        "options": {},
        "repoLockFd": 0,
        "workspaceLockFd": 1,
    }
    env = {k: v for k, v in os.environ.items() if k != "LWA_UPDATE_CONTINUATION"}
    res = subprocess.run(
        [sys.executable, "-m", "local_webpage_access.update_continuation"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 3
    assert "refused" in (res.stderr or "")


def test_continuation_refuses_bad_schema(tmp_path: Path) -> None:
    import os
    import sys

    payload = {"schemaVersion": 999, "workspace": str(tmp_path)}
    env = {**os.environ, "LWA_UPDATE_CONTINUATION": "1"}
    res = subprocess.run(
        [sys.executable, "-m", "local_webpage_access.update_continuation"],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert res.returncode == 3


# ---- 063.10 CLI check / 互斥 ----------------------------------------------------


def test_cli_check_and_dry_run_mutually_exclusive() -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    result = CliRunner().invoke(app, ["update", "--check", "--dry-run"])
    assert result.exit_code == 2
    assert "互斥" in result.output


def test_cli_check_without_workspace(git_env: GitEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """--check：无 workspace 可用（不 require_workspace），不改工作树。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    monkeypatch.setattr("local_webpage_access.paths.locate_workspace_root", lambda: None)
    git_env.push_commit("a.txt", "1", "V0.7.12-Build3000")
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    head_before = _git(git_env.repo, "rev-parse", "HEAD").strip()
    result = CliRunner().invoke(app, ["update", "--check", "--json", "--repo", str(git_env.repo)])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["status"] == "updateAvailable"
    assert payload["target"]["version"] == "0.7.12"
    # 不改工作树
    assert _git(git_env.repo, "rev-parse", "HEAD").strip() == head_before


def test_cli_check_unavailable_exit2(git_env: GitEnv) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    _git(git_env.repo, "remote", "set-url", "origin", str(git_env.repo.parent / "missing.git"))
    result = CliRunner().invoke(app, ["update", "--check", "--repo", str(git_env.repo)])
    assert result.exit_code == 2


def test_cli_check_human_output(git_env: GitEnv) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    result = CliRunner().invoke(app, ["update", "--check", "--repo", str(git_env.repo)])
    assert result.exit_code == 0
    assert "已是最新" in result.output


def test_cli_check_json_lock_busy_is_json(git_env: GitEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    """CHK-225 低危：--check --json 锁忙时 stdout 仍须是 JSON，不能只有 secho 文本。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    def busy(_repo, *_a, **_k):
        raise us.UpdateLockBusy("repo", {"pid": 4242, "argv": ["lwa", "update"]})

    monkeypatch.setattr(us, "acquire_repo_lock", busy)
    result = CliRunner().invoke(app, ["update", "--check", "--json", "--repo", str(git_env.repo)])
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout or result.output)
    assert payload["status"] == "blocked"
    assert payload["schemaVersion"] == us.SCHEMA_VERSION
    assert payload["error"]["kind"] == "lock_busy"
    assert payload["error"]["scope"] == "repo"
    assert payload["error"]["holder"]["pid"] == 4242


def test_launch_continuation_parses_report_on_failure_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-531：Runtime 步骤失败时 continuation exit 1 但打印完整 JSON，
    父进程必须解析并返回子报告，而非退化为纯退出码错误丢失失败细节。"""
    from local_webpage_access import update_flow

    ws_root = tmp_path / "ws"
    ws_root.mkdir()
    new_head = "f" * 40
    child = UpdateReport(
        workspace=str(ws_root),
        repo=None,
        version_before="0.8.0",
        version_after="0.8.0",
    )
    child.steps.append(StepResult("migrateConfig", "failed", "schema 迁移失败"))
    ack = {
        "schemaVersion": update_flow.HANDOFF_SCHEMA_VERSION,
        "ok": False,
        "codeHead": new_head,
        "report": child.to_dict(),
    }

    class _FakeProc:
        returncode = 1

        def communicate(self, input=None, timeout=None):  # noqa: A002
            return json.dumps(ack, ensure_ascii=False), ""

        def kill(self) -> None:
            return None

    monkeypatch.setattr(update_flow.subprocess, "Popen", lambda *a, **k: _FakeProc())

    locks = us.UpdateLocks(-1, tmp_path, -1, ws_root)
    options = UpdateOptions()
    report, error = update_flow._launch_continuation(
        Workspace(ws_root),
        options,
        locks,
        old_head="0" * 40,
        new_head=new_head,
        timeout=30,
    )
    assert error is None
    assert report is not None
    step = report.step("migrateConfig")
    assert step is not None and step.status == "failed"


def test_launch_continuation_crash_without_json_keeps_exit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-531：continuation 真崩溃（无可解析 JSON）仍报退出码错误。"""
    from local_webpage_access import update_flow

    ws_root = tmp_path / "ws"
    ws_root.mkdir()

    class _FakeProc:
        returncode = 2

        def communicate(self, input=None, timeout=None):  # noqa: A002
            return "Traceback (most recent call last):\nboom\n", ""

        def kill(self) -> None:
            return None

    monkeypatch.setattr(update_flow.subprocess, "Popen", lambda *a, **k: _FakeProc())

    locks = us.UpdateLocks(-1, tmp_path, -1, ws_root)
    report, error = update_flow._launch_continuation(
        Workspace(ws_root),
        UpdateOptions(),
        locks,
        old_head="0" * 40,
        new_head="f" * 40,
        timeout=30,
    )
    assert report is None
    assert error is not None and "退出码 2" in error


# ---- BUG-536：behindBy 截断保留真实总数 ----------------------------------------


def test_source_check_behind_by_keeps_true_total(git_env: GitEnv, monkeypatch) -> None:
    """落后数超过 JSON 上限时 behindBy 仍为真实总数，列表截断 + truncated 标记。

    用 monkeypatch 缩小 BEHIND_JSON_LIMIT（等价于制造 >100 个落后提交），
    避免测试里造 101 个真实提交拖慢套件。
    """
    original = _git(git_env.repo, "rev-parse", "HEAD").strip()
    for i in range(5):
        git_env.push_commit(f"t{i}.txt", "1", f"V0.7.9-Build{i}")
    _git(git_env.repo, "reset", "-q", "--hard", original)
    monkeypatch.setattr(us, "BEHIND_JSON_LIMIT", 3)

    report = us.run_source_check(git_env.repo)
    d = report.to_dict()
    assert d["behindBy"] == 5  # rev-list 真实总数，不是截断条数
    assert len(d["behind"]) == 3
    assert d["truncated"] is True


# ---- BUG-529 残留：--no-pull / 非 git 路径也须持 workspace 锁 --------------------


def test_flow_no_pull_lock_busy_fail_fast(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """--no-pull 与持锁 update 并发 → fail-fast，不得 pip/重启（§15.1.9）。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    locks = us.acquire_workspace_only_lock(ws_root)
    try:
        monkeypatch.setattr(
            update_flow, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        from local_webpage_access import updater as updater_mod

        monkeypatch.setattr(
            updater_mod, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        report = run_update_flow(ws_root, _flow_options(git_env.repo, pull=False))
        src = report.step("sourceUpdate")
        assert src.status == "failed"
        assert "锁" in src.message
        assert [s.name for s in report.steps] == ["sourceUpdate"]
    finally:
        locks.close()


def test_flow_non_git_lock_busy_fail_fast(git_env: GitEnv, tmp_path, monkeypatch) -> None:
    """非 git 安装路径同样取 workspace 锁；忙时 fail-fast 不做 Runtime 变更。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").write_text(
        "[project]\nname='local-webpage-access'\n", encoding="utf-8"
    )
    locks = us.acquire_workspace_only_lock(ws_root)
    try:
        monkeypatch.setattr(
            update_flow, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        from local_webpage_access import updater as updater_mod

        monkeypatch.setattr(
            updater_mod, "run_pip_install", lambda repo: pytest.fail("锁忙时不得执行 pip")
        )
        report = run_update_flow(ws_root, _flow_options(plain))
        src = report.step("sourceUpdate")
        assert src.status == "failed"
        assert "workspace" in src.message or "锁" in src.message
        assert [s.name for s in report.steps] == ["sourceUpdate"]
    finally:
        locks.close()


def test_flow_no_pull_acquires_and_releases_workspace_lock(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """锁空闲时 --no-pull 正常执行并**在结束时释放**（后续可再取）。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: "pip ok")
    from local_webpage_access import updater as updater_mod

    monkeypatch.setattr(updater_mod, "run_pip_install", lambda repo: "pip ok")
    report = run_update_flow(ws_root, _flow_options(git_env.repo, pull=False))
    assert report.step("sourceUpdate").status == "skipped"
    assert report.step("pip").status == "ok"
    # 结束后锁已释放：可再次获取
    again = us.acquire_workspace_only_lock(ws_root)
    again.close()


# ---- CHK-225 中⑦：--check 不得污染非 git 树 ------------------------------------


def test_acquire_repo_lock_rejects_non_git_tree_without_mkdir(tmp_path: Path) -> None:
    """非 git 树取 repo 锁：结构化拒绝且**不得创建** .git/ 空目录。"""
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "pyproject.toml").write_text(
        "[project]\nname='local-webpage-access'\n", encoding="utf-8"
    )
    with pytest.raises(us.SourceUpdateError) as ei:
        us.acquire_repo_lock(plain)
    assert ei.value.kind == "not_a_git_repo"
    assert not (plain / ".git").exists(), "不得创建 .git/ 污染非 git 安装树"


# ---- merged from test_imp062_version_freshness.py ----

@pytest.fixture(autouse=True)
def _allow_version_check_in_tests(monkeypatch):
    """绕过 pytest 门禁（本文件全部用例均用替身，不触网）。"""
    monkeypatch.setenv("LWA_ALLOW_VERSION_CHECK", "1")


@pytest.fixture()
def ws(tmp_path: Path) -> Workspace:
    w = Workspace(tmp_path / "ws")
    w.ensure_workspace_dirs()
    return w


@pytest.fixture()
def cfg() -> Config:
    from local_webpage_access.config import PortPool

    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))


def _write_cache(ws: Workspace, payload: dict) -> None:
    path = ws.run / "version-check.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _minutes_ago(minutes: int) -> str:
    return (
        datetime.now().astimezone() - timedelta(minutes=minutes)
    ).isoformat(timespec="seconds")


class _Report:
    """SourceCheckReport 替身（to_dict 契约子集）。"""

    def __init__(self, status: str, *, behind_by: int = 0, ahead_by: int = 0,
                 relation: str = "", target: dict | None = None,
                 error: dict | None = None, blockers: list | None = None) -> None:
        self.status = status
        self.behind_by = behind_by
        self.ahead_by = ahead_by
        self.relation = relation
        self.blockers = blockers or []
        self._target = target
        self._error = error

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "checkedAt": "2026-08-31T12:00:00+08:00",
            "relation": self.relation,
            "aheadBy": self.ahead_by,
            "behindBy": self.behind_by,
            "target": self._target,
            "error": self._error,
            "blockers": self.blockers,
        }


def test_non_git_install_skips(ws, monkeypatch) -> None:
    """非 git 克隆安装（locate_repo 无果）→ SKIP。"""
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: None)
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "源码根" in result.message


def test_editable_source_without_git_skips_without_creating_metadata(ws, monkeypatch) -> None:
    """源码复制安装仍可定位项目，但不能让取 Git 锁中断整份诊断。"""
    repo = ws.root / "copied-source"
    repo.mkdir()
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: repo)

    result = check_version_freshness(ws)

    assert result.status == "skip"
    assert "git" in result.message.lower()
    assert not (repo / ".git").exists()
    assert not (ws.run / "version-check.json").exists()


def test_version_lock_permission_denied_is_skip(ws, monkeypatch) -> None:
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: ws.root)

    def denied(*args, **kwargs):
        raise PermissionError("read-only source")

    monkeypatch.setattr(us, "acquire_repo_lock", denied)
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "read-only source" in result.message


def test_update_available_warns_and_suggests_update(ws, monkeypatch) -> None:
    """落后 → WARN + `lwa update` 建议；结论写缓存。"""
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    captured: dict = {}

    class _Locks:
        def acquire(self, repo, workspace=None):
            captured["locked"] = True
            return 99

    monkeypatch.setattr(us, "acquire_repo_lock", _Locks().acquire)
    monkeypatch.setattr(
        us,
        "run_source_check",
        lambda repo, **kw: _Report(
            "updateAvailable",
            behind_by=2,
            target={"version": "V0.8.9-test", "branch": "main"},
        ),
    )

    result = check_version_freshness(ws)
    assert result.status == "warn"
    assert "落后 2 个提交" in result.message
    assert "V0.8.9-test" in result.message
    assert "lwa update" in (result.suggestion or "")
    assert captured.get("locked") is True  # 复用 repo 锁语义
    # 缓存已写
    cached = json.loads((ws.run / "version-check.json").read_text(encoding="utf-8"))
    assert cached["status"] == "updateAvailable"
    assert cached["behindBy"] == 2


def test_up_to_date_ok(ws, monkeypatch) -> None:
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(us, "run_source_check", lambda repo, **kw: _Report("upToDate"))

    result = check_version_freshness(ws)
    assert result.status == "ok"


def test_unavailable_is_skip_not_fail(ws, monkeypatch) -> None:
    """网络失败 → SKIP（不产生 doctor FAIL），且结论入缓存。"""
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(
        us,
        "run_source_check",
        lambda repo, **kw: _Report(
            "unavailable",
            error={"kind": "fetch_failed", "message": "connection timeout"},
        ),
    )

    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "不可达" in result.message
    assert "version-check.json" in (result.suggestion or ""), (
        "issue #41：SKIP 文案须附删缓存自助路径"
    )
    cached = json.loads((ws.run / "version-check.json").read_text(encoding="utf-8"))
    assert cached["status"] == "unavailable"


def test_unavailable_cache_hit_uses_short_ttl(ws, monkeypatch) -> None:
    """issue #41 问题①：10 分钟前的 unavailable 缓存仍命中（30 分钟短 TTL）。"""
    import local_webpage_access.update_source as us

    _write_cache(
        ws,
        {
            "status": "unavailable",
            "checkedAt": _minutes_ago(10),
            "behindBy": 0,
            "error": {"kind": "fetch_failed", "message": "connection timeout"},
        },
    )
    called: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.updater.locate_repo",
        lambda: called.append("locate") or Path("/repo"),
    )
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: called.append("lock") or 1)

    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "30 分钟" in result.message, "文案须说明短 TTL 会自动重试"
    assert "version-check.json" in (result.suggestion or "")
    assert called == [], "短 TTL 内同样不触网"


def test_unavailable_cache_expires_after_30min(ws, monkeypatch) -> None:
    """issue #41 问题①：31 分钟前的 unavailable 缓存已过期，重新探测。

    实战现场：一次 60s fetch 超时被 24h TTL 放大成整天 SKIP，网络恢复后
    doctor 反而最不可用。
    """
    import local_webpage_access.update_source as us

    _write_cache(
        ws,
        {
            "status": "unavailable",
            "checkedAt": _minutes_ago(31),
            "behindBy": 0,
            "error": {"kind": "fetch_failed", "message": "connection timeout"},
        },
    )
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(us, "run_source_check", lambda repo, **kw: _Report("upToDate"))

    result = check_version_freshness(ws)
    assert result.status == "ok", "网络恢复后下一次 doctor 应自动重试并得出真实结论"


def test_blocked_without_target_stays_single_reason(ws, monkeypatch) -> None:
    """issue #41：blocked 但探测未完成（无 target/relation，如 resolve 失败）→ 单句阻断。"""
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(
        us,
        "run_source_check",
        lambda repo, **kw: _Report(
            "blocked", error={"kind": "dirty", "message": "tracked 文件有本地修改"}
        ),
    )
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "本地修改" in result.message
    assert "版本关系：" not in result.message, "无版本数据时不得编造关系"


def test_blocked_reports_relation_and_prerequisite(ws, monkeypatch) -> None:
    """issue #41 问题②：dirty 是常态，blocked 时已算出的版本关系不得被吞掉。

    实战现场：ledger（task-list.md）日常未提交 → blocked，但 behindBy 已是 0。
    """
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(
        us,
        "run_source_check",
        lambda repo, **kw: _Report(
            "blocked",
            relation="equal",
            behind_by=0,
            target={"version": "V0.8.18-test", "head": "8540700deadbeef"},
            blockers=[
                {
                    "kind": "dirty",
                    "message": "tracked 文件有本地修改（1 个）",
                    "action": "git commit / git stash 后重试",
                }
            ],
        ),
    )
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "已是最新" in result.message, "behind 0 的版本关系要如实报告"
    assert "本地修改" in result.message, "快进前提（blocker）同样在场"
    assert "不宜快进" in result.message
    # 缓存补充 relation / blockerMessage，命中缓存后双报告仍可用
    cached = json.loads((ws.run / "version-check.json").read_text(encoding="utf-8"))
    assert cached["relation"] == "equal"
    assert cached["blockerMessage"] == "tracked 文件有本地修改（1 个）"


def test_blocked_cache_hit_keeps_dual_report(ws) -> None:
    """issue #41：缓存命中的 blocked 同样双报告（老缓存缺 relation 时按 behindBy 推断）。"""
    _write_cache(
        ws,
        {
            "status": "blocked",
            "checkedAt": _minutes_ago(5),
            "behindBy": 3,
            "target": {"version": "V0.9.0-test", "head": "abc123"},
            "blockerMessage": "HEAD 处于 detached 状态",
            "error": None,
        },
    )
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "落后远端 3 个提交" in result.message
    assert "detached" in result.message


def test_lock_busy_skips(ws, monkeypatch) -> None:
    import local_webpage_access.update_source as us

    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))

    def busy(repo, workspace=None):
        raise us.UpdateLockBusy("repo", "holder")

    monkeypatch.setattr(us, "acquire_repo_lock", busy)
    result = check_version_freshness(ws)
    assert result.status == "skip"
    assert "更新锁被占用" in result.message


def test_cache_hit_avoids_network(ws, monkeypatch) -> None:
    """24h 内缓存命中 → 不定位 repo、不取锁、不 fetch。"""
    import local_webpage_access.update_source as us
    from local_webpage_access.logging import now_iso

    _write_cache(
        ws,
        {
            "status": "updateAvailable",
            "checkedAt": now_iso(),
            "behindBy": 7,
            "target": {"version": "V0.9.0-test"},
            "error": None,
        },
    )
    called: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.updater.locate_repo",
        lambda: called.append("locate") or Path("/repo"),
    )
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: called.append("lock") or 1)
    monkeypatch.setattr(
        us, "run_source_check", lambda repo, **kw: called.append("fetch") or _Report("upToDate")
    )

    result = check_version_freshness(ws)
    assert result.status == "warn"
    assert "落后 7 个提交" in result.message
    assert "缓存" in result.message
    assert called == []  # 零网络/零锁


def test_stale_cache_expired_rechecks(ws, monkeypatch) -> None:
    """缓存超过 24h → 重新探测。"""
    import local_webpage_access.update_source as us

    _write_cache(
        ws,
        {
            "status": "upToDate",
            "checkedAt": "2026-08-01T00:00:00+08:00",  # 远超 24h
            "behindBy": 0,
        },
    )
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(us, "run_source_check", lambda repo, **kw: _Report("updateAvailable", behind_by=1))

    result = check_version_freshness(ws)
    assert result.status == "warn"


def test_run_doctor_includes_version_freshness(ws, cfg, monkeypatch) -> None:
    """run_doctor 注册了该检查（默认检查列表）。"""
    monkeypatch.setattr(
        "local_webpage_access.updater.locate_repo", lambda: None
    )
    from local_webpage_access.doctor import run_doctor

    report = run_doctor(ws, cfg)
    names = [c.name for c in report.checks]
    assert "version_freshness" in names


# ---- merged from test_issue33_version_drift.py ----

def test_version_drift_warns_when_manager_health_lags(workspace: Workspace, monkeypatch) -> None:
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.manager_service import ManagerState
    from local_webpage_access.version_info import normalize_version_label

    cfg = default_config()
    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: True if name == "manager" else False,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.read_state",
        lambda ws: ManagerState(enabled=True, pid=1, port=17800, bind_version="V0.8.12"),
    )
    monkeypatch.setattr(
        doctor_mod,
        "_read_manager_health_version",
        lambda ws, config: "V0.8.12",
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.display_version",
        lambda: "V0.8.14",
    )
    result = check_service_version_drift(workspace, cfg)
    assert result.status == STATUS_WARN
    assert "manager" in result.message
    assert "V0.8.12" in (result.detail or "")
    assert "V0.8.14" in result.message
    assert "运行版本" in (result.detail or "")
    assert "当前安装版本" in (result.detail or "")
    assert "lwa services restart" in (result.suggestion or "")
    assert normalize_version_label("V0.8.12") == "0.8.12"


def test_version_drift_ok_when_bound_matches_code(workspace: Workspace, monkeypatch) -> None:
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.daemon import DaemonState
    from local_webpage_access.gateway_service import GatewayState
    from local_webpage_access.manager_service import ManagerState

    cfg = default_config()
    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: True,
    )
    monkeypatch.setattr(
        doctor_mod,
        "_read_manager_health_version",
        lambda ws, config: "V0.8.14",
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.display_version",
        lambda: "V0.8.14",
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.bind_process_revision",
        lambda: "abc1234def56",
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.read_state",
        lambda ws: ManagerState(
            enabled=True, pid=1, port=17800, bind_version="V0.8.14", bind_revision="abc1234def56"
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_state",
        lambda ws: DaemonState(
            enabled=True, pid=2, bind_version="V0.8.14", bind_revision="abc1234def56"
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.read_state",
        lambda ws: GatewayState(
            enabled=True, pid=3, bind_version="V0.8.14", bind_revision="abc1234def56"
        ),
    )
    result = check_service_version_drift(workspace, cfg)
    assert result.status == STATUS_OK
    assert "一致" in result.message


def test_version_drift_warns_when_bind_version_missing(workspace, monkeypatch) -> None:
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.daemon import DaemonState

    cfg = default_config()
    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: name == "daemon",
    )
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_state",
        lambda ws: DaemonState(enabled=True, pid=2, bind_version=None),
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.display_version",
        lambda: "V0.8.14",
    )
    result = check_service_version_drift(workspace, cfg)
    assert result.status == STATUS_WARN
    assert "daemon" in result.message
    assert "未知" in result.message
    assert "不一致" not in result.message
    assert "lwa services restart" in (result.suggestion or "")


def test_same_version_different_revision_is_drift(workspace, monkeypatch) -> None:
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.daemon import DaemonState

    cfg = default_config()
    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: name == "daemon",
    )
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_state",
        lambda ws: DaemonState(
            enabled=True, pid=2, bind_version="V0.8.14", bind_revision="oldrev000001"
        ),
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.display_version",
        lambda: "V0.8.14",
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.bind_process_revision",
        lambda: "newrev000002",
    )
    result = check_service_version_drift(workspace, cfg)
    assert result.status == STATUS_WARN
    assert "不一致" in result.message
    assert "oldrev000001" in (result.detail or "")
    assert "newrev000002" in (result.detail or result.message)


def test_gateway_drift_labeled_as_lwa_supervisor(workspace, monkeypatch) -> None:
    from local_webpage_access import doctor as doctor_mod
    from local_webpage_access.gateway_service import GatewayState

    cfg = default_config()
    monkeypatch.setattr(
        doctor_mod,
        "_service_observed_running",
        lambda name, ws, config: name == "gateway",
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.read_state",
        lambda ws: GatewayState(enabled=True, pid=3, bind_version="V0.8.12"),
    )
    monkeypatch.setattr(
        "local_webpage_access.version_info.display_version",
        lambda: "V0.8.14",
    )
    result = check_service_version_drift(workspace, cfg)
    assert result.status == STATUS_WARN
    assert "Caddy 二进制" not in result.message
    detail = result.detail or ""
    assert "非 Caddy" in detail
    assert "监管" in detail


def test_run_doctor_includes_service_version_drift(workspace) -> None:
    from local_webpage_access.doctor import run_doctor

    report = run_doctor(workspace, default_config())
    assert "service_version_drift" in [c.name for c in report.checks]


def test_invalidate_version_check_cache_and_head_change_bypass(ws, monkeypatch) -> None:
    """lwa update 失效缓存 + 仓库 HEAD 变化自动穿透旧缓存，不再短期误报落后。"""
    import local_webpage_access.doctor as doctor_mod
    import local_webpage_access.update_source as us
    from local_webpage_access.doctor import invalidate_version_check_cache

    _write_cache(
        ws,
        {
            "status": "updateAvailable",
            "checkedAt": "2099-01-01T00:00:00+08:00",
            "currentHead": "oldhead000001",
            "behindBy": 9,
            "target": {"version": "0.10.13"},
        },
    )
    assert (ws.run / "version-check.json").is_file()

    # HEAD 变化后，即使缓存未过期也必须穿透重探
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda: Path("/repo"))
    monkeypatch.setattr(doctor_mod, "_current_repo_head", lambda repo: "newhead000002")
    monkeypatch.setattr(us, "acquire_repo_lock", lambda repo, workspace=None: 1)
    monkeypatch.setattr(us, "run_source_check", lambda repo, **kw: _Report("upToDate", behind_by=0))

    res = check_version_freshness(ws)
    assert res.status == "ok"
    assert "已是最新版本" in res.message
    saved = json.loads((ws.run / "version-check.json").read_text(encoding="utf-8"))
    assert saved["currentHead"] == "newhead000002"

    # 显式失效辅助函数应移除缓存文件且幂等
    assert invalidate_version_check_cache(ws) is True
    assert not (ws.run / "version-check.json").exists()
    assert invalidate_version_check_cache(ws) is False


def test_run_update_invalidates_version_cache_but_dry_run_preserves(ws, monkeypatch) -> None:
    """非 dry-run lwa update 失效 version-check.json；dry-run 严格零写入不删除。"""
    from local_webpage_access.config import default_config
    from local_webpage_access.registry import Registry
    from local_webpage_access.updater import UpdateOptions, run_update

    cache_path = ws.run / "version-check.json"
    _write_cache(
        ws,
        {
            "status": "updateAvailable",
            "checkedAt": "2099-01-01T00:00:00+08:00",
            "behindBy": 9,
        },
    )
    cfg = default_config()

    # dry-run 不得触碰缓存
    run_update(ws, cfg, None, options=UpdateOptions(dry_run=True, skip_pip=True))
    assert cache_path.is_file()

    # 正常 runtime phase 必须清掉旧缓存
    reg = Registry(ws.db_path)
    reg.open()
    try:
        run_update(
            ws,
            cfg,
            reg,
            options=UpdateOptions(
                skip_pip=True,
                sync_skills=False,
                restart_manager=False,
                restart_daemon=False,
                restart_gateway=False,
                review_access=False,
                run_doctor=False,
            ),
        )
    finally:
        reg.close()
    assert not cache_path.exists()

# ---- W15.1 / W15.2：源码更新失败策略与仓库状态三态 --------------------------


def test_flow_diverged_and_unknown_block_before_install(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    """M25：分叉/未知状态在 pip 前返回失败；只有网络拉取失败允许降级。"""
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    git_env.push_commit("a.txt", "1", "V0.7.11")
    # 本地分叉：先本地提交，再把远端推进到另一个提交
    _git(git_env.repo, "reset", "-q", "--hard", "origin/main~1")
    (git_env.repo / "local.txt").write_text("local", encoding="utf-8")
    _git(git_env.repo, "add", "-A")
    _git(git_env.repo, "commit", "-m", "local diverge")
    calls: list[str] = []
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: calls.append("pip") or "pip ok"
    )
    monkeypatch.setattr(
        update_flow,
        "_run_runtime_phase",
        lambda *a, **k: calls.append("runtime") or pytest.fail("不应执行 Runtime 阶段"),
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "failed"
    assert src.extra.get("errorKind") == "diverged"
    assert calls == []
    assert report.step("pip") is None

    # 模拟 git status 超时：状态未知必须阻断，不能当成干净仓库
    from local_webpage_access import update_source as us_mod

    real_git = us_mod._git

    def _broken_git(repo, *args, **kwargs):
        if args and args[0] == "status":
            raise subprocess.TimeoutExpired(cmd=["git", "status"], timeout=1)
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(us_mod, "_git", _broken_git)
    status = us_mod.inspect_repo(git_env.repo)
    assert status.status_known is False
    assert status.worktree_state == "unknown"
    assert "git status 执行失败" in (status.status_error or "")


def test_flow_unknown_repo_status_fails_before_pip(
    git_env: GitEnv, tmp_path, monkeypatch
) -> None:
    from local_webpage_access import update_flow

    ws_root = _make_workspace(tmp_path)
    candidate = _git(git_env.repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(update_flow.us, "fetch_candidate", lambda *a, **k: candidate)

    def _broken_git(repo, *args, **kwargs):
        if args and args[0] == "status":
            return subprocess.CompletedProcess(
                args=["git", "status"], returncode=128, stdout="", stderr="fatal: index unreadable"
            )
        return _real_git(repo, *args, **kwargs)

    _real_git = update_flow.us._git
    monkeypatch.setattr(update_flow.us, "_git", _broken_git)
    calls: list[str] = []
    monkeypatch.setattr(
        update_flow, "run_pip_install", lambda repo: calls.append("pip") or "pip ok"
    )
    report = run_update_flow(ws_root, _flow_options(git_env.repo))
    src = report.step("sourceUpdate")
    assert src is not None and src.status == "failed"
    assert src.extra.get("errorKind") == "git_status_unknown"
    assert calls == []
    assert report.step("pip") is None


def test_source_check_reports_unknown_status_and_head_error(
    git_env: GitEnv, monkeypatch
) -> None:
    from local_webpage_access import update_source as us_mod

    real_git = us_mod._git

    def _broken_git(repo, *args, **kwargs):
        if args and args[0] == "status":
            return subprocess.CompletedProcess(
                args=["git", "status"], returncode=128, stdout="", stderr="permission denied"
            )
        return real_git(repo, *args, **kwargs)

    monkeypatch.setattr(us_mod, "_git", _broken_git)
    candidate = _git(git_env.repo, "rev-parse", "HEAD").strip()
    monkeypatch.setattr(us_mod, "fetch_candidate", lambda *a, **k: candidate)
    report = us_mod.run_source_check(git_env.repo)
    data = report.to_dict()
    assert data["status"] == "blocked"
    assert data["relation"] == "unknown"
    assert any(b["kind"] == "git_status_unknown" for b in data["blockers"])
    status = us_mod.inspect_repo(git_env.repo, candidate)
    with pytest.raises(us_mod.SourceUpdateError) as excinfo:
        us_mod.apply_fast_forward(git_env.repo, us_mod.resolve_source_target(git_env.repo), candidate, status)
    assert excinfo.value.kind == "git_status_unknown"

    # HEAD 读取异常同样返回结构化 unknown，而不是把空输出当干净
    monkeypatch.setattr(
        us_mod,
        "_rev_parse_head",
        lambda _repo: (_ for _ in ()).throw(us_mod.SourceUpdateError("git_error", "HEAD unreadable")),
    )
    bad_head = us_mod.inspect_repo(git_env.repo)
    assert bad_head.status_known is False
    assert bad_head.head == ""
    assert "HEAD unreadable" in (bad_head.status_error or "")


def test_git_metadata_probe_failures_are_unknown_not_clean_or_diverged(
    git_env: GitEnv, monkeypatch
) -> None:
    from local_webpage_access import update_source as us_mod

    monkeypatch.setattr(us_mod, "_is_detached", lambda repo: None)
    status = us_mod.inspect_repo(git_env.repo)
    assert status.status_known is False
    assert status.relation == "unknown"

    monkeypatch.setattr(us_mod, "_is_detached", lambda repo: False)
    monkeypatch.setattr(us_mod, "_is_shallow", lambda repo: None)
    status = us_mod.inspect_repo(git_env.repo)
    assert status.status_known is False

    monkeypatch.setattr(us_mod, "_is_shallow", lambda repo: False)
    monkeypatch.setattr(us_mod, "_is_ancestor", lambda *args: None)
    candidate = "1" * 40
    assert candidate != _git(git_env.repo, "rev-parse", "HEAD").strip()
    status = us_mod.inspect_repo(git_env.repo, candidate)
    assert status.relation == "unknown"

    monkeypatch.setattr(us_mod, "_is_ancestor", lambda *args: True)
    monkeypatch.setattr(us_mod, "_count_left_right", lambda *args: None)
    status = us_mod.inspect_repo(git_env.repo, candidate)
    assert status.relation == "unknown"


def test_run_source_check_converts_source_update_error_to_blocked(git_env: GitEnv, monkeypatch) -> None:
    from local_webpage_access import update_source as us_mod

    monkeypatch.setattr(
        us_mod,
        "fetch_candidate",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            us_mod.SourceUpdateError("invalid_ref", "bad ref")
        ),
    )
    report = us_mod.run_source_check(git_env.repo)
    assert report.status == "blocked"
    assert report.error is not None and report.error["kind"] == "invalid_ref"
