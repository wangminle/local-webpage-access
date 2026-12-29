"""``lwa update`` 工作区热重载测试（IMP-008 / WBS-008.05）。

全部 mock subprocess / manager / daemon / gateway / doctor，避免依赖真实 pip、
不启动真实管理页进程、不要求 Docker。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from local_webpage_access.config import Config, PortPool, load_config
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.updater import (
    UpdateOptions,
    locate_repo,
    migrate_config_defaults,
    run_update,
    sync_skills,
)


# ---- fixtures --------------------------------------------------------------


@pytest.fixture(autouse=True)
def _service_probe_is_ready_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """DEV-166：run_update 重启分支会调 ``_wait_services_ready``（真实最长 30s 轮询）。

    它经 ``_service_ready`` 探测宿主机真实 daemon / gateway / manager——测试环境里
    永远不就绪，会白等满 30s，还会碰宿主机真实服务。默认把探测替换为“已就绪”；
    需要验证未就绪/轮询/超时的用例（如 ``test_wait_services_ready_*``）自行再
    monkeypatch ``_service_ready``，后设置者生效。
    """
    import local_webpage_access.updater as upd

    monkeypatch.setattr(upd, "_service_ready", lambda name, ws, cfg: True)


@pytest.fixture()
def workspace_root(tmp_path: Path) -> Path:
    return tmp_path / "ws"


@pytest.fixture()
def workspace(workspace_root: Path) -> Workspace:
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    # 写一份最小配置，使 require_workspace 能识别
    ws.config_path.write_text(
        "managerPort: 17800\n"
        "managerHost: 127.0.0.1\n"
        "managerEnabled: false\n"
        "portPool:\n"
        "  start: 21000\n"
        "  end: 21050\n"
        "staticGateway: builtin\n",
        encoding="utf-8",
    )
    return ws


@pytest.fixture()
def config(workspace: Workspace) -> Config:
    return load_config(workspace)


@pytest.fixture()
def registry(workspace_root: Path) -> Registry:
    workspace_root.joinpath("registry").mkdir(parents=True, exist_ok=True)
    reg = Registry(workspace_root / "registry" / "local-web.db")
    reg.open()
    yield reg
    reg.close()


def _opts(**kw) -> UpdateOptions:
    """默认关闭 doctor/重启，单测按需开启，避免触发真实 subprocess。"""
    base = dict(
        dry_run=False,
        skip_pip=True,
        sync_skills=False,
        sync_templates=False,
        restart_manager=False,
        restart_daemon=False,
        restart_gateway=False,
        restart_instances=False,
        run_doctor=False,
        review_access=True,
        repo=None,
    )
    base.update(kw)
    return UpdateOptions(**base)


# ---- locate_repo -----------------------------------------------------------


def test_locate_repo_explicit_valid(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname='local-webpage-access'\n")
    assert locate_repo(str(repo)) == repo.resolve()


def test_locate_repo_explicit_missing_pyproject(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="pyproject.toml"):
        locate_repo(str(tmp_path))


def test_locate_repo_rejects_unrelated_python_project(tmp_path: Path) -> None:
    """BUG-306：存在 pyproject.toml 不代表是 LWA 源码根。"""
    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='unrelated-project'\n",
        encoding="utf-8",
    )

    with pytest.raises(FileNotFoundError, match="local-webpage-access"):
        locate_repo(str(tmp_path))


def test_locate_repo_git_fallback_rejects_unrelated_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-306：git 根兜底也必须校验 project.name。"""
    from local_webpage_access import updater

    (tmp_path / "pyproject.toml").write_text(
        "[project]\nname='unrelated-project'\n",
        encoding="utf-8",
    )
    # editable 候选为 tmp_path/src（无 pyproject），强制落到 git 兜底
    fake_here = tmp_path / "src" / "local_webpage_access" / "updater.py"
    fake_here.parent.mkdir(parents=True, exist_ok=True)
    fake_here.write_text("# fake\n", encoding="utf-8")
    monkeypatch.setattr(updater, "__file__", str(fake_here))

    class _Result:
        returncode = 0
        stdout = str(tmp_path) + "\n"

    monkeypatch.setattr(updater.subprocess, "run", lambda *a, **k: _Result())

    assert locate_repo(None) is None


def test_locate_repo_falls_back_to_editable_install() -> None:
    """无 --repo 时应定位到本包的 editable 安装根（含 pyproject.toml）。"""
    repo = locate_repo(None)
    # 在 editable 安装的开发环境下应识别到；wheel 安装时可能为 None，跳过
    if repo is None:
        pytest.skip("非 editable 安装环境，git 兜底也未命中")
    assert (repo / "pyproject.toml").is_file()


# ---- migrate_config_defaults ----------------------------------------------


def test_migrate_config_adds_missing_keys(workspace: Workspace) -> None:
    """配置文件缺字段时补齐，原值保留，并生成 .bak。"""
    # 删掉 staticGatewayPort（IMP-006 引入的新字段），模拟旧配置
    raw = workspace.config_path.read_text(encoding="utf-8")
    assert "staticGatewayPort" not in raw

    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)

    assert "staticGatewayPort" in missing
    assert written is True
    # 备份生成
    assert workspace.config_path.with_suffix(".yml.bak").is_file()
    # 写回后文件含新字段，且原 managerPort 不变
    new_raw = workspace.config_path.read_text(encoding="utf-8")
    assert "staticGatewayPort" in new_raw
    parsed = yaml.safe_load(new_raw)
    assert parsed["managerPort"] == 17800


def test_migrate_config_preserves_comments(workspace: Workspace) -> None:
    """BUG-356：补齐缺失键时保留原文件注释与用户格式。"""
    commented = (
        "# keep-me: workspace comment\n"
        "managerPort: 17800\n"
        "# port pool note\n"
        "portPool:\n"
        "  start: 21000\n"
        "  end: 21050\n"
    )
    workspace.config_path.write_text(commented, encoding="utf-8")
    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)
    assert written is True
    assert missing
    new_raw = workspace.config_path.read_text(encoding="utf-8")
    assert "# keep-me: workspace comment" in new_raw
    assert "# port pool note" in new_raw
    assert "managerPort: 17800" in new_raw
    parsed = yaml.safe_load(new_raw)
    assert parsed["managerPort"] == 17800
    assert "staticGatewayPort" in parsed


def test_migrate_config_noop_when_complete(workspace: Workspace) -> None:
    """配置已含全部字段时不写盘、不备份。"""
    # 用 Config 默认值写一份完整配置
    full = Config(portPool=PortPool(start=21000, end=21050)).model_dump()
    workspace.config_path.write_text(
        yaml.safe_dump(full, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)
    assert missing == []
    assert written is False
    assert not workspace.config_path.with_suffix(".yml.bak").exists()


def test_migrate_config_deep_merges_nested_dict(workspace: Workspace) -> None:
    """嵌套字段部分缺失时深层补齐：用户写的子键保留，缺失子键从默认补全（BUG-056）。

    旧 ``{**defaults, **existing}`` 浅合并会让 ``portPool: {start: ...}`` 整体覆盖
    默认的 ``{start, end}``，导致 ``end`` 在写回文件里丢失。深层合并应保留用户的
    ``start`` 并从默认补齐 ``end``。
    """
    partial = {
        "managerPort": 17800,
        "portPool": {"start": 19000},  # 缺 end；同时缺 staticGatewayPort 触发迁移
    }
    workspace.config_path.write_text(
        yaml.safe_dump(partial, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)

    assert written is True
    assert "staticGatewayPort" in missing  # 触发迁移的顶层缺失键
    parsed = yaml.safe_load(workspace.config_path.read_text(encoding="utf-8"))
    # 用户的 start 保留，end 从默认补齐（深层合并，非整体覆盖）
    assert parsed["portPool"]["start"] == 19000
    assert parsed["portPool"]["end"] == Config().portPool.end


def test_migrate_config_deep_merges_flow_style_nested_dict(workspace: Workspace) -> None:
    """CHK-115：flow-style 嵌套（portPool: {start: …}）缺子键时也须补齐 end。"""
    workspace.config_path.write_text(
        "managerPort: 17800\nportPool: {start: 19000}\n# keep-comment\n",
        encoding="utf-8",
    )
    cfg = load_config(workspace)
    missing, written = migrate_config_defaults(workspace, cfg)

    assert written is True
    assert "staticGatewayPort" in missing
    raw = workspace.config_path.read_text(encoding="utf-8")
    assert "# keep-comment" in raw
    parsed = yaml.safe_load(raw)
    assert parsed["portPool"]["start"] == 19000
    assert parsed["portPool"]["end"] == Config().portPool.end


def test_run_update_migrates_config_via_subprocess(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-357：pip 之后配置迁移须在新进程执行，避免旧 Config 类漏补新字段。"""
    import local_webpage_access.updater as upd

    fake_repo = workspace.root / "repo"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text(
        '[project]\nname = "local-webpage-access"\n', encoding="utf-8"
    )
    monkeypatch.setattr(upd, "locate_repo", lambda e: fake_repo)
    monkeypatch.setattr(
        upd, "run_pip_install", lambda repo: "Successfully installed local-webpage-access"
    )
    monkeypatch.setattr(upd, "sync_skills", lambda ws, force=False: ([], [], []))

    in_process_calls: list[object] = []
    subproc_calls: list[object] = []

    def tracking_in_process(ws, cfg):
        in_process_calls.append((ws, cfg))
        return ["staticGatewayPort"], True

    def tracking_subproc(ws):
        subproc_calls.append(ws)
        return ["staticGatewayPort"], True

    monkeypatch.setattr(upd, "migrate_config_defaults", tracking_in_process)
    monkeypatch.setattr(upd, "run_migrate_config_defaults", tracking_subproc, raising=False)

    report = run_update(
        workspace,
        config,
        registry,
        options=UpdateOptions(
            skip_pip=False,
            sync_skills=False,
            restart_manager=False,
            restart_daemon=False,
            restart_instances=False,
            run_doctor=False,
            review_access=False,
        ),
    )
    assert not in_process_calls, "run_update 不应在同进程直接 migrate_config_defaults"
    assert subproc_calls, "run_update 应走 run_migrate_config_defaults（子进程）"
    step = report.step("migrateConfig")
    assert step is not None
    assert step.status == "ok"


# ---- sync_skills -----------------------------------------------------------


def test_sync_skills_adds_new_files(workspace: Workspace, monkeypatch) -> None:
    """包内 skills 同步到工作区，新增文件计入 added。"""
    # 临时把 bundled skills 指向一个临时目录，造一个确定的新文件
    import local_webpage_access.updater as upd

    fake_bundled = workspace.root / "_fake_skills"
    fake_bundled.mkdir()
    (fake_bundled / "demo-skill").mkdir()
    (fake_bundled / "demo-skill" / "SKILL.md").write_text("hello")
    monkeypatch.setattr(upd, "_BUNDLED_SKILLS", fake_bundled)

    added, updated, skipped = sync_skills(workspace)
    assert "demo-skill/SKILL.md" in added
    assert (workspace.skills / "demo-skill" / "SKILL.md").read_text() == "hello"

    # 第二次同步：内容相同 → skipped
    added2, updated2, skipped2 = sync_skills(workspace)
    assert added2 == []
    assert "demo-skill/SKILL.md" in skipped2


def test_sync_skills_overwrites_stale(workspace: Workspace, monkeypatch) -> None:
    """force=True 时内容变化的文件被覆盖并计入 updated。"""
    import local_webpage_access.updater as upd

    fake_bundled = workspace.root / "_fake_skills"
    (fake_bundled / "s").mkdir(parents=True)
    (fake_bundled / "s" / "SKILL.md").write_text("v2")
    monkeypatch.setattr(upd, "_BUNDLED_SKILLS", fake_bundled)

    # 工作区已有旧版本
    (workspace.skills / "s").mkdir(parents=True)
    (workspace.skills / "s" / "SKILL.md").write_text("v1")

    added, updated, skipped = sync_skills(workspace)
    assert updated == ["s/SKILL.md"]
    assert (workspace.skills / "s" / "SKILL.md").read_text() == "v2"


def test_sync_skills_keeps_user_custom(workspace: Workspace, monkeypatch) -> None:
    """用户自建的自定义 skill 不在 bundled 中时不被删除。"""
    import local_webpage_access.updater as upd

    fake_bundled = workspace.root / "_fake_skills"
    (fake_bundled / "bundled").mkdir(parents=True)
    (fake_bundled / "bundled" / "SKILL.md").write_text("b")
    monkeypatch.setattr(upd, "_BUNDLED_SKILLS", fake_bundled)

    (workspace.skills / "my-custom").mkdir(parents=True)
    (workspace.skills / "my-custom" / "SKILL.md").write_text("mine")

    sync_skills(workspace)
    assert (workspace.skills / "my-custom" / "SKILL.md").read_text() == "mine"


# ---- run_update: dry-run ---------------------------------------------------


# ---- run_update: pip -------------------------------------------------------


def test_pip_success_clears_version_cache(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """pip 成功后调用 resolve_version.cache_clear()，让 version_after 反映新代码。"""
    from local_webpage_access import version_info

    calls = {"pip": False, "cleared": False}

    def fake_pip(repo: Path) -> str:
        calls["pip"] = True
        return "Successfully installed local-webpage-access"

    monkeypatch.setattr("local_webpage_access.updater.run_pip_install", fake_pip)
    # 让 locate_repo 命中一个假源码根
    fake_repo = workspace.root / "repo"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text("[project]\nname='x'\n")
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda explicit: fake_repo)

    # 替换 resolve_version 为带 cache_clear 的替身，验证 run_update 会调用它
    def fake_resolve() -> str:
        return "1.2.3"

    def fake_clear() -> None:
        calls["cleared"] = True

    fake_resolve.cache_clear = fake_clear  # type: ignore[attr-defined]
    monkeypatch.setattr(version_info, "resolve_version", fake_resolve)

    opts = _opts(skip_pip=False, run_doctor=False)
    report = run_update(workspace, config, registry, options=opts)

    assert calls["pip"] is True
    assert calls["cleared"] is True
    pip_step = report.step("pip")
    assert pip_step.status == "ok"
    assert report.version_before == "1.2.3"
    assert report.version_after == "1.2.3"


def test_pip_failure_does_not_block_other_steps(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """pip 失败标记 failed，但后续 sync_skills 仍执行。"""
    monkeypatch.setattr(
        "local_webpage_access.updater.run_pip_install",
        lambda repo: (_ for _ in ()).throw(RuntimeError("pip boom")),
    )
    fake_repo = workspace.root / "repo"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text("x")
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda e: fake_repo)

    # 造一个可同步的 skill
    import local_webpage_access.updater as upd

    fake_bundled = workspace.root / "_skills"
    (fake_bundled / "s").mkdir(parents=True)
    (fake_bundled / "s" / "SKILL.md").write_text("x")
    monkeypatch.setattr(upd, "_BUNDLED_SKILLS", fake_bundled)

    opts = _opts(skip_pip=False, sync_skills=True)
    report = run_update(workspace, config, registry, options=opts)

    assert report.step("pip").status == "failed"
    assert report.step("syncSkills").status == "ok"
    assert report.has_failures is True


# ---- run_update: manager/daemon/gateway restart ---------------------------


def test_run_update_waits_for_import_before_restart_manager(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """导入进行中时，重启 manager 前须等待导入空闲。"""
    calls: list[float] = []

    def fake_wait(ws, *, timeout=180.0, poll=0.25):  # noqa: ARG001
        calls.append(timeout)
        return 0.1

    monkeypatch.setattr("local_webpage_access.updater.wait_until_import_idle", fake_wait)
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: False)

    report = run_update(workspace, config, registry, options=_opts(restart_manager=True))
    assert calls == [180.0]
    assert report.step("restartManager").status == "skipped"


def test_run_update_marks_restart_failed_when_import_still_busy(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """等待导入超时后，restartManager 记 failed，不中断后续步骤。"""
    from local_webpage_access.errors import LwaError

    monkeypatch.setattr(
        "local_webpage_access.updater.wait_until_import_idle",
        lambda *a, **k: (_ for _ in ()).throw(
            LwaError("仍有导入进行中，请稍后再执行 lwa update", code="IMPORT_BUSY")
        ),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    started = {"n": 0}
    monkeypatch.setattr(
        "local_webpage_access.manager_service.stop_manager_internal",
        lambda ws: started.__setitem__("n", started["n"] + 1) or True,
    )

    report = run_update(workspace, config, registry, options=_opts(restart_manager=True))
    step = report.step("restartManager")
    assert step is not None and step.status == "failed"
    assert "导入" in step.message
    assert started["n"] == 0


def test_manager_restart_skipped_when_not_running(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """manager 原本未运行 → 步骤 skipped，不调用 start_manager。"""
    started = {"count": 0}

    def fake_start(ws, cfg, **kw):
        started["count"] += 1
        return 999

    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: False)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)
    monkeypatch.setattr("local_webpage_access.manager_service.start_manager", fake_start)

    opts = _opts(restart_manager=True)
    report = run_update(workspace, config, registry, options=opts)

    step = report.step("restartManager")
    assert step.status == "skipped"
    assert started["count"] == 0


def test_manager_restart_runs_for_legacy_health_without_workspace_root(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-065：旧版 health 无 workspaceRoot 时 update 仍应 restart manager。"""
    from local_webpage_access.manager_service import ManagerState, write_state

    write_state(
        workspace,
        ManagerState(enabled=True, pid=4242, host="0.0.0.0", port=config.managerPort),
    )
    calls = {"stop": 0, "start": 0}

    # 自启动不在管（managed=False）→ 走 stop+start 路径
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service._fetch_health",
        lambda *a, **k: {"ok": True},
    )
    monkeypatch.setattr("local_webpage_access.manager_service.is_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.stop_manager_internal",
        lambda ws: calls.__setitem__("stop", calls["stop"] + 1) or True,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager",
        lambda ws, cfg, **kw: calls.__setitem__("start", calls["start"] + 1) or 888,
    )
    # BUG-451：无 version 字段的旧 health 视为通过
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (True, None),
    )

    report = run_update(workspace, config, registry, options=_opts(restart_manager=True))

    step = report.step("restartManager")
    assert step.status == "ok"
    assert calls["stop"] == 1
    assert calls["start"] == 1


def test_manager_restart_failure_captured(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """manager 重启失败标记 failed，但不中断 doctor 等后续步骤。"""
    # 自启动不在管 → 走 stop+start 路径
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager",
        lambda ws, cfg, **kw: (_ for _ in ()).throw(RuntimeError("start boom")),
    )
    # doctor 也开，验证它仍然执行
    monkeypatch.setattr("local_webpage_access.updater.run_doctor_check", lambda ws, cfg: "ok")

    opts = _opts(restart_manager=True, run_doctor=True)
    report = run_update(workspace, config, registry, options=opts)

    mgr = report.step("restartManager")
    assert mgr.status == "failed"
    assert "pip 已更新" in mgr.message or "start boom" in mgr.message
    assert report.step("doctor").status == "ok"


def test_verify_manager_version_matches(monkeypatch) -> None:
    """BUG-451：health.version 与期望一致时通过。"""
    from local_webpage_access.config import Config
    from local_webpage_access.updater import verify_manager_version

    monkeypatch.setattr(
        "local_webpage_access.manager_service._fetch_health",
        lambda *a, **k: {"ok": True, "version": "V0.7.1"},
    )
    ok, actual = verify_manager_version(Config(), expected="V0.7.1", timeout=0.5)
    assert ok is True
    assert actual == "V0.7.1"


def test_verify_manager_version_mismatch(monkeypatch) -> None:
    """BUG-451：health.version 落后时期望失败。"""
    from local_webpage_access.config import Config
    from local_webpage_access.updater import verify_manager_version

    monkeypatch.setattr(
        "local_webpage_access.manager_service._fetch_health",
        lambda *a, **k: {"ok": True, "version": "V0.6.13"},
    )
    ok, actual = verify_manager_version(Config(), expected="V0.7.1", timeout=0.3)
    assert ok is False
    assert actual == "V0.6.13"


def test_verify_manager_version_legacy_without_field(monkeypatch) -> None:
    """BUG-451：旧版 health 无 version 字段时不阻断。"""
    from local_webpage_access.config import Config
    from local_webpage_access.updater import verify_manager_version

    monkeypatch.setattr(
        "local_webpage_access.manager_service._fetch_health",
        lambda *a, **k: {"ok": True},
    )
    ok, actual = verify_manager_version(Config(), expected="V0.7.1", timeout=0.5)
    assert ok is True
    assert actual is None


def test_manager_restart_retries_then_fails_on_version_mismatch(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-451：版本不一致时再重启一次，仍不一致则 restartManager=failed。"""
    starts = {"n": 0}
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)

    def fake_start(ws, cfg, **kw):
        starts["n"] += 1
        return 1000 + starts["n"]

    monkeypatch.setattr("local_webpage_access.manager_service.start_manager", fake_start)
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (False, "V0.6.13"),
    )
    monkeypatch.setattr("local_webpage_access.updater.run_doctor_check", lambda ws, cfg: "ok")

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, run_doctor=True),
    )
    step = report.step("restartManager")
    assert step is not None and step.status == "failed"
    assert "版本不一致" in step.message
    assert starts["n"] == 2  # 首次 + 重试
    assert report.step("doctor").status == "ok"


def test_manager_restart_stops_orphaned_holder_and_recovers_via_launchd(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    calls = {"restart": 0, "stop": 0, "start": 0, "detached": 0}
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: calls.__setitem__("restart", calls["restart"] + 1)
        or (None, True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_start",
        lambda ws, name: calls.__setitem__("start", calls["start"] + 1)
        or ("已通过自启动单元拉起 manager", True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.autostart.manager_lock_holder_is_orphaned", lambda ws: True
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.stop_manager_internal",
        lambda ws: calls.__setitem__("stop", calls["stop"] + 1) or True,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager",
        lambda *a, **k: calls.__setitem__("detached", calls["detached"] + 1) or 999,
    )
    versions = iter([(False, "V0.9.18"), (False, "V0.9.18"), (True, "V0.9.19")])
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version", lambda *a, **k: next(versions)
    )

    report = run_update(workspace, config, registry, options=_opts(restart_manager=True))

    step = report.step("restartManager")
    assert step is not None and step.status == "ok"
    assert "脱离 launchd 监管" in step.message
    assert "V0.9.19" in step.message
    assert calls == {"restart": 2, "stop": 1, "start": 1, "detached": 0}


def test_manager_restart_does_not_stop_holder_when_orphan_status_unconfirmed(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    calls = {"restart": 0, "stop": 0, "start": 0, "detached": 0}
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: calls.__setitem__("restart", calls["restart"] + 1)
        or (None, True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_start",
        lambda ws, name: calls.__setitem__("start", calls["start"] + 1)
        or (None, True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.autostart.manager_lock_holder_is_orphaned", lambda ws: False
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.stop_manager_internal",
        lambda ws: calls.__setitem__("stop", calls["stop"] + 1) or True,
    )
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager",
        lambda *a, **k: calls.__setitem__("detached", calls["detached"] + 1) or 999,
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (False, "V0.9.18"),
    )

    report = run_update(workspace, config, registry, options=_opts(restart_manager=True))

    step = report.step("restartManager")
    assert step is not None and step.status == "failed"
    assert "版本不一致" in step.message
    assert calls == {"restart": 2, "stop": 0, "start": 0, "detached": 0}


def test_off_on_recovery_hint_preserves_autostart() -> None:
    """BUG-643/647：恢复指引优先协调重启（保留自启），且只恢复目标服务的自启单元。"""
    from local_webpage_access.updater import _off_on_recovery_hint

    for service in ("manager", "daemon", "gateway"):
        hint = _off_on_recovery_hint(service)
        # 优先推荐保留自启状态的监督器协调重启
        assert "`lwa update`" in hint
        # off/on 仍可用，但必须说明它会停用自启动
        assert f"`lwa {service} off`" in hint and f"`lwa {service} on`" in hint
        assert "off 会停用自启动" in hint
        # BUG-647：只恢复目标服务——全局 enable 会顺带启用其他服务的单元
        assert f"`lwa autostart enable --service {service}`" in hint
        assert "不带 --service 会启用全部已安装服务" in hint
        assert "`lwa autostart status`" in hint


def test_manager_restart_failure_hint_keeps_autostart(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-643：restartManager 失败文案不再裸推荐 off/on——须含自启恢复指引与排查入口。"""
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: False)

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True),
    )
    step = report.step("restartManager")
    assert step is not None and step.status == "failed"
    assert "lwa autostart enable" in step.message
    assert "logs/manager.log" in step.message
    assert "lwa update" in step.message


def test_daemon_not_started_when_stopped(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """daemon 原本 stopped → 不被自动开启。"""
    started = {"count": 0}

    def fake_start(ws, cfg, **kw):
        started["count"] += 1
        return 1

    import local_webpage_access.daemon as dmod

    monkeypatch.setattr(dmod, "is_running", lambda ws: False)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: True)
    monkeypatch.setattr(dmod, "start_daemon", fake_start)

    opts = _opts(restart_daemon=True)
    report = run_update(workspace, config, registry, options=opts)

    step = report.step("restartDaemon")
    assert step.status == "skipped"
    assert started["count"] == 0


def test_daemon_restart_via_autostart_when_managed(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-191：自启动在管 daemon 时重启走监督器（managed=True），不 stop+start
    detached，避免 KeepAlive/Restart 拉回与新 spawn 抢锁产生重复 watcher。"""
    import local_webpage_access.daemon as dmod

    calls = {"stop": 0, "start": 0}
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(
        dmod, "stop_daemon_internal", lambda ws: calls.__setitem__("stop", calls["stop"] + 1) or True
    )
    monkeypatch.setattr(
        dmod,
        "start_daemon",
        lambda ws, cfg, **kw: calls.__setitem__("start", calls["start"] + 1) or 555,
    )
    # 自启动接管重启 → managed=True
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: ("已通过自启动单元重启 daemon", True, True),
    )

    report = run_update(workspace, config, registry, options=_opts(restart_daemon=True))
    step = report.step("restartDaemon")
    assert step.status == "ok"
    assert calls["stop"] == 0  # 未走 stop
    assert calls["start"] == 0  # 未走 detached start


def test_daemon_restart_stop_failure_marks_failed(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-192：stop_daemon 返回 False（终止失败）时步骤标 failed，且不 start，
    不再把停止失败报成重启成功。"""
    import local_webpage_access.daemon as dmod

    started = {"n": 0}
    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: False)  # 终止失败
    monkeypatch.setattr(
        dmod,
        "start_daemon",
        lambda ws, cfg, **kw: started.__setitem__("n", started["n"] + 1) or 555,
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )

    report = run_update(workspace, config, registry, options=_opts(restart_daemon=True))
    step = report.step("restartDaemon")
    assert step.status == "failed"
    assert started["n"] == 0  # 终止失败不得 start
    assert "停止失败" in step.message


def test_gateway_restart_via_autostart_when_managed(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-378：Caddy 已运行且由自启动接管时，update 必须重启 gateway 监督器。"""
    caddy_config = config.model_copy(update={"staticGateway": "caddy"})
    calls: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running",
        lambda ws, cfg: True,
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (calls.append(name) or "gateway 已由自启动重启", True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.stop_gateway_internal",
        lambda ws, cfg: pytest.fail("自启动接管时不应手工 stop gateway"),
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.start_gateway",
        lambda ws, cfg, **kw: pytest.fail("自启动接管时不应额外 start gateway"),
    )

    report = run_update(
        workspace,
        caddy_config,
        registry,
        options=UpdateOptions(
            skip_pip=True,
            sync_skills=False,
            restart_manager=False,
            restart_daemon=False,
            restart_gateway=True,
            run_doctor=False,
            review_access=False,
        ),
    )

    assert report.step("restartGateway").status == "ok"
    assert calls == ["gateway"]


def test_gateway_not_started_when_stopped(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """BUG-378：用户主动关闭的 Caddy 不得因 update 被意外拉起。"""
    caddy_config = config.model_copy(update={"staticGateway": "caddy"})
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running",
        lambda ws, cfg: False,
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.start_gateway",
        lambda ws, cfg, **kw: pytest.fail("原本 stopped 的 gateway 不应启动"),
    )

    report = run_update(
        workspace,
        caddy_config,
        registry,
        options=UpdateOptions(
            skip_pip=True,
            sync_skills=False,
            restart_manager=False,
            restart_daemon=False,
            restart_gateway=True,
            run_doctor=False,
            review_access=False,
        ),
    )

    assert report.step("restartGateway").status == "skipped"


def test_run_doctor_check_full_rejects_unready_capability_cache(
    workspace: Workspace, config: Config, monkeypatch
) -> None:
    """BUG-378：Full 更新验收不得只看基础 doctor，Gateway 缓存缺失必须失败。"""

    from local_webpage_access.capability import CapabilityReport
    from local_webpage_access.updater import run_doctor_check

    full_config = config.model_copy(update={"profile": "full"})
    monkeypatch.setattr(
        "local_webpage_access.doctor.run_doctor",
        lambda ws, cfg: SimpleNamespace(overall="ok"),
    )
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **kw: CapabilityReport(
            profile="full",
            overall="unready",
            gateway_access="unknown",
            action="缺少 gateway 能力缓存",
        ),
    )

    with pytest.raises(RuntimeError, match="gatewayAccess=unknown"):
        run_doctor_check(workspace, full_config)


# ---- run_update: restart-instances ----------------------------------------


def _seed_instance(registry: Registry, iid: str, status: str) -> None:
    """直接写一行 instances 记录（绕过完整 manifest，仅用于 restart 过滤测试）。"""
    from datetime import datetime

    now = datetime.now().isoformat()
    registry.upsert_instance(
        {
            "id": iid,
            "name": iid,
            "version": "1",
            "kind": "static",
            "runtime": "shared-static",
            "serving_mode": "shared-static",
            "resource_profile": "tiny",
            "stack_json": "[]",
            "has_database": 0,
            "database_type": None,
            "database_json": None,
            "desired_state": "stopped",
            "status": status,
            "app_path": None,
            "source_zip_path": None,
            "created_at": now,
            "updated_at": now,
            "last_started_at": None,
            "last_health_check_at": None,
            "last_error": None,
        }
    )


def test_restart_instances_skips_building(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """--restart-instances 跳过 building/queued/pending，仅处理可重启状态。"""
    restarted: list[str] = []

    def fake_restart(ws, cfg, reg, iid):
        restarted.append(iid)
        return None

    monkeypatch.setattr("local_webpage_access.lifecycle.restart_instance", fake_restart)

    _seed_instance(registry, "running-1", "running")
    _seed_instance(registry, "stopped-1", "stopped")
    _seed_instance(registry, "building-1", "building")
    _seed_instance(registry, "queued-1", "queued")
    _seed_instance(registry, "pending-1", "pending")

    opts = _opts(restart_instances=True)
    report = run_update(workspace, config, registry, options=opts)

    step = report.step("restartInstances")
    assert step.status == "ok"
    assert set(restarted) == {"running-1", "stopped-1"}
    skipped = step.extra["skipped"]
    assert any("building-1" in s for s in skipped)
    assert any("queued-1" in s for s in skipped)
    assert any("pending-1" in s for s in skipped)


def test_restart_instances_continues_on_single_failure(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """单个实例重启失败不中断后续实例。"""

    def fake_restart(ws, cfg, reg, iid):
        if iid == "bad":
            raise RuntimeError("boom")
        return None

    monkeypatch.setattr("local_webpage_access.lifecycle.restart_instance", fake_restart)
    _seed_instance(registry, "good", "running")
    _seed_instance(registry, "bad", "running")

    opts = _opts(restart_instances=True)
    report = run_update(workspace, config, registry, options=opts)

    step = report.step("restartInstances")
    assert step.status == "failed"  # 有失败
    assert "good" in step.extra["restarted"]
    assert "bad" in step.extra["failed"]


# ---- run_update: doctor + report ------------------------------------------


def test_doctor_step_runs(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    monkeypatch.setattr("local_webpage_access.updater.run_doctor_check", lambda ws, cfg: "warn")
    opts = _opts(run_doctor=True)
    report = run_update(workspace, config, registry, options=opts)

    step = report.step("doctor")
    assert step.status == "ok"
    assert "WARN" in step.message
    assert report.doctor_status == "warn"


def test_report_to_dict_structure(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """JSON 输出草案字段齐全。"""
    opts = _opts(sync_skills=True, run_doctor=True)
    monkeypatch.setattr("local_webpage_access.updater.run_doctor_check", lambda ws, cfg: "ok")
    report = run_update(workspace, config, registry, options=opts)
    d = report.to_dict()

    assert d["workspace"] == str(workspace.root)
    assert "versionBefore" in d and "versionAfter" in d
    assert isinstance(d["steps"], list)
    assert all("name" in s and "status" in s for s in d["steps"])
    assert d["doctorStatus"] == "ok"


def test_format_report_renders(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    from local_webpage_access.updater import format_report

    monkeypatch.setattr("local_webpage_access.updater.run_doctor_check", lambda ws, cfg: "ok")
    opts = _opts(run_doctor=True)
    report = run_update(workspace, config, registry, options=opts)
    text = format_report(report)
    assert "lwa update" in text
    assert "doctor" in text


# ---- IMP-038：升级后 access refresh / review --------------------------------


def test_access_refresh_runs_after_background_restarts(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """038.01：accessRefresh 必须在 restartManager/Daemon 之后执行。"""
    order: list[str] = []

    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda ws, cfg: True)
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)

    def fake_start_mgr(ws, cfg, **kw):
        order.append("restartManager")
        return 4242

    monkeypatch.setattr("local_webpage_access.manager_service.start_manager", fake_start_mgr)
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (True, "V0.7.1"),
    )

    import local_webpage_access.daemon as dmod

    monkeypatch.setattr(dmod, "is_running", lambda ws: True)
    monkeypatch.setattr(dmod, "stop_daemon_internal", lambda ws: True)

    def fake_start_daemon(ws, cfg, **kw):
        order.append("restartDaemon")
        return 5252

    monkeypatch.setattr(dmod, "start_daemon", fake_start_daemon)

    def fake_refresh(ws, cfg, reg):
        order.append("accessRefresh")
        from local_webpage_access.access import RefreshReport

        return RefreshReport(lan_ip="192.168.1.50")

    def fake_review(ws, cfg, reg):
        order.append("accessReview")
        from local_webpage_access.access import AccessReviewReport

        return AccessReviewReport(lan_ip="192.168.1.50")

    monkeypatch.setattr(
        "local_webpage_access.access_workflow.refresh_network_entries",
        fake_refresh,
    )
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.review_access",
        fake_review,
    )

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(
            restart_manager=True,
            restart_daemon=True,
            review_access=True,
        ),
    )
    names = [s.name for s in report.steps]
    assert "accessRefresh" in names
    assert "accessReview" in names
    assert order.index("restartManager") < order.index("accessRefresh")
    assert order.index("restartDaemon") < order.index("accessRefresh")
    assert order.index("accessRefresh") < order.index("accessReview")
    assert report.step("accessRefresh").status == "ok"
    assert report.step("accessReview").status == "ok"


def test_dry_run_never_writes_or_probes_access(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """038.01/验收：dry-run 不调用 refresh/review，也不写盘。"""
    called = {"refresh": 0, "review": 0}

    monkeypatch.setattr(
        "local_webpage_access.access_workflow.refresh_network_entries",
        lambda *a, **k: called.__setitem__("refresh", called["refresh"] + 1),
    )
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.review_access",
        lambda *a, **k: called.__setitem__("review", called["review"] + 1),
    )

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(
            dry_run=True,
            skip_pip=False,
            sync_skills=True,
            restart_manager=True,
            restart_daemon=True,
            run_doctor=True,
            review_access=True,
        ),
    )
    assert called == {"refresh": 0, "review": 0}
    assert all(s.status == "skipped" for s in report.steps)
    refresh = report.step("accessRefresh")
    review = report.step("accessReview")
    assert refresh is not None and refresh.status == "skipped"
    assert review is not None and review.status == "skipped"
    assert "[dry-run]" in (refresh.message or "")


def test_access_refresh_failure_separate_from_pip(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """038.01：refresh 失败记在 accessRefresh，不污染 pip 步骤。"""
    fake_repo = workspace.root / "repo"
    fake_repo.mkdir()
    (fake_repo / "pyproject.toml").write_text("[project]\nname='x'\n")
    monkeypatch.setattr("local_webpage_access.updater.locate_repo", lambda e: fake_repo)
    monkeypatch.setattr(
        "local_webpage_access.updater.run_pip_install",
        lambda repo: "Successfully installed local-webpage-access",
    )

    def boom(*a, **k):
        raise RuntimeError("refresh boom")

    monkeypatch.setattr("local_webpage_access.access_workflow.refresh_network_entries", boom)
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.review_access",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("should not run")),
    )
    # DEV-166：review 抛错会走 0.5+1+2+4s 防抖重试，真实 sleep 白等 7.5s
    monkeypatch.setattr("local_webpage_access.access_workflow.time.sleep", lambda s: None)

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(skip_pip=False, review_access=True),
    )
    assert report.step("pip").status == "ok"
    assert report.step("accessRefresh").status == "failed"
    assert "refresh boom" in report.step("accessRefresh").message
    # refresh 失败时仍可尝试 review（独立分类）；此处 mock 抛错也应独立记录
    assert report.step("accessReview") is not None


def test_access_refresh_retries_only_locked_instances_until_released(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.access import RefreshReport, RefreshedInstance

    calls: list[set[str] | None] = []

    def fake_refresh(ws, cfg, reg, instance_ids=None, *, lan_ip=None):
        assert lan_ip == ("192.168.1.50" if instance_ids is not None else None)
        calls.append(set(instance_ids) if instance_ids is not None else None)
        if instance_ids is None:
            result = RefreshReport(lan_ip="192.168.1.50", skipped=["noport", "busy"])
            result.lock_skipped = ["busy"]
            return result
        return RefreshReport(
            lan_ip="192.168.1.50",
            refreshed=[RefreshedInstance(instance_id="busy", new_host="192.168.1.50")],
        )

    sleeps: list[float] = []
    monkeypatch.setattr(aw, "refresh_network_entries", fake_refresh)
    # 只替换 access_workflow 的时钟，避免同时记录 subprocess 等模块的轮询等待。
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=aw.time.monotonic, sleep=sleeps.append))
    report = run_update(
        workspace, config, registry, options=_opts(review_access=False)
    )

    step = report.step("accessRefresh")
    assert step is not None and step.status == "ok"
    assert calls == [None, {"busy"}]
    assert sleeps == [0.5]
    assert step.extra["accessRefresh"]["lockSkipped"] == []
    assert step.extra["accessRefresh"]["lockRetries"] == 1
    assert step.extra["accessRefresh"]["skipped"] == ["noport"]


def test_access_refresh_reports_partial_when_instance_lock_persists(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.access import RefreshReport

    calls: list[set[str] | None] = []
    clock = {"now": 0.0}

    def fake_refresh(ws, cfg, reg, instance_ids=None, *, lan_ip=None):
        assert lan_ip == ("192.168.1.50" if instance_ids is not None else None)
        calls.append(set(instance_ids) if instance_ids is not None else None)
        result = RefreshReport(lan_ip="192.168.1.50", skipped=["busy"])
        result.lock_skipped = ["busy"]
        return result

    monkeypatch.setattr(aw, "refresh_network_entries", fake_refresh)
    def advance(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=lambda: clock["now"], sleep=advance))
    report = run_update(
        workspace, config, registry, options=_opts(review_access=False)
    )

    step = report.step("accessRefresh")
    assert step is not None and step.status == "warning"
    assert "部分完成" in step.message and "busy" in step.message
    assert calls[0] is None
    assert all(call == {"busy"} for call in calls[1:])
    assert step.extra["accessRefresh"]["lockSkipped"] == ["busy"]
    assert step.extra["accessRefresh"]["lockWaited"] <= 10.0


def test_no_review_access_skips_review_step(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """--no-review-access 时只 refresh，不 review。"""
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.refresh_network_entries",
        lambda *a, **k: __import__(
            "local_webpage_access.access", fromlist=["RefreshReport"]
        ).RefreshReport(lan_ip="10.0.0.1"),
    )
    reviewed = {"n": 0}
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.review_access",
        lambda *a, **k: reviewed.__setitem__("n", reviewed["n"] + 1),
    )
    report = run_update(workspace, config, registry, options=_opts(review_access=False))
    assert report.step("accessRefresh").status == "ok"
    assert report.step("accessReview").status == "skipped"
    assert reviewed["n"] == 0


# ---- issue #5：waitReady（重启后等就绪再做 access/doctor 自检） ---------------


def test_wait_services_ready_polls_until_ready(monkeypatch) -> None:
    """_wait_services_ready：未就绪时按间隔轮询，直到全部就绪。"""
    import time as time_mod

    from local_webpage_access import updater as upd

    clock = {"t": 0.0}
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time_mod, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))

    calls: list[str] = []

    def fake_ready(name, ws, cfg):
        calls.append(name)
        return len(calls) >= 3  # 第 3 次探测才就绪

    monkeypatch.setattr(upd, "_service_ready", fake_ready)

    ready, waited, pending = upd._wait_services_ready(
        None, None, names=["daemon"], poll_interval=0.5
    )
    assert ready is True
    assert pending == []
    assert waited >= 1.0  # 至少 sleep 了两个轮询间隔
    assert len(calls) == 3


def test_wait_services_ready_times_out(monkeypatch) -> None:
    """_wait_services_ready：超时仍未就绪 -> (False, 等待秒数, 未就绪列表)。"""
    import time as time_mod

    from local_webpage_access import updater as upd

    clock = {"t": 0.0}
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(time_mod, "sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
    monkeypatch.setattr(upd, "_service_ready", lambda name, ws, cfg: False)

    ready, waited, pending = upd._wait_services_ready(
        None, None, names=["gateway", "daemon"], timeout=2.0, poll_interval=0.5
    )
    assert ready is False
    assert pending == ["gateway", "daemon"]
    assert waited >= 2.0


def test_update_wait_ready_ok_between_restart_and_access(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """issue #5：等就绪成功 -> waitReady=ok，且排在 restartGateway 之后、accessRefresh 之前。"""
    caddy_config = config.model_copy(update={"staticGateway": "caddy"})
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: ("gateway 已由自启动重启", True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running",
        lambda ws, cfg: True,
    )
    import local_webpage_access.updater as upd

    monkeypatch.setattr(upd, "_wait_services_ready", lambda ws, cfg, names: (True, 0.4, []))
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.refresh_network_entries",
        lambda *a, **k: __import__(
            "local_webpage_access.access", fromlist=["RefreshReport"]
        ).RefreshReport(lan_ip="10.0.0.1"),
    )

    report = run_update(workspace, caddy_config, registry, options=_opts(restart_gateway=True))
    names = [s.name for s in report.steps]
    assert names.index("restartGateway") < names.index("waitReady") < names.index("accessRefresh")
    step = report.step("waitReady")
    assert step.status == "ok"
    assert "0.4s" in step.message and "gateway" in step.message
    assert report.step("accessRefresh").status == "ok"


def test_update_wait_ready_timeout_degrades_to_warning(
    workspace: Workspace, config: Config, registry: Registry, monkeypatch
) -> None:
    """issue #5 / L7：等就绪超时只降级 warning，不阻断后续 access 自检。"""
    caddy_config = config.model_copy(update={"staticGateway": "caddy"})
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: ("gateway 已由自启动重启", True, True),
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.is_gateway_running",
        lambda ws, cfg: True,
    )
    import local_webpage_access.updater as upd

    monkeypatch.setattr(
        upd, "_wait_services_ready", lambda ws, cfg, names: (False, 30.0, list(names))
    )
    monkeypatch.setattr(
        "local_webpage_access.access_workflow.refresh_network_entries",
        lambda *a, **k: __import__(
            "local_webpage_access.access", fromlist=["RefreshReport"]
        ).RefreshReport(lan_ip="10.0.0.1"),
    )

    report = run_update(workspace, caddy_config, registry, options=_opts(restart_gateway=True))
    step = report.step("waitReady")
    assert step is not None
    assert step.status == "warning"
    assert "gateway" in step.message and "doctor" in step.message
    # 等待超时不阻断 access 自检（warning 不算失败）
    assert report.step("accessRefresh").status == "ok"


def test_update_access_review_debounce_absorbs_startup_window(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEV-114：重启后 review 首查 FAIL（容器启动窗口），防抖重试后通过。

    期望：accessReview 步骤 ok、消息注明第 N 次防抖通过；refresh/review 顺序
    不变；真实 sleep 被替换（测试不等待 7.5s）。
    """
    from local_webpage_access.access import AccessReviewReport, InstanceAccessReport
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.updater import run_update

    order: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.manager_service.is_running", lambda ws, cfg: True
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager", lambda ws, cfg: 4242
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (True, "V0.8.2"),
    )

    def fake_refresh(ws, cfg, reg):
        order.append("accessRefresh")
        from local_webpage_access.access import RefreshReport

        return RefreshReport(lan_ip="192.168.1.50")

    monkeypatch.setattr(aw, "refresh_network_entries", fake_refresh)

    def fail_report() -> AccessReviewReport:
        return AccessReviewReport(
            instances=[InstanceAccessReport(instance_id="booting", status="fail")]
        )

    def ok_report() -> AccessReviewReport:
        return AccessReviewReport(
            instances=[InstanceAccessReport(instance_id="booting", status="ok")]
        )

    outcomes = iter([fail_report(), fail_report(), ok_report()])
    review_calls: list[int] = []
    monkeypatch.setattr(
        aw, "review_access", lambda *a, **k: (review_calls.append(1), next(outcomes))[1]
    )
    sleeps: list[float] = []
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=aw.time.monotonic, sleep=sleeps.append))

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=False, review_access=True),
    )

    step = report.step("accessReview")
    assert step is not None
    assert step.status == "ok"
    assert "总体：OK" in step.message
    assert "第 3 次防抖重试后通过" in step.message
    assert step.extra is not None
    assert step.extra.get("accessReviewAttempts") == 3
    assert step.extra.get("accessReviewPassedOnAttempt") == 3
    assert len(review_calls) == 3
    assert sleeps == [0.5, 1.0]
    assert order.index("accessRefresh") == 0  # refresh 先行且仅一次


def test_update_access_review_debounce_reports_persistent_failure(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DEV-114 反向：防抖重试耗尽仍 FAIL → 如实报告并提示 doctor 复核。"""
    from local_webpage_access.access import AccessReviewReport, InstanceAccessReport
    from local_webpage_access import access_workflow as aw
    from local_webpage_access.updater import run_update

    monkeypatch.setattr(
        "local_webpage_access.manager_service.is_running", lambda ws, cfg: True
    )
    monkeypatch.setattr(
        "local_webpage_access.cli._common.coordinated_autostart_restart",
        lambda ws, name: (None, True, False),
    )
    monkeypatch.setattr("local_webpage_access.manager_service.stop_manager_internal", lambda ws: True)
    monkeypatch.setattr(
        "local_webpage_access.manager_service.start_manager", lambda ws, cfg: 4242
    )
    monkeypatch.setattr(
        "local_webpage_access.updater.verify_manager_version",
        lambda *a, **k: (True, "V0.8.2"),
    )
    monkeypatch.setattr(aw, "refresh_network_entries", lambda *a, **k: None)

    def always_fail(*a, **k):
        return AccessReviewReport(
            instances=[InstanceAccessReport(instance_id="dead", status="fail")]
        )

    monkeypatch.setattr(aw, "review_access", always_fail)
    monkeypatch.setattr(aw, "time", SimpleNamespace(monotonic=aw.time.monotonic, sleep=lambda _: None))

    report = run_update(
        workspace,
        config,
        registry,
        options=_opts(restart_manager=True, restart_daemon=False, review_access=True),
    )
    step = report.step("accessReview")
    assert step is not None
    # review 已执行 → 步骤 ok（原语义），但消息如实给出 FAIL 与重试次数
    assert step.status == "ok"
    assert "总体：FAIL" in step.message
    assert "防抖重试 5 次后仍失败" in step.message
    assert "lwa doctor" in step.message
    assert step.extra is not None
    assert step.extra.get("accessReviewAttempts") == 5
    assert step.extra.get("accessReviewPassedOnAttempt") is None


# ---- update_continuation 内部接力入口全分支测试 ------------------------------


def _run_continuation_with_stdin(
    monkeypatch,
    capsys,
    stdin_text: str,
    *,
    env_flag: str | None = "1",
) -> tuple[int, str, str]:
    import io

    from local_webpage_access import update_continuation as uc

    monkeypatch.setattr("sys.stdin", io.StringIO(stdin_text))
    if env_flag is None:
        monkeypatch.delenv("LWA_UPDATE_CONTINUATION", raising=False)
    else:
        monkeypatch.setenv("LWA_UPDATE_CONTINUATION", env_flag)
    with pytest.raises(SystemExit) as exc_info:
        uc.main()
    captured = capsys.readouterr()
    return int(exc_info.value.code), captured.out, captured.err


def test_update_continuation_refuses_bad_json_schema_and_env(monkeypatch, capsys) -> None:
    from local_webpage_access import update_continuation as uc

    code, _, err = _run_continuation_with_stdin(monkeypatch, capsys, "{bad-json")
    assert code == uc.EXIT_REFUSED and "JSON" in err

    code, _, err = _run_continuation_with_stdin(monkeypatch, capsys, "[]")
    assert code == uc.EXIT_REFUSED and "非对象" in err

    code, _, err = _run_continuation_with_stdin(
        monkeypatch, capsys, json.dumps({"schemaVersion": 99})
    )
    assert code == uc.EXIT_REFUSED and "schemaVersion" in err

    code, _, err = _run_continuation_with_stdin(
        monkeypatch, capsys, json.dumps({"schemaVersion": 1}), env_flag=None
    )
    assert code == uc.EXIT_REFUSED and "环境标记" in err


def test_update_continuation_refuses_missing_fd_workspace_and_head_mismatch(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    import os

    from local_webpage_access import update_continuation as uc
    from local_webpage_access import update_source as us

    # 1) 负 FD / 已关闭 FD 拒绝
    code, _, err = _run_continuation_with_stdin(
        monkeypatch,
        capsys,
        json.dumps({"schemaVersion": 1, "repoLockFd": -1, "workspaceLockFd": -1}),
    )
    assert code == uc.EXIT_REFUSED and "未继承更新锁 FD" in err

    r_fd, w_fd = os.pipe()
    os.close(w_fd)
    try:
        code, _, err = _run_continuation_with_stdin(
            monkeypatch,
            capsys,
            json.dumps({"schemaVersion": 1, "repoLockFd": r_fd, "workspaceLockFd": w_fd}),
        )
        assert code == uc.EXIT_REFUSED and "未继承更新锁 FD" in err

        # 2) 缺 workspace / newHead 拒绝
        r2, w2 = os.pipe()
        try:
            code, _, err = _run_continuation_with_stdin(
                monkeypatch,
                capsys,
                json.dumps({"schemaVersion": 1, "repoLockFd": r_fd, "workspaceLockFd": r2}),
            )
            assert code == uc.EXIT_REFUSED and "workspace/newHead" in err

            # 3) repo_root 为 None 或 rev-parse 抛 SourceUpdateError 或 HEAD 不匹配
            payload = {
                "schemaVersion": 1,
                "repoLockFd": r_fd,
                "workspaceLockFd": r2,
                "workspace": str(tmp_path / "ws"),
                "newHead": "abcdef1234567890",
            }
            monkeypatch.setattr("local_webpage_access.version_info._repo_root", lambda: None)
            code, _, err = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(payload))
            assert code == uc.EXIT_REFUSED and "不符" in err

            monkeypatch.setattr("local_webpage_access.version_info._repo_root", lambda: tmp_path)

            def _raise_head(_root):
                raise us.SourceUpdateError("git_missing", "git missing")

            monkeypatch.setattr(us, "_rev_parse_head", _raise_head)
            code, _, err = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(payload))
            assert code == uc.EXIT_REFUSED and "不符" in err

            monkeypatch.setattr(us, "_rev_parse_head", lambda _root: "1111111111111111")
            code, _, err = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(payload))
            assert code == uc.EXIT_REFUSED and "不符" in err
        finally:
            os.close(r2)
            os.close(w2)
    finally:
        os.close(r_fd)


def test_update_continuation_guard_busy_success_and_migrate_failure(
    workspace: Workspace, config: Config, tmp_path: Path, monkeypatch, capsys
) -> None:
    import os

    from local_webpage_access import update_source as us
    from local_webpage_access.updater import StepResult

    new_head = "deadbeef12345678"
    old_head = "1122334455667788"
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    try:
        monkeypatch.setattr("local_webpage_access.version_info._repo_root", lambda: tmp_path)
        monkeypatch.setattr(us, "_rev_parse_head", lambda _root: new_head)
        monkeypatch.setattr("local_webpage_access.version_info.resolve_version", lambda: "V0.10.10")
        base_payload = {
            "schemaVersion": 1,
            "repoLockFd": r1,
            "workspaceLockFd": r2,
            "workspace": str(workspace.root),
            "newHead": new_head,
            "oldHead": old_head,
            "options": {
                "sync_skills": False,
                "unknown_ignored_flag": True,
            },
        }

        # 1) workspace_update_guard 拦截恢复态工作区
        monkeypatch.setattr(
            "local_webpage_access.updater.workspace_update_guard",
            lambda _root: "工作区处于恢复待处理态",
        )
        code, out, _ = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(base_payload))
        ack = json.loads(out.strip())
        assert code == 1 and ack["ok"] is False and ack["codeHead"] == new_head
        assert ack["report"]["steps"][0]["name"] == "workspaceState"

        # 2) Registry.open() 遇锁冲突返回 registryLock 失败回执；非锁异常透传
        monkeypatch.setattr("local_webpage_access.updater.workspace_update_guard", lambda _r: None)
        monkeypatch.setattr(
            "local_webpage_access.registry.Registry.open",
            lambda self: (_ for _ in ()).throw(RuntimeError("database is locked")),
        )
        monkeypatch.setattr(
            "local_webpage_access.updater.registry_busy_message",
            lambda _root, _exc: "注册表正被占用",
        )
        code, out, _ = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(base_payload))
        ack = json.loads(out.strip())
        assert code == 1 and ack["ok"] is False
        assert ack["report"]["steps"][0]["name"] == "registryLock"

        monkeypatch.setattr(
            "local_webpage_access.updater.registry_busy_message", lambda _root, _exc: None
        )
        with pytest.raises(RuntimeError, match="database is locked"):
            _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(base_payload))

        # 3) 正常执行成功路径（过滤 options 未知字段并输出 ok=True 回执）
        monkeypatch.undo()
        monkeypatch.setattr("local_webpage_access.version_info._repo_root", lambda: tmp_path)
        monkeypatch.setattr(us, "_rev_parse_head", lambda _root: new_head)
        monkeypatch.setattr("local_webpage_access.version_info.resolve_version", lambda: "V0.10.10")
        monkeypatch.setattr("local_webpage_access.updater.workspace_update_guard", lambda _r: None)
        monkeypatch.setattr("local_webpage_access.config.load_config", lambda _ws: config)
        captured_opts = []

        def _fake_runtime(_ws, _cfg, _reg, opts, report):
            captured_opts.append(opts)
            report.steps.append(StepResult("migrateConfig", "ok", "已同步"))

        monkeypatch.setattr("local_webpage_access.updater._run_runtime_phase", _fake_runtime)
        code, out, _ = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(base_payload))
        ack = json.loads(out.strip())
        assert code == 0 and ack["ok"] is True
        assert captured_opts and captured_opts[0].sync_skills is False

        # 4) migrateConfig 失败且带 oldHead 时追加人工恢复提示并退出 1
        def _fail_migrate(_ws, _cfg, _reg, _opts, report):
            report.steps.append(StepResult("migrateConfig", "failed", "配置写入失败"))

        monkeypatch.setattr("local_webpage_access.updater._run_runtime_phase", _fail_migrate)
        code, out, _ = _run_continuation_with_stdin(monkeypatch, capsys, json.dumps(base_payload))
        ack = json.loads(out.strip())
        assert code == 1 and ack["ok"] is False
        migrate_msg = ack["report"]["steps"][0]["message"]
        assert "配置写入失败" in migrate_msg and old_head[:8] in migrate_msg
    finally:
        for fd in (r1, w1, r2, w2):
            os.close(fd)
