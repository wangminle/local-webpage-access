"""W09 独立复核 BUG-1257～1271 回归测试。"""

from __future__ import annotations

import json
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from local_webpage_access.config import load_config
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    NetworkConfig,
    ResourceProfile,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_migration import (
    MigrationError,
    execute_migration,
    preview_migration,
    read_journal,
    restore_migration,
)


@pytest.fixture(autouse=True)
def _isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _legacy_workspace(tmp_path: Path, name: str = "legacy-ws") -> Workspace:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    port = _free_port()
    ws.config_path.write_text(
        "# legacy comment\n"
        "staticGateway: builtin\n"
        "staticGatewayPort: 28088\n"
        "managerEnabled: false\n"
        "managerPort: 27800\n"
        "managerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    reg = Registry(ws.db_path)
    reg.open(migrate_schema=False)
    try:
        album = InstanceManifest(
            id="album",
            name="Album",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=port, routeMode="port"),
            network=NetworkConfig(hostPort=port, routeMode="port"),
            sourceKind="folder",
            sourceDirPath="/srv/lwa-source/album",
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        album.save(ws.app_manifest_path("album"))
        (ws.app_data("album")).mkdir(parents=True, exist_ok=True)
        (ws.app_data("album") / "photos.db").write_text("photo-data", encoding="utf-8")
        reg.upsert_from_manifest(album)
    finally:
        reg.close()
    return ws


def _ok_callbacks(events: list[str] | None = None, *, fail_migrate: bool = False):
    def stop_old(info):
        if events is not None:
            events.append("stop_old")
        return True

    def rebuild(project):
        if events is not None:
            events.append(f"rebuild:{project['instanceId']}")
        return None

    def migrate(project):
        if events is not None:
            events.append(f"migrate:{project['instanceId']}")
        if fail_migrate:
            raise RuntimeError("project migrate failed")
        return None

    def start_new(info):
        if events is not None:
            events.append("start_new")
        return True

    def verify(project):
        if events is not None:
            events.append(f"verify:{project['instanceId']}")
        return True

    return {
        "stop_old": stop_old,
        "rebuild_project": rebuild,
        "migrate_project": migrate,
        "start_new": start_new,
        "verify_project": verify,
    }


def _run_complete(ws: Workspace, **extra):
    preview = preview_migration(ws)
    kwargs = _ok_callbacks()
    kwargs.update(extra)
    return execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        **kwargs,
    )


# ---- BUG-1257 C01 -----------------------------------------------------------
def test_c01_digest_stable_when_logs_and_capability_change_then_execute(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    ws.logs.mkdir(parents=True, exist_ok=True)
    (ws.logs / "lwa.log").write_text("line1\n", encoding="utf-8")
    (ws.run / "capability-manager.json").write_text('{"v":1}', encoding="utf-8")

    p1 = preview_migration(ws)
    with (ws.logs / "lwa.log").open("a", encoding="utf-8") as fh:
        fh.write("line2 manager heartbeat\n")
    (ws.run / "capability-manager.json").write_text('{"v":2}', encoding="utf-8")
    p2 = preview_migration(ws)
    assert p1["confirmationDigest"] == p2["confirmationDigest"]

    result = _run_complete(ws)
    assert result["status"] == "completed"


# ---- BUG-1258 C02 -----------------------------------------------------------
def test_c02_migration_start_window_allows_child_process_guard(tmp_path: Path) -> None:
    from local_webpage_access.visibility_runtime import migration_start_window

    ws = _legacy_workspace(tmp_path)
    ws.run.mkdir(parents=True, exist_ok=True)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "in_progress"}), encoding="utf-8"
    )
    script = (
        "import sys\n"
        "from local_webpage_access.config import load_config\n"
        "from local_webpage_access.paths import Workspace\n"
        "from local_webpage_access.visibility_runtime import assert_workspace_startable\n"
        "ws=Workspace(sys.argv[1])\n"
        "try:\n"
        "  print(assert_workspace_startable(ws, load_config(ws)))\n"
        "except Exception as exc:\n"
        "  print('BLOCKED:'+type(exc).__name__)\n"
        "  sys.exit(7)\n"
    )

    def run_child():
        return subprocess.run(
            [sys.executable, "-c", script, str(ws.root)],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )

    outside = run_child()
    assert outside.returncode == 7 and "BLOCKED:" in outside.stdout
    with migration_start_window(ws):
        inside = run_child()
    assert inside.returncode == 0 and "migration_in_progress" in inside.stdout


# ---- BUG-1259 C03 -----------------------------------------------------------
def test_c03_w09_port_suites_grouped_for_parallel_gate() -> None:
    import importlib.util

    path = Path(__file__).with_name("conftest.py")
    spec = importlib.util.spec_from_file_location("lwa_tests_conftest", path)
    assert spec is not None and spec.loader is not None
    conftest = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conftest)
    modules = {
        "test_visibility_migration", "test_visibility_bugfixes", "test_visibility_bugfixes_w1_w5",
        "test_visibility_w09_fixes", "test_visibility_w09_independent_fixes",
        "test_visibility_w09_reopen_fixes",
    }
    assert {conftest._xdist_group_for(name) for name in modules} == {"real-ports"}


# ---- BUG-1260 C04 -----------------------------------------------------------
def test_c04_stopped_instance_verification_requires_port_free(tmp_path: Path) -> None:
    from local_webpage_access.visibility_migration import _default_verify_project

    ws = _legacy_workspace(tmp_path)
    port = int(json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))["static"]["hostPort"])
    manifest = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    manifest["desiredState"] = "stopped"
    manifest["status"] = "stopped"
    ws.app_manifest_path("album").write_text(json.dumps(manifest), encoding="utf-8")
    project = {"instanceId": "album", "newCandidates": {"loopbackUrl": f"http://127.0.0.1:{port}/"}}
    assert _default_verify_project(ws, project) is True
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        assert _default_verify_project(ws, project) is False
    finally:
        sock.close()


def test_c04_port_probe_ignores_time_wait_after_listener_closed() -> None:
    from local_webpage_access.visibility_migration import _timed_tcp_open

    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    port = int(server.getsockname()[1])
    client = socket.create_connection(("127.0.0.1", port), timeout=2)
    accepted, _ = server.accept()
    accepted.close()
    client.close()
    server.close()
    assert _timed_tcp_open(port) is False


# ---- BUG-1261 C05 -----------------------------------------------------------
def test_c05_resume_rechecks_old_listener_after_interruption(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    port = int(json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))["static"]["hostPort"])
    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_ok_callbacks(fail_migrate=True),
        )
    assert read_journal(ws)["status"] == "failed"
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        p2 = preview_migration(ws)
        with pytest.raises(MigrationError) as exc:
            execute_migration(
                ws,
                preview_digest=p2["confirmationDigest"],
                backup_confirmed=True,
                confirm_external_dependencies=True,
                confirm_recovery=True,
                **_ok_callbacks(),
            )
        assert "旧端口" in str(exc.value)
        assert read_journal(ws)["status"] != "completed"
    finally:
        sock.close()


# ---- BUG-1262 C06 -----------------------------------------------------------
def test_c06_resume_and_restore_preserve_new_data_instead_of_deleting(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_ok_callbacks(fail_migrate=True),
        )
    new_file = ws.app_data("album") / "new-after-failure.txt"
    new_file.write_text("keep-me-resume", encoding="utf-8")
    p2 = preview_migration(ws)
    resumed = execute_migration(
        ws,
        preview_digest=p2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **_ok_callbacks(),
    )
    assert resumed["status"] == "completed"
    assert resumed["preservedData"]
    preserved_files = [
        p for rel in resumed["preservedData"] for p in (ws.root / rel).rglob("*") if p.is_file()
    ]
    assert any(p.read_text(encoding="utf-8") == "keep-me-resume" for p in preserved_files)

    # 完成后再写新数据，整套恢复也不得静默删除。
    newer = ws.app_data("album") / "new-after-complete.txt"
    newer.write_text("keep-me-restore", encoding="utf-8")
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert restored["preservedData"]
    restored_files = [
        p for rel in restored["preservedData"] for p in (ws.root / rel).rglob("*") if p.is_file()
    ]
    assert any(p.read_text(encoding="utf-8") == "keep-me-restore" for p in restored_files)
    assert any(p.read_text(encoding="utf-8") == "keep-me-resume" for p in restored_files)


# ---- BUG-1263 C07 -----------------------------------------------------------
def test_c07_migration_reinstalls_autostart_for_new_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart
    from local_webpage_access.autostart import OpResult

    ws = _legacy_workspace(tmp_path)
    autostart.write_manifest(ws, ["daemon", "manager"])
    calls: list[dict] = []

    def fake_uninstall(ws_arg, cfg_arg, *args, **kwargs):
        return OpResult([], True)

    def fake_install(ws_arg, cfg_arg, **kwargs):
        calls.append({"ws": ws_arg, "cfg": cfg_arg, "kwargs": kwargs})
        return SimpleNamespace(services=["daemon", "manager"], enable_ok=True)

    monkeypatch.setattr(autostart, "uninstall", fake_uninstall)
    monkeypatch.setattr(autostart, "install", fake_install)
    preview = preview_migration(ws)
    assert preview["oldAutostart"] == ["daemon", "manager"]
    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        **_ok_callbacks(),
    )
    assert result["status"] == "completed"
    assert len(calls) == 1
    assert calls[0]["kwargs"]["enable"] is True
    assert calls[0]["kwargs"]["with_caddy"] is False
    assert result["autostartInstalled"] == ["daemon", "manager"]


# ---- BUG-1264 C08 -----------------------------------------------------------
def test_c08_manager_pid_alias_match_and_old_port_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import manager_service as ms
    from local_webpage_access.visibility_migration import _assert_old_ports_closed

    real = tmp_path / "real-ws"
    real.mkdir()
    link = tmp_path / "link-ws"
    link.symlink_to(real, target_is_directory=True)
    ws = Workspace(real)

    monkeypatch.setattr(ms, "pid_cmdline_contains", lambda *a, **k: False)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda pid: f"python -m local_webpage_access.manager_service --workspace {link}",
    )
    assert ms._manager_pid_matches(4242, ws) is True

    # PID 身份不匹配但端口仍健康属于本工作区：不得当作已停止。
    ms.write_state(
        ws,
        ms.ManagerState(enabled=True, pid=4242, host="127.0.0.1", port=_free_port()),
    )
    monkeypatch.setattr(ms, "is_pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda pid: "python -m local_webpage_access.manager_service --workspace /other",
    )
    monkeypatch.setattr(ms, "health_matches_workspace", lambda *a, **k: True)
    assert ms.stop_manager_internal(ws) is False

    # 停旧核验覆盖管理端口（即使状态文件存在但 pid 不匹配）。
    ws_gw = _legacy_workspace(tmp_path, "c08-ws")
    port = _free_port()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        (ws_gw.run / "manager.json").write_text("{}", encoding="utf-8")
        with pytest.raises(MigrationError) as exc:
            _assert_old_ports_closed(
                ws_gw,
                [],
                {"managerEnabled": True, "managerPort": port},
                [],
            )
        assert exc.value.code == "old_service_still_running"
    finally:
        sock.close()


# ---- BUG-1265 C09 -----------------------------------------------------------
def test_c09_cli_preview_text_lists_projects_links_and_replacements(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws = _legacy_workspace(tmp_path)
    res = CliRunner().invoke(
        app, ["--workspace", str(ws.root), "workspace", "visibility-migrate-preview"]
    )
    assert res.exit_code in (0, 1)
    assert "项目 album：migrate" in res.stdout
    assert "旧链接：" in res.stdout
    assert "替代地址：http://127.0.0.1:" in res.stdout


# ---- BUG-1266 C10 -----------------------------------------------------------
def test_c10_relocate_preflight_and_verify_block_visibility_recovery(tmp_path: Path) -> None:
    from local_webpage_access import workspace_migrate as wm

    ws = _legacy_workspace(tmp_path)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "failed", "error": "x"}), encoding="utf-8"
    )
    new = tmp_path / "relocated"
    preflight = wm.preflight_migrate(ws.root, new)
    assert preflight.ok is False
    assert any(i.code == "visibility_migration_pending" for i in preflight.blocking)
    dry = wm.run_migrate(ws.root, new, dry_run=True)
    assert dry.ok is False
    actual = wm.run_migrate(ws.root, new, yes=True)
    assert actual.ok is False
    assert ws.root.is_dir() and not new.exists()
    vok, notes = wm.verify_migrate(
        ws, str(ws.root), str(ws.root), wm.MigrateSnapshot()
    )
    assert vok is False
    assert any("可见范围迁移" in n or "恢复阻断态" in n for n in notes)


# ---- BUG-1267 C11 -----------------------------------------------------------
def test_c11_conflict_registry_open_does_not_upgrade_and_locks_mutual(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.config import new_workspace_config_text
    from local_webpage_access.errors import RegistryError
    from local_webpage_access.file_lock import release_exclusive
    from local_webpage_access import update_source as us
    from local_webpage_access.visibility_service import (
        visibility_operation_lock,
    )

    ws = _legacy_workspace(tmp_path, "conflict-ws")
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    before = ws.db_path.read_bytes()
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    assert sqlite3.connect(ws.db_path).execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0] == 8
    assert ws.db_path.read_bytes() == before
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()

    # update workspace 锁与可见范围操作锁互斥（两个方向）。
    lock_dir = tmp_path / "lock-ws"
    (lock_dir / "run").mkdir(parents=True)
    locks = us.acquire_workspace_only_lock(lock_dir)
    try:
        with pytest.raises(Exception) as exc:
            with visibility_operation_lock(Workspace(lock_dir), timeout=0.2):
                pass
        assert "可见范围操作锁" in str(exc.value)
    finally:
        locks.close()
    fd = us.acquire_visibility_operation_lock(lock_dir)
    try:
        with pytest.raises(us.UpdateLockBusy) as busy:
            us.acquire_workspace_only_lock(lock_dir)
        assert busy.value.scope == "visibility"
    finally:
        release_exclusive(fd)
        import os

        os.close(fd)

    # 库锁竞争错误带迁移状态提示。
    status_ws = _legacy_workspace(tmp_path, "busy-ws")
    (status_ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "completed"}), encoding="utf-8"
    )
    original_open = Registry.open

    def locked_open(self, *args, **kwargs):
        raise RegistryError("数据库初始化失败：database is locked")

    monkeypatch.setattr(Registry, "open", locked_open)
    from local_webpage_access import update_flow

    report = update_flow._inline_tail(
        status_ws.root,
        update_flow.UpdateOptions(pull=False, skip_pip=True),
        [],
        update_flow.UpdateReport(str(status_ws.root), None, "1.0", "1.0"),
    )
    monkeypatch.setattr(Registry, "open", original_open)
    step = report.step("registryLock")
    assert step is not None and step.status == "failed"
    assert "locked" in step.message and "completed" in step.message


# ---- BUG-1268 C12 -----------------------------------------------------------
def test_c12_relocate_rebases_gateway_apply_state(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import workspace_migrate as wm
    from local_webpage_access.config import new_workspace_config_text
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state, read_apply_state
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan

    old_root = tmp_path / "old"
    ws = Workspace(tmp_path / "new")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    config = load_config(ws)
    assert config.visibility is not None

    def plan_for(root: Path) -> RoutePlan:
        return RoutePlan(
            workspace_id="ws-1",
            routes=(
                RouteEntry(
                    entry_id="local:album",
                    workspace_id="ws-1",
                    scope="local",
                    access_mode="local",
                    address_family="ipv4",
                    listen_host="127.0.0.1",
                    listen_port=_free_port(),
                    root=str(root / "apps" / "album" / "public"),
                ),
            ),
            policy_revision=1,
        )

    old_plan = plan_for(old_root)
    new_plan = plan_for(ws.root)
    _write_state(
        ws,
        {
            "status": "verified",
            "stage": "verified",
            "block_reuse": False,
            "root": str(old_root),
            "applied_digest": old_plan.digest(),
            "applied_plan": old_plan.to_dict(),
        },
    )
    monkeypatch.setattr(StaticGateway, "_sync_main_config", lambda self: None)
    monkeypatch.setattr(
        "local_webpage_access.visibility_routes.refresh_workspace_route_manifest",
        lambda workspace, cfg, registry: new_plan,
    )
    actions = wm.regenerate_after_move(
        ws, config, snapshot=wm.MigrateSnapshot(), moved_from=old_root
    )
    assert "visibility_apply_state_rebased" in actions
    state = read_apply_state(ws)
    assert state["root"] == str(ws.root.resolve())
    assert state["applied_digest"] == new_plan.digest()
    assert state["applied_plan"]["routes"][0]["root"] == str(
        ws.root / "apps" / "album" / "public"
    )


# ---- BUG-1269 C13 -----------------------------------------------------------
def test_c13_restored_and_interrupted_diagnostics_are_visible(tmp_path: Path) -> None:
    from local_webpage_access.visibility_status import (
        collect_visibility_snapshot,
        format_visibility_snapshot_text,
        migration_journal_diagnostics,
        visibility_doctor_checks,
    )
    from local_webpage_access.visibility_store import (
        MIGRATION_STATE_KEY,
        bind_workspace_host,
        current_host_identity,
    )

    ws = _legacy_workspace(tmp_path)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "restored", "snapshotConsumed": True}), encoding="utf-8"
    )
    diag = migration_journal_diagnostics(ws)
    assert diag and diag["restored"] is True
    assert "已整套回滚" in diag["message"]
    assert "旧服务未自动启动" in diag["message"]
    assert "快照已消费" in diag["message"]
    snapshot = collect_visibility_snapshot(ws, config=load_config(ws), registry=None)
    text = format_visibility_snapshot_text(snapshot)
    assert "迁移状态：" in text and "已整套回滚" in text

    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runner = CliRunner()
    res_status = runner.invoke(app, ["--workspace", str(ws.root), "status"])
    assert res_status.exit_code == 0
    assert "已整套回滚" in res_status.stdout
    res_list = runner.invoke(app, ["--workspace", str(ws.root), "list"])
    assert res_list.exit_code == 0
    assert "已整套回滚" in res_list.stdout
    res_show = runner.invoke(app, ["--workspace", str(ws.root), "access", "show", "album"])
    assert res_show.exit_code == 0
    assert "已整套回滚" in res_show.stdout
    res_show_json = runner.invoke(
        app, ["--workspace", str(ws.root), "access", "show", "album", "--json"]
    )
    assert res_show_json.exit_code == 0
    show_payload = json.loads(res_show_json.stdout)
    assert show_payload["migrationRecovery"]["restored"] is True

    # 中断态：诊断给出下一步命令（doctor/visibility_doctor_checks hint）。
    ws2 = Workspace(tmp_path / "recovery-ws")
    ws2.ensure_workspace_dirs()
    from local_webpage_access.config import new_workspace_config_text

    ws2.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws2.db_path)
    reg.open()
    try:
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (MIGRATION_STATE_KEY, "recovery_required"),
            )
        bind_workspace_host(reg, current_host_identity())
        report = visibility_doctor_checks(ws2, config=load_config(ws2), registry=reg)
    finally:
        reg.close()
    (ws2.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "failed"}), encoding="utf-8"
    )
    diag2 = migration_journal_diagnostics(ws2)
    assert diag2 and diag2["unresolved"] is True
    assert "visibility-migrate-apply" in diag2["hint"]
    assert "visibility-migrate-restore" in diag2["hint"]
    checks = {item["name"]: item for item in report["checks"]}
    assert "workspace_recovery" in checks
    assert "visibility-migrate-apply" in (checks["workspace_recovery"].get("hint") or "")


# ---- BUG-1270 C14 -----------------------------------------------------------
def test_c14_external_bind_not_hashed_or_bound_to_digest(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    external = tmp_path / "external-docs"
    external.mkdir()
    (external / "doc.txt").write_text("v1", encoding="utf-8")
    compose = ws.app_dir("album") / "docker" / "compose.yaml"
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text(
        "services:\n"
        "  app:\n"
        "    image: x\n"
        "    volumes:\n"
        f"      - {external}:/external\n",
        encoding="utf-8",
    )
    p1 = preview_migration(ws)
    album = next(p for p in p1["projects"] if p["instanceId"] == "album")
    assert str(external) in album["externalBindMounts"]
    bind_items = [x for x in album["dataInventory"] if x.get("kind") == "bind-mount"]
    assert bind_items and bind_items[0]["exists"] is True
    assert bind_items[0]["sha256"] is None
    assert not any(x.get("kind") == "bind-mount-file" for x in album["dataInventory"])
    assert not any("doc.txt" in f for f in album["dataFiles"])

    (external / "doc.txt").write_text("v2-changed", encoding="utf-8")
    p2 = preview_migration(ws)
    assert p1["confirmationDigest"] == p2["confirmationDigest"]


# ---- BUG-1271 C15 -----------------------------------------------------------
def test_c15_review_required_blocks_public_until_explicit_review(
    tmp_path: Path,
) -> None:
    from local_webpage_access.config import Config, PortPool
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        InstanceVisibilityPolicy,
        PublicGrant,
        WorkspaceVisibilityPolicy,
    )
    from local_webpage_access.visibility_service import (
        apply_policy_change,
        complete_instance_review,
        preview_instance_policy,
    )
    from local_webpage_access.visibility_store import (
        create_operation,
        ensure_instance_identity,
        get_instance_state,
        list_operations,
    )

    cfg = Config(
        staticGateway="caddy",
        portPool=PortPool(start=21000, end=21050),
        visibility=WorkspaceVisibilityPolicy(
            applicationDefault=ApplicationDefaultPolicy(private=[])
        ),
    )
    db_dir = tmp_path / "cfg-ws"
    db_dir.mkdir()
    reg = Registry(db_dir / "local-web.db")
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=21001),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        reg.upsert_from_manifest(manifest)
        state = ensure_instance_identity(reg, "demo", default_private=["lan"])
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_identities SET operation_stage='review_required' "
                "WHERE instance_id='demo'"
            )
        create_operation(
            reg,
            operation_id="migration-review-demo",
            kind="visibility.review",
            payload={"event": "migration_source_identity_missing", "instance_id": "demo"},
            workspace_id=state["workspace_id"],
            instance_id="demo",
            instance_identity=state["identity"],
            stage="awaiting_review",
            status="pending",
        )

        class StubGateway:
            requires_caddy_binary = False
            supports_visibility_gateway = False

            def apply_visibility(self, plan):
                return {"applied": True, "operation_id": plan["operation_id"]}

            def verify_visibility(self, plan, result):
                return {"ok": True}

            def rollback_visibility(self, plan):
                return {"ok": True, "verified": True, "rolledBack": True}

        gateway = StubGateway()
        public_target = InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        )
        public_binding = {
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 20050,
        }
        blocked = preview_instance_policy(
            reg,
            "demo",
            public_target,
            config=cfg,
            gateway=gateway,
            public_binding=public_binding,
        )
        assert blocked["blocked"] is True
        assert any("review_required" in r for r in blocked["blocked_reasons"])

        # 私网变更不得顺带清掉 review_required 标记。
        private_target = InstanceVisibilityPolicy(private=["lan", "tailscale"], public=None)
        p_priv = preview_instance_policy(reg, "demo", private_target, config=cfg, gateway=gateway)
        assert p_priv["blocked"] is False
        apply_policy_change(
            reg,
            "demo",
            private_target,
            gateway=gateway,
            config=cfg,
            preview_digest=p_priv["confirmation_digest"],
        )
        assert get_instance_state(reg, "demo")["operation_stage"] == "review_required"

        # 明确复核后才能发布公网。
        done = complete_instance_review(reg, "demo", reviewed_by="alice", note="checked")
        assert done["was_review_required"] is True
        assert get_instance_state(reg, "demo")["operation_stage"] == "stable"
        ops = list_operations(reg, instance_id="demo")
        review_ops = [op for op in ops if op["kind"] == "visibility.review"]
        assert review_ops and all(op["status"] == "succeeded" for op in review_ops)
        after = preview_instance_policy(
            reg,
            "demo",
            public_target,
            config=cfg,
            gateway=gateway,
            public_binding=public_binding,
        )
        assert not any("review_required" in r for r in after["blocked_reasons"])
    finally:
        reg.close()


def test_c15_complete_review_cli_clears_review_required(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.config import new_workspace_config_text
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        get_instance_state,
    )

    ws = Workspace(tmp_path / "review-cli-ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=31001),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, "demo", default_private=["lan"])
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_identities SET operation_stage='review_required' "
                "WHERE instance_id='demo'"
            )
    finally:
        reg.close()
    result = CliRunner().invoke(
        app,
        [
            "--workspace",
            str(ws.root),
            "access",
            "complete-review",
            "demo",
            "--reviewed-by",
            "bob",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.stdout
    payload = json.loads(result.stdout)
    assert payload["was_review_required"] is True
    assert payload["operation_stage"] == "stable"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_instance_state(reg, "demo")["operation_stage"] == "stable"
    finally:
        reg.close()
