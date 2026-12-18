"""普通命令可用 --workspace / 默认工作区，而不必先 cd 到 runtime。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.errors import PathError
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.paths import (
    Workspace,
    pop_cli_workspace,
    push_cli_workspace,
    require_workspace,
    write_default_workspace,
)

# ---- merged imports ----
import json
import sqlite3
from typer.testing import CliRunner
from local_webpage_access.registry import Registry
from tests.scripts._helpers import make_static_manifest
import contextlib
import sys
import yaml
from local_webpage_access.config import load_config
import subprocess
from typing import Sequence
from local_webpage_access.cli import app
from local_webpage_access.doctor import STATUS_FAIL
from local_webpage_access.doctor import STATUS_OK
from local_webpage_access.doctor import STATUS_SKIP
from local_webpage_access.doctor import STATUS_WARN
from local_webpage_access.setup import detect_platform
from local_webpage_access.setup import format_setup_report
from local_webpage_access.setup import render_setup_script
from local_webpage_access.setup import run_setup
import os
import tarfile
from scripts import compact_checkpoint as cc
import re
from local_webpage_access.models import InstanceManifest


@pytest.fixture(autouse=True)
def _isolate_workspace_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """路径选择测试只初始化文件，不启动 manager 或联动网关。"""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *a, **k: None
    )


def _ws(root: Path) -> Path:
    init_workspace(root, static_gateway="builtin")
    return root.resolve()


def test_workspace_setup_does_not_start_manager(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def forbidden_start(*args, **kwargs):
        pytest.fail("路径选择测试不得启动真实管理服务")

    monkeypatch.setattr("local_webpage_access.manager_service.start_manager", forbidden_start)
    assert (_ws(tmp_path / "runtime") / "local-web.yml").is_file()


def test_explicit_workspace_overrides_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    here = _ws(tmp_path / "here")
    other = _ws(tmp_path / "other")
    monkeypatch.chdir(here)
    tokens = push_cli_workspace(str(other))
    try:
        assert require_workspace().root == other
    finally:
        pop_cli_workspace(tokens)


def test_saved_default_used_when_cwd_has_no_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _ws(tmp_path / "runtime")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    write_default_workspace(target)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    tokens = push_cli_workspace(None)
    try:
        assert require_workspace().root == target
    finally:
        pop_cli_workspace(tokens)


def test_cwd_workspace_wins_over_saved_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = _ws(tmp_path / "here")
    other = _ws(tmp_path / "other")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    write_default_workspace(other)
    monkeypatch.chdir(here)
    tokens = push_cli_workspace(None)
    try:
        assert require_workspace().root == here
    finally:
        pop_cli_workspace(tokens)


def test_env_workspace_wins_over_saved_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file_target = _ws(tmp_path / "from-file")
    env_target = _ws(tmp_path / "from-env")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    write_default_workspace(file_target)
    monkeypatch.setenv("LWA_WORKSPACE", str(env_target))
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    tokens = push_cli_workspace(None)
    try:
        assert require_workspace().root == env_target
    finally:
        pop_cli_workspace(tokens)


def test_missing_workspace_message_does_not_prescribe_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    monkeypatch.chdir(tmp_path)
    tokens = push_cli_workspace(None)
    try:
        with pytest.raises(PathError) as exc:
            require_workspace()
    finally:
        pop_cli_workspace(tokens)
    text = str(exc.value)
    assert "--workspace" in text
    assert "workspace use" in text
    assert "不要在项目目录里执行 lwa init" in text


def test_cli_status_uses_workspace_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runtime = _ws(tmp_path / "runtime")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)

    missing = CliRunner().invoke(app, ["status"])
    assert missing.exit_code == 1
    assert "--workspace" in (missing.stderr or missing.output)
    assert "不要在项目目录里执行 lwa init" in (missing.stderr or missing.output)

    found = CliRunner().invoke(app, ["--workspace", str(runtime), "status"])
    assert found.exit_code == 0, found.output
    assert "暂无实例" in found.stdout


def test_cli_workspace_use_then_status_from_project_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runtime = _ws(tmp_path / "runtime")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    runner = CliRunner()

    saved = runner.invoke(app, ["workspace", "use", str(runtime)])
    assert saved.exit_code == 0, saved.output
    assert str(runtime) in saved.stdout

    status = runner.invoke(app, ["status"])
    assert status.exit_code == 0, status.output
    assert "暂无实例" in status.stdout


def test_workspace_use_rejects_uninitialized_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    (tmp_path / "empty").mkdir()
    result = CliRunner().invoke(app, ["workspace", "use", str(tmp_path / "empty")])
    assert result.exit_code == 1
    assert "local-web.yml" in (result.stderr or result.output)
    assert not (tmp_path / "cfg" / "lwa" / "default-workspace").exists()


def test_require_workspace_without_cli_context_ignores_default_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """库调用不读用户默认工作区，避免测试或子进程误绑到别人的 runtime。"""
    target = _ws(tmp_path / "runtime")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.delenv("LWA_WORKSPACE", raising=False)
    write_default_workspace(target)
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    with pytest.raises(PathError):
        require_workspace()
    assert Workspace(target).root == target


# ---- merged from test_cli_registry.py ----

@pytest.fixture
def workspace__cli_registry(tmp_path: Path) -> Workspace:
    root = tmp_path / "ws"
    init_workspace(root)
    return Workspace(root)


def _inject_orphan(db_path: Path, instance_id: str, route_host: str) -> None:
    """用关闭外键的裸连接塞入孤儿子表行，模拟历史残留。"""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO static_sites(instance_id, route_mode, route_host) VALUES (?, 'name', ?)",
            (instance_id, route_host),
        )
        conn.commit()
    finally:
        conn.close()


def test_registry_check_reports_orphans(workspace__cli_registry: Workspace, monkeypatch) -> None:
    """``lwa registry check --json`` 列出孤儿、不误报真实实例。"""
    from local_webpage_access.cli.registry import app

    reg = Registry(workspace__cli_registry.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(make_static_manifest("real"))
    finally:
        reg.close()
    _inject_orphan(workspace__cli_registry.db_path, "ghost", "ghost-alias")

    monkeypatch.chdir(workspace__cli_registry.root)
    result = CliRunner().invoke(app, ["check", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["count"] >= 1
    assert any(
        o["instance_id"] == "ghost" and o["table"] == "static_sites" for o in data["orphans"]
    )
    # 真实实例不算孤儿
    assert all(o["instance_id"] != "real" for o in data["orphans"])


def test_registry_repair_cleans_orphans(workspace__cli_registry: Workspace, monkeypatch) -> None:
    """``lwa registry repair --yes`` 删除孤儿并持久化。"""
    from local_webpage_access.cli.registry import app

    _inject_orphan(workspace__cli_registry.db_path, "ghost", "ghost-alias")
    monkeypatch.chdir(workspace__cli_registry.root)

    result = CliRunner().invoke(app, ["repair", "--yes", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["deleted"] >= 1

    reg = Registry(workspace__cli_registry.db_path)
    reg.open()
    try:
        assert reg.find_orphan_rows() == []
    finally:
        reg.close()


def test_registry_repair_requires_yes_in_non_tty(workspace__cli_registry: Workspace, monkeypatch) -> None:
    """非 TTY 且无 --yes 时拒绝破坏性清理（CliRunner 默认非 TTY）。"""
    from local_webpage_access.cli.registry import app

    _inject_orphan(workspace__cli_registry.db_path, "ghost", "ghost-alias")
    monkeypatch.chdir(workspace__cli_registry.root)

    result = CliRunner().invoke(app, ["repair"])
    assert result.exit_code == 1
    assert "非交互环境" in result.output or "--yes" in result.output

    # 孤儿应仍存在（未清理）
    reg = Registry(workspace__cli_registry.db_path)
    reg.open()
    try:
        assert reg.find_orphan_rows()
    finally:
        reg.close()


def test_registry_check_clean_when_no_orphans(workspace__cli_registry: Workspace, monkeypatch) -> None:
    """无孤儿时 ``check`` 报告干净、退出 0。"""
    from local_webpage_access.cli.registry import app

    monkeypatch.chdir(workspace__cli_registry.root)
    result = CliRunner().invoke(app, ["check"])
    assert result.exit_code == 0, result.output
    assert "无孤儿数据" in result.output


# ---- merged from test_cli_validation.py ----

def test_daemon_on_rejects_nonpositive_poll() -> None:
    """BUG-314：非正 poll 不能启动 CPU 空转 watcher。"""
    from local_webpage_access.cli.daemon import app

    for value in ("0", "-1"):
        result = CliRunner().invoke(app, ["on", "--poll", value])
        assert result.exit_code == 2
        assert "Invalid value" in result.output


def test_init_rejects_unknown_static_gateway(tmp_path) -> None:
    """BUG-315：非法 staticGateway 不得写入工作区配置。"""
    from local_webpage_access.cli import app

    workspace = tmp_path / "workspace"
    result = CliRunner().invoke(
        app,
        [
            "init",
            "--workspace",
            str(workspace),
            "--static-gateway",
            "invalid",
            "--no-install-docker",
        ],
    )

    assert result.exit_code == 2
    assert not (workspace / "local-web.yml").exists()


def test_manager_start_rejects_out_of_range_port() -> None:
    """BUG-317：非法端口必须由 CLI 参数层拒绝，不能进入 uvicorn。"""
    from local_webpage_access.cli.manager import app

    for value in ("0", "99999"):
        result = CliRunner().invoke(app, ["start", "--port", value])
        assert result.exit_code == 2
        assert "Invalid value" in result.output


def test_run_handles_broken_pipe_cleanly(monkeypatch) -> None:
    """BUG-340：管道截断时捕获 BrokenPipeError，干净退出（0 或 141）。"""
    import io
    import sys

    import local_webpage_access.cli as cli_mod

    def boom() -> None:
        raise BrokenPipeError()

    monkeypatch.setattr(cli_mod, "app", boom)
    # 用可关闭替身，避免 handler 关掉 pytest 的 capture 流
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    with pytest.raises(SystemExit) as excinfo:
        cli_mod.run()
    assert excinfo.value.code in (0, 141)


def test_import_update_rejects_path_alias(monkeypatch, tmp_path: Path) -> None:
    """BUG-342：--update 与 --path-alias 组合须显式拒绝，不得静默忽略。"""
    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    root = tmp_path / "ws"
    init_workspace(root)
    zip_path = tmp_path / "site.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )

    result = CliRunner().invoke(
        app,
        [
            "import",
            str(zip_path),
            "--update",
            "demo",
            "--path-alias",
            "my-alias",
            "--yes",
        ],
    )
    assert result.exit_code == 2
    assert "--path-alias" in result.output
    assert "--update" in result.output


def test_doctor_rejects_illegal_profile(monkeypatch, tmp_path: Path) -> None:
    """BUG-343：--profile 非法值须 exit 2，不得静默降级。"""
    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    root = tmp_path / "ws"
    init_workspace(root)
    monkeypatch.chdir(root)

    result = CliRunner().invoke(app, ["doctor", "--profile", "turbo"])
    assert result.exit_code == 2
    assert "profile" in result.output.lower() or "default" in result.output


def test_scan_holds_instance_lock_while_saving(monkeypatch, tmp_path: Path) -> None:
    """BUG-341：lwa scan 写 local-web.json 前必须持有 instance_lock。"""
    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.paths import Workspace
    from local_webpage_access.registry import Registry

    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    ws.ensure_app_dirs("demo")
    (ws.app_current("demo") / "index.html").write_text("<html></html>", encoding="utf-8")
    manifest = make_static_manifest("demo")
    manifest.save(ws.app_manifest_path("demo"))
    reg = Registry(ws.db_path)
    reg.open()
    reg.upsert_from_manifest(manifest)
    reg.close()

    lock_held = False
    saved_under_lock = False
    original_save = InstanceManifest.save

    def checked_save(self, path):
        nonlocal saved_under_lock
        saved_under_lock = lock_held
        return original_save(self, path)

    @contextlib.contextmanager
    def tracked_lock(*args, **kwargs):
        nonlocal lock_held
        lock_held = True
        try:
            yield
        finally:
            lock_held = False

    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )
    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", tracked_lock)
    monkeypatch.setattr(InstanceManifest, "save", checked_save)

    result = CliRunner().invoke(app, ["scan", "demo"])
    assert result.exit_code == 0, result.output
    assert saved_under_lock, "scan 保存 manifest 时未持实例锁"


def test_cli_recover_calls_lifecycle(monkeypatch, tmp_path: Path) -> None:
    """CLI recover 应委托 lifecycle.recover_instance。"""
    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    root = tmp_path / "ws"
    init_workspace(root)
    called: list[str] = []

    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.recover_instance",
        lambda ws, cfg, reg, iid: called.append(iid),
    )

    result = CliRunner().invoke(app, ["recover", "demo"])
    assert result.exit_code == 0, result.output
    assert called == ["demo"]
    assert "已恢复实例" in result.output


def test_cli_pageviews_summary_and_detail(monkeypatch, tmp_path: Path) -> None:
    """CLI pageviews 汇总与详情：对齐 store.summary/detail。"""
    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.pageviews import PageviewStore
    from local_webpage_access.paths import Workspace
    from local_webpage_access.registry import Registry

    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(make_static_manifest("demo"))
    finally:
        reg.close()

    store = PageviewStore.shared_for_workspace(ws)
    conn = store._conn_or_open()
    with store._lock:
        conn.execute(
            "INSERT INTO pageviews(instance_id, day, hits, unique_ips, last_seen, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("demo", "2026-07-30", 3, 1, "2026-07-30T12:00:00+00:00", "builtin"),
        )
        conn.execute(
            "INSERT INTO pageview_ip_stats(instance_id, remote, hits, last_seen) "
            "VALUES (?, ?, ?, ?)",
            ("demo", "127.0.0.1", 3, "2026-07-30T12:00:00+00:00"),
        )
        conn.commit()

    monkeypatch.chdir(root)
    monkeypatch.setattr(
        "local_webpage_access.platform_support.require_supported_platform",
        lambda **kw: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.pageviews.ingest_all",
        lambda *a, **k: None,
    )

    summary = CliRunner().invoke(app, ["pageviews"])
    assert summary.exit_code == 0, summary.output
    assert "demo" in summary.output
    assert "3" in summary.output

    detail = CliRunner().invoke(app, ["pageviews", "demo"])
    assert detail.exit_code == 0, detail.output
    assert "浏览量：demo" in detail.output
    assert "builtin" in detail.output

    missing = CliRunner().invoke(app, ["pageviews", "no-such"])
    assert missing.exit_code == 1
    assert "不存在" in missing.output


def test_print_import_result_warns_subdir_env(tmp_path, capsys) -> None:
    """BUG-591 收尾：CLI 导入摘要对 sourceSubdir 项目内 .env 同样警告（含相对路径）。"""
    from types import SimpleNamespace

    from local_webpage_access.cli.importing import _print_import_result

    app_dir = tmp_path / "apps" / "demo"
    backend = app_dir / "current" / "backend"
    backend.mkdir(parents=True)
    (backend / ".env").write_text("SECRET=x\n", encoding="utf-8")

    manifest = SimpleNamespace(
        name="demo",
        kind="container",
        runtime="python",
        static=None,
        container=None,
        sourceSubdir="backend",
        compatibilityFindings=None,
        lastError=None,
    )
    result = SimpleNamespace(
        instance_id="demo",
        manifest=manifest,
        detection=SimpleNamespace(form="zip", confidence=0.9, pending=False),
        app_dir=app_dir,
        zip_hash="abc",
        sanitized=None,
    )

    _print_import_result(result, SimpleNamespace(staticGatewayPort=8080))
    out = capsys.readouterr().out
    assert "backend/.env" in out
    assert ".dockerignore" in out


# ---- merged from test_init.py ----

@pytest.fixture(autouse=True)
def _stub_maybe_start_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    """BUG-450：init 单元测试不拉起真实 manager（避免 :17801 等端口孤儿）。

    ``init_workspace`` 默认 ``maybe_start_manager``；本模块只断言布局/配置/skills，
    会话级泄漏网是第二道兜底，这里从根上禁止 spawn。
    """
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager",
        lambda *a, **k: None,
    )


def test_init_creates_full_layout(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    for directory in (
        ws.inbox,
        ws.apps,
        ws.registry_dir,
        ws.logs,
        ws.run,
        ws.templates,
        ws.skills,
        ws.static_sites,
        ws.manager,
    ):
        assert directory.is_dir(), f"{directory} 应被创建"


def test_init_writes_default_config(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    assert ws.config_path.is_file()
    cfg = load_config(ws)
    assert cfg.managerPort == 17800
    assert cfg.portPool.start == 18000


def test_init_static_gateway_override(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, static_gateway="builtin")
    cfg = load_config(Workspace(root))
    assert cfg.staticGateway == "builtin"


def test_init_full_default_gateway_caddy(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, static_gateway="caddy")
    cfg = load_config(Workspace(root))
    assert cfg.staticGateway == "caddy"


def test_init_creates_sqlite_db(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    assert ws.db_path.is_file()
    with Registry(ws.db_path) as reg:
        assert reg.total_count() == 0


def test_init_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)

    # 模拟已有实例
    with Registry(ws.db_path) as reg:
        from tests.scripts._helpers import make_static_manifest

        reg.upsert_from_manifest(make_static_manifest("existing"))

    # 再次初始化
    init_workspace(root)

    # 实例数据应保留
    with Registry(ws.db_path) as reg:
        assert reg.instance_exists("existing")


def test_init_preserves_config_by_default(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir(parents=True)
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    # 预置自定义配置
    ws.config_path.write_text("managerPort: 17801\n", encoding="utf-8")

    init_workspace(root)
    cfg = load_config(ws)
    assert cfg.managerPort == 17801  # 未被覆盖


def test_init_force_overwrites_config(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    cfg.managerPort = 17801
    cfg.save(ws.config_path)
    assert load_config(ws).managerPort == 17801

    init_workspace(root, force=True, start_manager=False)
    cfg = load_config(ws)
    assert cfg.managerPort == 17800  # 被默认覆盖


def test_init_copies_templates(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    # 至少应有静态网关模板
    assert any(ws.templates.rglob("*.tpl"))


def test_init_copies_skills(tmp_path: Path) -> None:
    """lwa init 应把内置 skills 复制到 skills/（WBS-24 + lwa-setup-host-environment 等）。"""
    root = tmp_path / "ws"
    init_workspace(root)
    ws = Workspace(root)
    skill_docs = list(ws.skills.rglob("SKILL.md"))
    assert len(skill_docs) == 20  # V0.8 IMP-065 新增 lwa-import-git
    # 索引 README 也应存在
    assert (ws.skills / "README.md").is_file()
    # 关键 skill 应在列
    names = {p.parent.name for p in skill_docs}
    for expected in (
        "lwa-detect-stack",
        "lwa-dockerize-node-app",
        "lwa-dockerize-python-app",
        "lwa-generate-compose",
        "lwa-fix-docker-build-failure",
        "lwa-diagnose-health-check",
        "lwa-setup-host-environment",
        "lwa-setup-autostart",
        "lwa-update-runtime",
        "lwa-import-zip",
        "lwa-review-access-urls",
        "lwa-relocate-workspace",
    ):
        assert expected in names, f"缺少 skill：{expected}"


def test_bundled_skills_have_discoverable_frontmatter() -> None:
    """内置 Skill 必须提供 Agent Skills 可发现的最小 YAML 元数据。"""
    skills_root = Path(__file__).parents[2] / "src/local_webpage_access/skills"
    skill_docs = sorted(skills_root.glob("lwa-*/SKILL.md"))
    assert len(skill_docs) == 20

    for skill_doc in skill_docs:
        text = skill_doc.read_text(encoding="utf-8")
        assert text.startswith("---\n"), f"{skill_doc.parent.name} 缺少 YAML frontmatter"
        _, frontmatter, body = text.split("---", 2)
        metadata = yaml.safe_load(frontmatter)
        assert set(metadata) == {"name", "description"}
        assert metadata["name"] == skill_doc.parent.name
        assert isinstance(metadata["description"], str)
        assert metadata["description"].strip()
        assert body.lstrip().startswith(f"# {skill_doc.parent.name}\n")


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="IMP-036：CLI init 正式支持不含 Windows 原生",
)
def test_cli_init_e2e(tmp_path: Path) -> None:
    """通过 CLI 直接调用 init 子命令做端到端验证。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runner = CliRunner()
    result = runner.invoke(app, ["init", "--workspace", str(tmp_path / "cli-ws")])
    assert result.exit_code == 0, result.output
    assert "已初始化工作区" in result.output
    assert (tmp_path / "cli-ws" / "local-web.yml").is_file()
    assert (tmp_path / "cli-ws" / "registry" / "local-web.db").is_file()


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="IMP-036：CLI init 正式支持不含 Windows 原生",
)
def test_cli_init_full_passes_workspace_root(tmp_path: Path, monkeypatch) -> None:
    """BUG-251：init --full 必须把新工作区传给 run_full_bootstrap（含 -w 异于 cwd）。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.host_bootstrap import FullBootstrapResult

    captured: dict = {}

    def _fake_boot(**kwargs):
        captured.update(kwargs)
        return FullBootstrapResult(
            ok=False,
            planned=[],
            ran=[],
            messages=["session refresh needed"],
            overall="session_refresh_required",
            exit_code=2,
        )

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.run_full_bootstrap",
        _fake_boot,
    )
    ws = tmp_path / "full-ws"
    runner = CliRunner()
    result = runner.invoke(app, ["init", "--workspace", str(ws), "--full", "--yes"])
    assert result.exit_code == 2, result.output
    assert captured.get("workspace_root") == ws.resolve()
    assert captured.get("yes") is True


# ---- CHK-224#2：init 收尾自启引导异常兜底 ------------------------------------


def test_cli_init_autostart_offer_exception_does_not_break_init(
    tmp_path: Path, monkeypatch
) -> None:
    """引导探测抛任意异常（AutostartError/OSError）不阻断 init 主流程。"""
    from typer.testing import CliRunner

    from local_webpage_access import autostart as asm
    from local_webpage_access.cli import app

    def boom(*args, **kwargs):
        raise asm.AutostartError("平台异常：unit 目录不可写")

    monkeypatch.setattr(asm, "maybe_offer_autostart_install", boom)
    ws = tmp_path / "offer-broken-ws"
    result = CliRunner().invoke(app, ["init", "--workspace", str(ws)])
    assert result.exit_code == 0, result.output
    assert "已初始化工作区" in result.output
    assert (ws / "local-web.yml").is_file()


def test_cli_init_autostart_offer_generic_exception_swallowed(tmp_path: Path, monkeypatch) -> None:
    """非 LwaError 的普通异常（如 OSError）同样兜底，不冒栈中断。"""
    from typer.testing import CliRunner

    from local_webpage_access import autostart as asm
    from local_webpage_access.cli import app

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(asm, "maybe_offer_autostart_install", boom)
    ws = tmp_path / "offer-oserror-ws"
    result = CliRunner().invoke(app, ["init", "--workspace", str(ws)])
    assert result.exit_code == 0, result.output


def test_cli_init_autostart_offer_failed_install_exits_nonzero(tmp_path: Path, monkeypatch) -> None:
    """引导已执行但启用失败（attempted=True, ok=False）仍非零退出且不被吞。"""
    from typer.testing import CliRunner

    from local_webpage_access import autostart as asm
    from local_webpage_access.autostart import AutostartOfferResult
    from local_webpage_access.cli import app

    offer = AutostartOfferResult(messages=["执行：lwa autostart install"], attempted=True, ok=False)
    monkeypatch.setattr(asm, "maybe_offer_autostart_install", lambda *a, **k: offer)
    ws = tmp_path / "offer-failed-ws"
    result = CliRunner().invoke(app, ["init", "--workspace", str(ws)])
    assert result.exit_code == 1
    assert "autostart check" in result.output


# ---- merged from test_setup.py ----

def _proc(returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def _runner_from_map(mapping: dict[tuple[str, ...], subprocess.CompletedProcess]):
    def runner(args: Sequence[str]):
        key = tuple(args)
        if key in mapping:
            return mapping[key]
        for prefix, result in mapping.items():
            if key[: len(prefix)] == prefix:
                return result
        return _proc(127, stderr="not found")

    return runner


def test_detect_platform_returns_known_value() -> None:
    assert detect_platform() in {"macos", "linux", "wsl", "windows", "unknown"}


def test_run_setup_all_ok_with_mocked_tools() -> None:
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(0, stdout="29.6.1\n"),
            ("docker", "compose", "version"): _proc(0, stdout="v5.2.0\n"),
            ("node", "--version"): _proc(0, stdout="v24.22.1\n"),
        }
    )
    report = run_setup(static_gateway="builtin", runner=runner)
    names = {i.name: i.status for i in report.items}
    assert names["python"] == STATUS_OK
    assert names["docker"] == STATUS_OK
    assert names["docker_compose"] == STATUS_OK
    assert names["caddy"] == STATUS_SKIP
    assert names["nodejs"] in (STATUS_OK, STATUS_WARN)


def test_run_setup_fails_when_docker_too_old() -> None:
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(0, stdout="27.0.0\n"),
            ("docker", "compose", "version"): _proc(0, stdout="v5.2.0\n"),
            ("node", "--version"): _proc(0, stdout="v24.0.0\n"),
        }
    )
    report = run_setup(static_gateway="builtin", runner=runner)
    docker = next(i for i in report.items if i.name == "docker")
    assert docker.status == STATUS_FAIL
    assert not report.ready


def test_run_setup_supported_compose_v2_is_ready_with_warning() -> None:
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(0, stdout="29.6.1\n"),
            ("docker", "compose", "version"): _proc(0, stdout="2.40.3\n"),
            ("node", "--version"): _proc(0, stdout="v24.22.1\n"),
        }
    )
    report = run_setup(static_gateway="builtin", runner=runner)
    compose = next(i for i in report.items if i.name == "docker_compose")
    assert compose.status == STATUS_WARN
    assert report.ready


def test_run_setup_default_caddy_missing_is_ready_with_warning(monkeypatch) -> None:
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(0, stdout="29.6.1\n"),
            ("docker", "compose", "version"): _proc(0, stdout="v5.2.0\n"),
            ("node", "--version"): _proc(0, stdout="v24.22.1\n"),
        }
    )
    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: None)

    report = run_setup(static_gateway="caddy", runner=runner)
    caddy = next(i for i in report.items if i.name == "caddy")

    assert caddy.status == STATUS_WARN
    assert report.ready


def test_format_setup_report_mentions_next_steps() -> None:
    runner = _runner_from_map(
        {
            ("docker", "version"): _proc(0, stdout="29.6.1\n"),
            ("docker", "compose", "version"): _proc(0, stdout="v5.2.0\n"),
            ("node", "--version"): _proc(0, stdout="v24.22.1\n"),
        }
    )
    report = run_setup(static_gateway="builtin", runner=runner)
    text = format_setup_report(report)
    assert "宿主机环境检测" in text
    assert "lwa init" in text


def test_render_setup_script_per_platform() -> None:
    assert "#!/usr/bin/env bash" in render_setup_script("macos")
    assert "Docker Engine" in render_setup_script("linux")
    win = render_setup_script("windows")
    assert "WSL2" in win
    assert "不支持" in win or "原生" in win


def test_cli_setup_command() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--static-gateway", "builtin", "--no-install-docker"])
    assert result.exit_code in (0, 1)
    assert "宿主机环境检测" in result.output or "python" in result.output.lower()


def test_cli_setup_script_flag() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--script"])
    assert result.exit_code == 0
    assert "install-docker-" in result.output
    plat = detect_platform()
    if plat == "macos":
        assert "brew install" in result.output
    elif plat == "windows":
        # IMP-036：原生 Windows 应提示改用 WSL2（门禁也可能非零退出）
        assert "WSL2" in result.output or "不支持" in result.output or result.exit_code != 0


def test_cli_setup_rejects_default_and_full() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--default", "--full"])
    assert result.exit_code == 2
    assert "互斥" in result.output


def test_cli_setup_full_without_yes_non_tty(monkeypatch) -> None:
    """非 TTY 的 --full 无 --yes 应跳过安装并以非零退出（若有待装项）。"""
    from local_webpage_access.host_bootstrap import FullBootstrapResult, InstallPlanItem
    from pathlib import Path

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.run_full_bootstrap",
        lambda **kwargs: FullBootstrapResult(
            ok=False,
            planned=[
                InstallPlanItem(
                    kind="docker",
                    script=Path("/tmp/x.sh"),
                    reason="missing",
                )
            ],
            ran=[],
            messages=["非交互终端且未传 --yes"],
            skipped_no_confirm=True,
        ),
    )
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--full"])
    assert result.exit_code == 1
    assert "--yes" in result.output or "非交互" in result.output


def test_cli_setup_json() -> None:
    runner = CliRunner()
    result = runner.invoke(
        app, ["setup", "--json", "--static-gateway", "builtin", "--no-install-docker"]
    )
    assert result.exit_code in (0, 1)
    assert '"platform"' in result.output
    assert '"items"' in result.output


def test_cli_setup_full_json_stdout_is_pure_json(monkeypatch) -> None:
    """BUG-196：--full --json 的 stdout 必须可被 json.loads（不被标题/过程散文污染）。"""
    import json

    from local_webpage_access.host_bootstrap import FullBootstrapResult

    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.run_full_bootstrap",
        lambda **kwargs: FullBootstrapResult(
            ok=True, planned=[], ran=[], messages=["装配过程日志"]
        ),
    )
    runner = CliRunner()
    result = runner.invoke(
        app, ["setup", "--full", "--yes", "--json", "--static-gateway", "builtin"]
    )
    # 关键：stdout 以 JSON 对象开头（无「── 完整装配」等散文前缀）
    stripped = result.stdout.lstrip()
    assert stripped.startswith("{"), result.stdout[:200]
    data = json.loads(result.stdout)
    assert data["profile"] == "full"
    assert data["bootstrap"]["messages"] == ["装配过程日志"]
    assert "── 完整装配" not in result.stdout


def test_cli_setup_install_docker_failure_exits_nonzero(monkeypatch) -> None:
    """BUG-197：安装脚本失败时 setup 必须 exit 1。"""
    from local_webpage_access.host_bootstrap import DockerOfferResult
    from local_webpage_access.setup import SetupReport

    monkeypatch.setattr(
        "local_webpage_access.setup.run_setup",
        lambda **kwargs: SetupReport(platform="macos", items=[]),
    )
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.maybe_offer_docker_install",
        lambda **kwargs: DockerOfferResult(
            messages=["fail"],
            attempted=True,
            script_ok=False,
            recheck_ok=False,
        ),
    )
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--install-docker", "--static-gateway", "builtin"])
    assert result.exit_code == 1


def test_cli_setup_install_docker_success_rechecks(monkeypatch) -> None:
    """BUG-197：安装成功后复检，ready 用新报告。"""
    from local_webpage_access.doctor import STATUS_OK
    from local_webpage_access.host_bootstrap import DockerOfferResult
    from local_webpage_access.setup import SetupItem, SetupReport

    calls = {"n": 0}

    def fake_setup(**kwargs):
        calls["n"] += 1
        # 第一次 fail，复检 ok
        status = STATUS_OK if calls["n"] > 1 else "fail"
        return SetupReport(
            platform="macos",
            items=[
                SetupItem(
                    name="docker",
                    status=status,
                    message="x",
                    required="y",
                    install_hint="z",
                )
            ],
        )

    monkeypatch.setattr("local_webpage_access.setup.run_setup", fake_setup)
    monkeypatch.setattr(
        "local_webpage_access.host_bootstrap.maybe_offer_docker_install",
        lambda **kwargs: DockerOfferResult(
            messages=["installed"],
            attempted=True,
            script_ok=True,
            recheck_ok=True,
        ),
    )
    runner = CliRunner()
    result = runner.invoke(app, ["setup", "--install-docker", "--static-gateway", "builtin"])
    assert calls["n"] == 2
    assert result.exit_code == 0
    assert "安装后复检" in result.output


# ---- merged from test_compact_checkpoint.py ----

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


# ---- merged from test_skill_manifest_contract.py ----

_ROOT = Path(__file__).resolve().parents[2]
_SKILLS = _ROOT / "src" / "local_webpage_access" / "skills"

_BASE_MANIFEST = {
    "id": "demo",
    "name": "Demo",
    "kind": "static",
    "runtime": "shared-static",
    "servingMode": "shared-static",
    "status": "stopped",
    "desiredState": "stopped",
    "version": "1",
}


def _json_blocks(text: str) -> list[dict]:
    blocks = re.findall(r"```json\n(.*?)```", text, flags=re.S)
    return [json.loads(block) for block in blocks]


def _deep_merge(base: dict, overlay: dict) -> dict:
    merged = dict(base)
    for key, value in overlay.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def test_detect_stack_examples_validate() -> None:
    """技能示例合并进合法 manifest 后必须能通过当前 schema。"""
    text = (_SKILLS / "lwa-detect-stack" / "SKILL.md").read_text(encoding="utf-8")
    assert "form" in text
    assert "entry.start" in text or "`entry`" in text
    examples = _json_blocks(text)
    assert examples, "lwa-detect-stack 应给出可校验的 JSON 示例"
    for example in examples:
        payload = _deep_merge(_BASE_MANIFEST, example)
        if payload.get("runtime") == "docker-compose":
            payload.setdefault(
                "container",
                {
                    "projectName": "lwa-demo",
                    "internalPort": 3000,
                    "composePath": "docker/compose.yaml",
                    "dockerfilePath": "docker/Dockerfile",
                },
            )
        InstanceManifest.model_validate(payload)
    assert "设 `unknown`" not in text


def test_frontend_skill_serving_mode_is_schema_value() -> None:
    text = (_SKILLS / "lwa-build-frontend-static" / "SKILL.md").read_text(encoding="utf-8")
    for example in _json_blocks(text):
        InstanceManifest.model_validate(_deep_merge(_BASE_MANIFEST, example))


def test_generated_artifact_skills_do_not_treat_hand_edits_as_durable() -> None:
    """Dockerfile / compose 会按 manifest 重渲染，技能不能把手改生成物当成持久方案。"""
    names = (
        "lwa-fix-docker-build-failure",
        "lwa-fix-container-startup-failure",
        "lwa-generate-compose",
        "lwa-dockerize-node-app",
        "lwa-dockerize-python-app",
        "lwa-dockerize-fullstack-sqlite",
    )
    for name in names:
        text = (_SKILLS / name / "SKILL.md").read_text(encoding="utf-8")
        assert "重新渲染" in text or "重新生成" in text, name
        assert "systemDeps" in text or "entry.start" in text or "entry" in text, name
    compose = (_SKILLS / "lwa-generate-compose" / "SKILL.md").read_text(encoding="utf-8")
    assert "在基线上人工追加" not in compose
    assert "不要往生成文件里人工追加" in compose
    readme = (_SKILLS / "README.md").read_text(encoding="utf-8")
    assert "重新渲染" in readme or "重新生成" in readme


@pytest.mark.parametrize("color", [False, True], ids=["plain", "ansi"])
def test_fix_build_skill_configure_example_is_a_real_option(monkeypatch, color: bool) -> None:
    """DOC-200：构建修复技能里的 configure 参数必须是已注册选项，不能是 --system-dep。"""
    from click import unstyle
    from typer import rich_utils
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    # GitHub Actions 会启用 Rich 终端样式；本机默认 NO_COLOR 时也要覆盖该分支。
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(rich_utils, "FORCE_TERMINAL", color)

    text = (_SKILLS / "lwa-fix-docker-build-failure" / "SKILL.md").read_text(encoding="utf-8")
    assert re.search(r"--system-dep(?!s)", text) is None
    assert "--system-deps python3 --system-deps make --system-deps g++" in text
    configure_lines = [
        line for line in text.splitlines() if re.search(r"lwa configure\s+\S", line)
    ]
    assert configure_lines
    flags = {
        flag
        for line in configure_lines
        for flag in re.findall(r"--[a-z0-9]+(?:-[a-z0-9]+)*", line)
    }
    assert flags == {"--system-deps"}
    result = CliRunner().invoke(app, ["configure", "--help"])
    assert result.exit_code == 0, result.output
    help_out = unstyle(result.output)
    assert help_out
    for flag in sorted(flags):
        assert flag in help_out, flag
    assert re.search(r"--system-dep(?!s)", help_out) is None


def test_illegal_serving_mode_still_rejected() -> None:
    """对照：form 分类名不能写入 servingMode。"""
    payload = _deep_merge(_BASE_MANIFEST, {"servingMode": "frontend-static"})
    with pytest.raises(Exception):
        InstanceManifest.model_validate(payload)
