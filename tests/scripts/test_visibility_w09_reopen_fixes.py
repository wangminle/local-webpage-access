"""W09 验收复开项与逐行复核阻断项回归测试。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.scripts._helpers import free_loopback_ports

from local_webpage_access import visibility_migration as vm
from local_webpage_access.config import load_config
from local_webpage_access.models import (
    ContainerConfig,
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
    _assert_old_ports_closed,
    _inspect_old_runtime_processes,
    _restore_old_autostart,
    _set_loopback_config_fields,
    _timed_tcp_open,
    _tree_fingerprint,
    execute_migration,
    preview_migration,
    read_journal,
    restore_migration,
    snapshot_dir,
)
from local_webpage_access.visibility_store import (
    MIGRATION_STATE_KEY,
    classify_workspace,
    get_workspace_host_identity,
    get_workspace_model_marker,
)


@pytest.fixture(autouse=True)
def _isolated_host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _legacy_workspace(
    tmp_path: Path,
    name: str = "legacy-ws",
    *,
    manager_enabled: bool = True,
    static_gateway: str = "builtin",
    with_compose: bool = True,
    with_album_data: bool = True,
    album_desired: DesiredState = DesiredState.RUNNING,
    album_status: Status = Status.RUNNING,
    album_state: str = "running",
) -> Workspace:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    album_port, api_port, manager_port, gateway_port = free_loopback_ports(4)
    ws.config_path.write_text(
        "# legacy comment\n"
        f"staticGateway: {static_gateway}\n"
        f"staticGatewayPort: {gateway_port}\n"
        f"managerEnabled: {'true' if manager_enabled else 'false'}\n"
        f"managerPort: {manager_port}\n"
        "managerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_sites / "album.conf").write_text(":0 { file_server }\n", encoding="utf-8")
    (ws.static_gateway / "Caddyfile").write_text(
        "import sites/album.conf\n", encoding="utf-8"
    )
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
            static=StaticConfig(hostPort=album_port, routeMode="port"),
            network=NetworkConfig(hostPort=album_port, routeMode="port"),
            sourceKind="folder",
            sourceDirPath="/srv/lwa-source/album",
            desiredState=album_desired,
            status=album_status,
        )
        album.save(ws.app_manifest_path("album"))
        if with_album_data:
            (ws.app_data("album")).mkdir(parents=True, exist_ok=True)
            (ws.app_data("album") / "photos.db").write_text("photo-data", encoding="utf-8")
        if with_compose:
            api = InstanceManifest(
                id="api",
                name="Api",
                version="1",
                kind=Kind.PYTHON,
                runtime=Runtime.DOCKER_COMPOSE,
                servingMode=ServingMode.CONTAINER,
                resourceProfile=ResourceProfile.SMALL,
                container=ContainerConfig(
                    projectName="lwa-api",
                    internalPort=8000,
                    hostPort=api_port,
                    composePath="docker/compose.yaml",
                    dockerfilePath="docker/Dockerfile",
                ),
                network=NetworkConfig(hostPort=api_port),
                sourceKind="folder",
                sourceDirPath="/srv/lwa-source/api",
                desiredState=DesiredState.RUNNING,
                status=Status.RUNNING,
            )
            api.save(ws.app_manifest_path("api"))
            (ws.app_data("api")).mkdir(parents=True, exist_ok=True)
            (ws.app_data("api") / "app.sqlite").write_text("api-data", encoding="utf-8")
            reg.upsert_from_manifest(api)
        reg.upsert_from_manifest(album)
        if album_state == "stopped":
            with reg.txn() as tx:
                tx.execute(
                    "UPDATE instances SET desired_state='stopped', status='stopped' WHERE id='album'"
                )
    finally:
        reg.close()
    return ws


def _callbacks(
    *,
    events: list[str] | None = None,
    verify=None,
    start_new=None,
    migrate=None,
    rebuild=None,
    stop_old=None,
):
    def _stop(info):
        if events is not None:
            events.append("stop_old")
        return True

    def _migrate(project):
        if events is not None:
            events.append(f"migrate:{project['instanceId']}")
        return None

    def _rebuild(project):
        if events is not None:
            events.append(f"rebuild:{project['instanceId']}")
        return None

    def _start(info):
        if events is not None:
            events.append("start_new")
        return True

    def _verify(project):
        if events is not None:
            events.append(f"verify:{project['instanceId']}")
        return True

    return {
        "stop_old": stop_old or _stop,
        "migrate_project": migrate or _migrate,
        "rebuild_project": rebuild or _rebuild,
        "start_new": start_new or _start,
        "verify_project": verify or _verify,
    }


def _interrupt(ws: Workspace, *, failing: str = "api") -> None:
    preview = preview_migration(ws)

    def fail(project):
        if project["instanceId"] == failing:
            raise RuntimeError("simulated build failure")
        return None

    kwargs = _callbacks(rebuild=fail)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    assert read_journal(ws)["status"] == "failed"


def _search_preserved(ws: Workspace, result: dict, content: str) -> bool:
    for rel in result.get("preservedData") or []:
        root = ws.root / rel
        candidates = [root] if root.is_file() else list(root.rglob("*"))
        for path in candidates:
            if path.is_file() and path.read_text(encoding="utf-8", errors="replace") == content:
                return True
    return False


# ---- BUG-1220 ---------------------------------------------------------------
def test_restore_success_journal_failure_rolls_back_without_consuming_and_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    before_config = ws.config_path.read_bytes()
    before_db = ws.db_path.read_bytes()
    real_write = vm._write_journal
    failed_once = {"value": False}

    def flaky_write(ws_arg, payload):
        if payload.get("status") == "restored" and not failed_once["value"]:
            failed_once["value"] = True
            raise OSError("injected journal write failure")
        return real_write(ws_arg, payload)

    monkeypatch.setattr(vm, "_write_journal", flaky_write)
    with pytest.raises(MigrationError):
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert failed_once["value"] is True
    # 回滚成功：现用配置/数据库仍为迁移后版本，未被删除。
    assert ws.config_path.read_bytes() == before_config
    assert ws.db_path.read_bytes() == before_db
    assert load_config(ws).visibility is not None
    journal = read_journal(ws)
    assert not journal.get("snapshotConsumed")
    assert journal["status"] in ("rolled_back_pending", "restore_failed")
    assert snapshot_dir(ws).is_dir()

    monkeypatch.setattr(vm, "_write_journal", real_write)
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert (ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "api-data"
    assert load_config(ws).visibility is None


def test_restore_snapshot_cleanup_failure_does_not_rollback_restored_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    snap = snapshot_dir(ws)
    real_rmtree = shutil.rmtree

    def flaky_rmtree(path, *args, **kwargs):
        if Path(path) == snap:
            raise OSError("snapshot busy")
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(vm.shutil, "rmtree", flaky_rmtree)
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert restored["cleanupWarnings"]
    assert load_config(ws).visibility is None
    assert (ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "api-data"
    journal = read_journal(ws)
    assert journal["status"] == "restored"
    assert journal.get("snapshotConsumed") is True


# ---- BUG-1238 ---------------------------------------------------------------
def test_restore_preserves_app_logs_unmanaged_files_and_no_snapshot_data(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path, with_album_data=False)
    audit = ws.app_dir("album") / "logs" / "audit.log"
    audit.parent.mkdir(parents=True, exist_ok=True)
    audit.write_text("old-audit-log", encoding="utf-8")
    _interrupt(ws)
    notes = ws.app_dir("album") / "notes.txt"
    notes.write_text("user-notes", encoding="utf-8")
    extra = ws.app_dir("album") / "extra" / "keep.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("unmanaged-extra", encoding="utf-8")
    new_data = ws.app_data("album") / "new-after-snapshot.txt"
    new_data.parent.mkdir(parents=True, exist_ok=True)
    new_data.write_text("new-no-snapshot-data", encoding="utf-8")

    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert audit.read_text(encoding="utf-8") == "old-audit-log"
    assert _search_preserved(ws, restored, "user-notes")
    assert _search_preserved(ws, restored, "unmanaged-extra")
    assert _search_preserved(ws, restored, "new-no-snapshot-data")


# ---- BUG-1285 ---------------------------------------------------------------
def test_restore_autostart_exact_services_without_enable_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart
    from local_webpage_access.autostart import OpResult

    ws = _legacy_workspace(tmp_path)
    autostart.write_manifest(ws, ["daemon"])
    captured: list[dict] = []

    def fake_uninstall(ws_arg, cfg_arg, *args, **kwargs):
        return OpResult([], True)

    def fake_install(ws_arg, cfg_arg, **kwargs):
        captured.append(kwargs)
        return SimpleNamespace(services=list(kwargs.get("services") or []), enable_ok=True)

    monkeypatch.setattr(autostart, "uninstall", fake_uninstall)
    monkeypatch.setattr(autostart, "install", fake_install)
    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(start_new=lambda info: False),
        )
    captured.clear()
    restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert len(captured) == 1
    kwargs = captured[0]
    assert kwargs["services"] == ["daemon"]
    assert kwargs["enable"] is False
    assert kwargs["linger"] is False
    assert kwargs["with_caddy"] is False


def test_restore_old_autostart_missing_actual_service_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path)
    monkeypatch.setattr(
        autostart,
        "install",
        lambda *a, **k: SimpleNamespace(services=[], enable_ok=True),
    )
    manifest = {"paths": {"autostartServices": ["daemon"]}}
    with pytest.raises(MigrationError) as exc:
        _restore_old_autostart(ws, manifest)
    assert exc.value.code == "autostart_restore_failed"


# ---- BUG-1237 ---------------------------------------------------------------
def test_restore_blocks_when_target_port_still_listening(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    data = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    port = int(data["static"]["hostPort"])
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        with pytest.raises(MigrationError) as exc:
            restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
        assert exc.value.code == "restore_target_port_busy"
        assert load_config(ws).visibility is not None
        assert read_journal(ws)["status"] != "restored"
    finally:
        sock.close()
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True


# ---- BUG-1228 / P1#8 --------------------------------------------------------
def test_migration_start_window_uses_short_file_not_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.visibility_runtime import (
        MIGRATION_START_WINDOW_FILE,
        migration_start_allowed,
        migration_start_window,
    )

    ws = _legacy_workspace(tmp_path)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "in_progress"}), encoding="utf-8"
    )
    assert "LWA_MIGRATION_START_WORKSPACES" not in os.environ
    script = (
        "import os,sys\n"
        "from local_webpage_access.config import load_config\n"
        "from local_webpage_access.paths import Workspace\n"
        "from local_webpage_access.visibility_runtime import assert_workspace_startable\n"
        "ws=Workspace(sys.argv[1])\n"
        "env=os.environ.get('LWA_MIGRATION_START_WORKSPACES')\n"
        "try:\n"
        "  result=assert_workspace_startable(ws, load_config(ws))\n"
        "  print(f'OK:{result}:ENV={env}')\n"
        "except Exception as exc:\n"
        "  print('BLOCKED:'+type(exc).__name__+f':ENV={env}')\n"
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

    with migration_start_window(ws):
        assert (ws.run / MIGRATION_START_WINDOW_FILE).is_file()
        inside = run_child()
    assert inside.returncode == 0
    assert "migration_in_progress" in inside.stdout
    assert "ENV=None" in inside.stdout
    assert "LWA_MIGRATION_START_WORKSPACES" not in os.environ
    assert not (ws.run / MIGRATION_START_WINDOW_FILE).exists()
    outside = run_child()
    assert outside.returncode == 7

    # 过期或父进程已死的窗口文件不被信任。
    window = ws.run / MIGRATION_START_WINDOW_FILE
    window.write_text(
        json.dumps(
            {
                "workspaceRoot": str(ws.root.resolve()),
                "ownerPid": os.getpid(),
                "expiresAt": time.time() - 1,
            }
        ),
        encoding="utf-8",
    )
    assert migration_start_allowed(ws) is False
    window.write_text(
        json.dumps(
            {
                "workspaceRoot": str(ws.root.resolve()),
                "ownerPid": 999999,
                "expiresAt": time.time() + 600,
            }
        ),
        encoding="utf-8",
    )
    assert migration_start_allowed(ws) is False
    window.unlink()


# ---- BUG-1234 ---------------------------------------------------------------
def test_old_config_recovery_blocks_all_startup_entries(tmp_path: Path) -> None:
    from local_webpage_access.daemon import _main as daemon_main  # noqa: F401
    from local_webpage_access.errors import LifecycleError
    from local_webpage_access.gateway_service import start_gateway
    from local_webpage_access.lifecycle import start_instance
    from local_webpage_access.manager_api import run_manager
    from local_webpage_access.manager_service import start_manager
    from local_webpage_access.visibility_policy import VisibilityBlockedError

    ws = _legacy_workspace(tmp_path)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "failed", "steps": []}), encoding="utf-8"
    )
    config = load_config(ws)
    assert config.visibility is None
    assert classify_workspace(ws.root) == "recovery_required"

    with pytest.raises(VisibilityBlockedError):
        run_manager(ws, config)
    with pytest.raises(LifecycleError):
        start_manager(ws, config)

    reg = Registry(ws.db_path)
    reg.open(migrate_schema=False)
    try:
        with pytest.raises(VisibilityBlockedError):
            start_instance(ws, config, reg, "album")
    finally:
        reg.close()

    with pytest.raises(LifecycleError):
        start_gateway(ws, config)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "local_webpage_access.daemon",
            "--workspace",
            str(ws.root),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 1


# ---- BUG-1235 / P0#4 --------------------------------------------------------
def test_resume_after_start_verify_failure_reruns_start_and_skips_old_port_deadlock(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    calls = {"start": 0, "verify": 0, "verify_management": 0}
    first_verify = {"value": True}

    def start_new(info):
        calls["start"] += 1
        return True

    def verify(project):
        calls["verify"] += 1
        if project["instanceId"] == "album" and first_verify["value"]:
            first_verify["value"] = False
            return False
        return True

    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(start_new=start_new, verify=verify),
        )
    journal = read_journal(ws)
    assert journal["status"] == "failed"
    assert calls["start"] == 1
    data = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    port = int(data["static"]["hostPort"])
    new_file = ws.app_data("album") / "new-after-verify.txt"
    new_file.write_text("keep-after-verify", encoding="utf-8")
    # 模拟上次 start_new 已拉起新版服务占用项目端口。
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        preview2 = preview_migration(ws)
        resumed = execute_migration(
            ws,
            preview_digest=preview2["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            confirm_recovery=True,
            **_callbacks(start_new=start_new, verify=verify),
        )
        assert resumed["status"] == "completed"
        assert calls["start"] == 2
        assert calls["verify"] >= 3
        assert new_file.read_text(encoding="utf-8") == "keep-after-verify"
    finally:
        sock.close()


def test_resume_project_failure_preserves_new_data_when_snapshot_has_no_data(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path, with_album_data=False)
    preview = preview_migration(ws)
    wrote = {"value": False}

    def fail_migrate(project):
        if project["instanceId"] == "album":
            data_dir = ws.app_data("album")
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "new.txt").write_text("keep-during-failure", encoding="utf-8")
            wrote["value"] = True
            raise RuntimeError("simulated migrate failure")
        return None

    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(migrate=fail_migrate),
        )
    assert wrote["value"] is True
    new_file = ws.app_data("album") / "new.txt"
    assert new_file.read_text(encoding="utf-8") == "keep-during-failure"
    preview2 = preview_migration(ws)
    resumed = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **_callbacks(),
    )
    assert resumed["status"] == "completed"
    assert new_file.is_file()
    assert new_file.read_text(encoding="utf-8") == "keep-during-failure"


# ---- BUG-1226 / P1#10 -------------------------------------------------------
def test_stopped_static_stays_stopped_in_default_migration(tmp_path: Path) -> None:
    ws = _legacy_workspace(
        tmp_path,
        with_compose=False,
        with_album_data=False,
        manager_enabled=False,
        album_desired=DesiredState.STOPPED,
        album_status=Status.STOPPED,
        album_state="stopped",
    )
    manifest_data = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    port = int(manifest_data["static"]["hostPort"])
    preview = preview_migration(ws)
    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
    )
    assert result["status"] == "completed"
    after = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    assert after["desiredState"] == "stopped"
    assert after["status"] == "stopped"
    assert _timed_tcp_open(port) is False


# ---- Step4/5 order + no-Caddy fallback / P0#2 -------------------------------
def test_default_migration_no_caddy_fallback_and_keeps_new_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import static_gateway as sg
    from local_webpage_access import visibility_runtime as vr
    from local_webpage_access.static_gateway import StaticGateway

    ws = _legacy_workspace(
        tmp_path,
        with_compose=False,
        with_album_data=False,
        manager_enabled=False,
        static_gateway="caddy",
        album_desired=DesiredState.RUNNING,
        album_status=Status.RUNNING,
    )
    (ws.app_current("album")).mkdir(parents=True, exist_ok=True)
    (ws.app_current("album") / "index.html").write_text(
        "<h1>hello-no-caddy</h1>", encoding="utf-8"
    )
    manifest_data = json.loads(ws.app_manifest_path("album").read_text(encoding="utf-8"))
    port = int(manifest_data["static"]["hostPort"])
    monkeypatch.setattr(vr, "caddy_available", lambda: False)
    monkeypatch.setattr(sg.shutil, "which", lambda name: None)
    preview = preview_migration(ws)
    try:
        result = execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
        )
        assert result["status"] == "completed"
        # Step5 清除旧路由必须早于 Step4，不得删掉新生成的站点配置。
        assert (ws.static_sites / "album.conf").is_file()
        assert _timed_tcp_open(port) is True
    finally:
        StaticGateway(ws, load_config(ws)).stop_all_builtin()


# ---- BUG-1230 ---------------------------------------------------------------
def test_fingerprint_covers_current_and_public_deployed_content(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    base_fp = _tree_fingerprint(ws)
    current = ws.app_current("album")
    current.mkdir(parents=True, exist_ok=True)
    (current / "index.html").write_text("v1-current", encoding="utf-8")
    fp_current = _tree_fingerprint(ws)
    assert fp_current != base_fp
    public = ws.app_public("album")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("v1-public", encoding="utf-8")
    fp_public = _tree_fingerprint(ws)
    assert fp_public != fp_current
    preview2 = preview_migration(ws)
    assert preview2["confirmationDigest"] != preview["confirmationDigest"]
    (public / "index.html").write_text("v2-public", encoding="utf-8")
    assert _tree_fingerprint(ws) != fp_public


# ---- BUG-1224 ---------------------------------------------------------------
def test_port_probe_detects_ipv6_and_manager_port_without_pid_state(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    try:
        sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock6.bind(("::1", 0))
        sock6.listen(1)
    except OSError:
        sock6 = None
    if sock6 is not None:
        port6 = int(sock6.getsockname()[1])
        try:
            assert _timed_tcp_open(port6) is True
        finally:
            sock6.close()
        assert _timed_tcp_open(port6) is False

    port = free_loopback_ports(1)[0]
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        # 没有 manager.json / PID 状态也必须发现配置的管理端口仍被占用。
        with pytest.raises(MigrationError) as exc:
            _assert_old_ports_closed(
                ws,
                [],
                {"managerEnabled": True, "managerPort": port, "managerHost": "127.0.0.1"},
                [],
            )
        assert exc.value.code == "old_service_still_running"
    finally:
        sock.close()


# ---- P1#12 ------------------------------------------------------------------
def test_loopback_fields_handle_long_comments_flow_and_document_end(
    tmp_path: Path,
) -> None:
    import yaml

    ws = Workspace(tmp_path / "cfg-ws")
    ws.ensure_workspace_dirs()
    comments = "".join(f"# comment {i}\n" for i in range(10))
    ws.config_path.write_text(
        comments + '{"staticGateway": "builtin", "managerPort": 27800}\n',
        encoding="utf-8",
    )
    _set_loopback_config_fields(ws)
    saved = load_config(ws)
    assert saved.managerHost == "127.0.0.1"
    assert saved.instanceBindHost == "127.0.0.1"
    assert isinstance(yaml.safe_load(ws.config_path.read_text(encoding="utf-8")), dict)

    ws2 = Workspace(tmp_path / "doc-end-ws")
    ws2.ensure_workspace_dirs()
    ws2.config_path.write_text(
        "staticGateway: builtin\nmanagerPort: 27800\n...\n", encoding="utf-8"
    )
    _set_loopback_config_fields(ws2)
    raw2 = yaml.safe_load(ws2.config_path.read_text(encoding="utf-8"))
    assert raw2["managerHost"] == "127.0.0.1"
    assert raw2["instanceBindHost"] == "127.0.0.1"
    assert raw2["managerPort"] == 27800

    ws3 = Workspace(tmp_path / "flow-comment-ws")
    ws3.ensure_workspace_dirs()
    ws3.config_path.write_text(
        comments
        + "{staticGateway: builtin, managerPort: 27800, managerHost: 0.0.0.0, "
        "instanceBindHost: 0.0.0.0}\n",
        encoding="utf-8",
    )
    _set_loopback_config_fields(ws3)
    saved3 = load_config(ws3)
    assert saved3.managerHost == "127.0.0.1"
    assert saved3.instanceBindHost == "127.0.0.1"


# ---- P1#11 ------------------------------------------------------------------
def test_wal_resume_after_step3_and_nonrecovery_confirm_does_not_bypass(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    conn = sqlite3.connect(str(ws.db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE IF NOT EXISTS wal_probe(value TEXT)")
    conn.execute("INSERT INTO wal_probe(value) VALUES ('resume-wal')")
    conn.commit()
    try:
        p2 = preview_migration(ws)
        assert any("wal_active" in r for r in p2["blockingReasons"])
        resumed = execute_migration(
            ws,
            preview_digest=p2["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            confirm_recovery=True,
            **_callbacks(),
        )
        assert resumed["status"] == "completed"
    finally:
        conn.close()

    ws2 = _legacy_workspace(tmp_path, "alias-ws", with_compose=False)
    (ws2.static_aliases / "album.conf").write_text(
        "handle_path /legacy-alias/* { respond `old` }\n", encoding="utf-8"
    )
    preview = preview_migration(ws2)
    assert any("旧别名" in reason for reason in preview["blockingReasons"])
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws2,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_recovery=True,
            confirm_external_dependencies=False,
            **_callbacks(),
        )
    assert exc.value.code == "blocked"


# ---- P2: Compose long syntax / alt filename ----------------------------------
def test_compose_long_syntax_volumes_named_volumes_and_alt_filename(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    compose = ws.app_docker("api") / "compose.yaml"
    if compose.exists():
        compose.unlink()
    alt = ws.app_docker("api") / "docker-compose.yml"
    alt.parent.mkdir(parents=True, exist_ok=True)
    external = tmp_path / "long-bind-ext"
    external.mkdir()
    alt.write_text(
        "services:\n"
        "  app:\n"
        "    image: x\n"
        "    volumes:\n"
        "      - type: bind\n"
        f"        source: {external}\n"
        "        target: /external\n"
        "      - type: volume\n"
        "        source: long-named\n"
        "        target: /cache\n"
        "      - type: volume\n"
        "        source: unused-declared\n"
        "        target: /extra\n"
        "volumes:\n"
        "  long-named: {}\n"
        "  unused-declared: {}\n",
        encoding="utf-8",
    )
    preview = preview_migration(ws)
    api = next(p for p in preview["projects"] if p["instanceId"] == "api")
    assert str(external) in api["externalBindMounts"]
    assert "long-named" in api["dockerVolumes"]
    assert "unused-declared" in api["dockerVolumes"]
    assert "docker-volume:long-named" in api["dataFiles"]
    assert f"bind-mount:{external}" in api["dataFiles"]


# ---- P2: aliases isolation / healthUrl risk ---------------------------------
def test_old_aliases_are_instance_scoped_and_health_url_not_external_risk(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    (ws.static_aliases / "album.conf").write_text(
        "handle_path /album-old/* { respond `a` }\n", encoding="utf-8"
    )
    (ws.static_aliases / "api.conf").write_text(
        "handle_path /api-old/* { respond `b` }\n", encoding="utf-8"
    )
    preview = preview_migration(ws)
    by_id = {p["instanceId"]: p for p in preview["projects"]}
    assert by_id["album"]["oldAliases"] == ["album-old"]
    assert by_id["api"]["oldAliases"] == ["api-old"]

    ws2 = _legacy_workspace(tmp_path, "health-ws", with_compose=False)
    m = ws2.app_manifest_path("album")
    data = json.loads(m.read_text(encoding="utf-8"))
    port = data["network"]["hostPort"]
    data["network"]["healthUrl"] = f"http://127.0.0.1:{port}/api/health"
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    preview2 = preview_migration(ws2)
    album = next(p for p in preview2["projects"] if p["instanceId"] == "album")
    assert album["externalProxyRisk"] != "unknown"
    assert not any("/api/health" in link for link in album["externalRouteLinks"])


# ---- P2: Step7 host identity before single transaction ----------------------
def test_step7_host_mismatch_writes_no_completed_or_model_marker(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(
        tmp_path,
        with_compose=False,
        with_album_data=False,
        manager_enabled=False,
        album_desired=DesiredState.STOPPED,
        album_status=Status.STOPPED,
        album_state="stopped",
    )

    def verify(project):
        reg = Registry(ws.db_path)
        reg.open(migrate_schema=False)
        try:
            with reg.txn() as tx:
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    ("visibility_host_identity", "different-host"),
                )
        finally:
            reg.close()
        return True

    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(verify=verify),
        )
    reg = Registry(ws.db_path)
    reg.open(migrate_schema=False)
    try:
        row = reg._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?", (MIGRATION_STATE_KEY,)
        )
        assert row is None or str(row["value"]) != "completed"
        assert get_workspace_model_marker(reg) is None
        assert get_workspace_host_identity(reg) == "different-host"
    finally:
        reg.close()


# ---- P1#9 -------------------------------------------------------------------
def test_pre_snapshot_stop_failure_can_retry_fresh_with_confirm_recovery(
    tmp_path: Path,
) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)

    def boom(info):
        raise RuntimeError("stop old failed")

    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(stop_old=boom),
        )
    assert read_journal(ws)["status"] == "failed"
    assert not (ws.root / "run" / "visibility-migration-snapshot").exists()
    assert classify_workspace(ws.root) == "recovery_required"
    preview2 = preview_migration(ws)
    result = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **_callbacks(),
    )
    assert result["status"] == "completed"


def test_rolled_back_pending_retry_restore_preserves_modified_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    real_copytree = shutil.copytree

    def flaky_copytree(src, dst, *args, **kwargs):
        if Path(dst).name == "data":
            raise OSError("injected copy failure")
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", flaky_copytree)
    with pytest.raises(MigrationError):
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert read_journal(ws)["status"] == "rolled_back_pending"
    monkeypatch.setattr(shutil, "copytree", real_copytree)
    modified = ws.app_data("album") / "modified-after-rollback.txt"
    modified.write_text("after-rollback", encoding="utf-8")
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert _search_preserved(ws, restored, "after-rollback")
    assert (ws.app_data("album") / "photos.db").read_text(encoding="utf-8") == "photo-data"


# ---- P1#7 -------------------------------------------------------------------
def test_readonly_classification_reads_wal_without_shm_sidecar(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path, with_compose=False)
    src_dir = tmp_path / "wal-src"
    src_dir.mkdir()
    src_db = src_dir / "registry.db"
    conn = sqlite3.connect(str(src_db))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE workspace_meta(key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "INSERT INTO workspace_meta(key, value) VALUES (?, ?)",
        (MIGRATION_STATE_KEY, "recovery_required"),
    )
    conn.commit()
    try:
        shutil.copy2(src_db, ws.db_path)
        shutil.copy2(src_db.with_name("registry.db-wal"), ws.db_path.with_name(
            ws.db_path.name + "-wal"
        ))
        shm = ws.db_path.with_name(ws.db_path.name + "-shm")
        if shm.exists():
            shm.unlink()
        assert classify_workspace(ws.root) == "recovery_required"
    finally:
        conn.close()


# ---- P2: PID cmdline identity ------------------------------------------------
def test_old_runtime_process_rejects_reused_unrelated_pid(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    (ws.run / "manager.json").write_text(
        json.dumps({"pid": os.getpid(), "enabled": True}), encoding="utf-8"
    )
    running, _ = _inspect_old_runtime_processes(ws)
    assert not any(item["service"] == "manager" for item in running)


# ---- BUG-1228: real child manager must not deadlock on operation lock --------
def test_migration_with_real_manager_child_does_not_deadlock(
    tmp_path: Path,
) -> None:
    from local_webpage_access.manager_service import stop_manager_internal
    from local_webpage_access.static_gateway import StaticGateway

    ws = _legacy_workspace(
        tmp_path,
        with_compose=False,
        with_album_data=False,
        manager_enabled=True,
        album_desired=DesiredState.RUNNING,
        album_status=Status.RUNNING,
    )
    (ws.app_current("album")).mkdir(parents=True, exist_ok=True)
    (ws.app_current("album") / "index.html").write_text(
        "<h1>manager-lock-chain</h1>", encoding="utf-8"
    )
    preview = preview_migration(ws)
    try:
        result = execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
        )
        assert result["status"] == "completed"
        from local_webpage_access.manager_service import health_ok

        cfg = load_config(ws)
        assert health_ok("127.0.0.1", cfg.managerPort, timeout=2.0)
    finally:
        try:
            stop_manager_internal(ws)
        except Exception:  # noqa: BLE001
            pass
        try:
            StaticGateway(ws, load_config(ws)).stop_all_builtin()
        except Exception:  # noqa: BLE001
            pass


# ---- P1#13: Docker unavailable fails closed for active containers ------------
def test_stop_workspace_services_fails_closed_when_docker_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import docker_runtime

    ws = _legacy_workspace(tmp_path)
    monkeypatch.setattr(
        docker_runtime.DockerRuntime, "is_available", staticmethod(lambda: False)
    )
    assert vm._stop_workspace_services(ws, stop_containers=True) is False


def test_restore_preserve_failure_does_not_delete_live_data(tmp_path, monkeypatch):

    ws = _legacy_workspace(tmp_path)
    _interrupt(ws)
    paths = [ws.app_data(iid) / "uncommitted.txt" for iid in ("album", "api")]
    for p in paths:
        p.write_text("changed", encoding="utf-8")
    original = shutil.move
    calls = []

    def fail_second_move(source, destination, *args, **kwargs):
        if vm.PRESERVED_DATA_DIR in Path(destination).parts:
            calls.append(destination)
            if len(calls) == 2:
                raise OSError("cannot preserve data")
        return original(source, destination, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "move", fail_second_move)
        with pytest.raises(MigrationError, match="cannot preserve data"):
            restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert len(calls) == 2
    assert not read_journal(ws).get("snapshotConsumed")
    assert all(p.read_text(encoding="utf-8") == "changed" for p in paths)
    result = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert _search_preserved(ws, result, "changed")


def test_restore_rejects_unrequested_autostart_services(tmp_path, monkeypatch):
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path)
    monkeypatch.setattr(
        autostart, "install",
        lambda *a, **k: SimpleNamespace(services=["daemon", "manager"], enable_ok=True),
    )
    with pytest.raises(MigrationError) as error:
        _restore_old_autostart(ws, {"paths": {"autostartServices": ["daemon"]}})
    assert error.value.code == "autostart_restore_failed"


def test_resume_and_restore_keep_original_autostart_set(tmp_path, monkeypatch):
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path, with_compose=False)
    autostart.write_manifest(ws, ["daemon"])
    events = []

    def uninstall(w, cfg):
        events.append("uninstall")
        autostart._clear_manifest(w)
        return autostart.OpResult([], True)

    def install(w, cfg, **kwargs):
        events.append((kwargs["services"], kwargs["enable"]))
        autostart.write_manifest(w, kwargs["services"])
        return SimpleNamespace(services=kwargs["services"], enable_ok=True)

    monkeypatch.setattr(autostart, "install", install)
    monkeypatch.setattr(autostart, "uninstall", uninstall)

    def apply(resume):
        return execute_migration(
            ws, preview_digest=preview_migration(ws)["confirmationDigest"],
            backup_confirmed=True, confirm_external_dependencies=True,
            confirm_recovery=resume, **_callbacks(start_new=lambda _: resume),
        )

    with pytest.raises(MigrationError):
        apply(False)
    assert apply(True)["autostartInstalled"] == ["daemon"]
    restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert events == ["uninstall", (["daemon"], True), "uninstall", (["daemon"], False)]


def test_wal_stat_oserror_falls_back_without_immutable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:

    ws = _legacy_workspace(tmp_path, with_compose=False)
    wal = ws.db_path.with_name(ws.db_path.name + "-wal")
    wal.write_bytes(b"pending")
    real_stat = Path.stat

    def broken_stat(self: Path, *args, **kwargs):
        if self == wal:
            raise PermissionError("cannot stat wal")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", broken_stat)
    uri = vm._sqlite_readonly_uri(ws.db_path)
    assert "immutable=1" not in uri
    assert uri.endswith("?mode=ro")


def test_step4_partial_interrupt_resume_skips_completed_project_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    ws = _legacy_workspace(tmp_path)
    checked_ids: list[list[str]] = []
    real_assert = vm._assert_old_ports_closed

    def spy_assert(workspace, projects, old_config, running_processes):
        checked_ids.append([str(p["instanceId"]) for p in projects])
        return real_assert(workspace, projects, old_config, running_processes)

    monkeypatch.setattr(vm, "_assert_old_ports_closed", spy_assert)
    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(rebuild=lambda _p: False),
        )
    # album 已完成 Step 4，api 失败；重入时仅检查尚未完成的 api 端口，不因 album 新进程占端口死锁。
    preview2 = preview_migration(ws)
    result = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **_callbacks(),
    )
    assert result["status"] == "completed"
    assert checked_ids[-1] == ["api"]


def test_pre_snapshot_failure_can_abort_back_to_legacy_via_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path, with_compose=False)
    autostart.write_manifest(ws, ["daemon"])
    installed_flags: list[bool] = []
    monkeypatch.setattr(
        autostart,
        "uninstall",
        lambda w, _cfg: (autostart._clear_manifest(w), autostart.OpResult([], True))[1],
    )
    monkeypatch.setattr(
        autostart,
        "install",
        lambda w, _cfg, **k: (
            installed_flags.append(bool(k.get("enable"))),
            SimpleNamespace(services=list(k.get("services") or []), enable_ok=True),
        )[1],
    )
    preview = preview_migration(ws)
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_callbacks(stop_old=lambda _info: False),
        )
    assert classify_workspace(ws.root) == "recovery_required"
    restored = restore_migration(ws, confirm_old_ports_reopen=True)
    assert restored["restored"] is True
    assert restored["abortedBeforeSnapshot"] is True
    assert restored["oldPortsReopened"] is False
    assert classify_workspace(ws.root) == "legacy"
    assert installed_flags == [False]


def test_post_completion_rolled_back_pending_resume_and_autostart_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path, with_compose=False)
    autostart.write_manifest(ws, ["daemon"])
    seen_cls_at_autostart: list[str] = []
    monkeypatch.setattr(
        autostart,
        "uninstall",
        lambda w, _cfg: (autostart._clear_manifest(w), autostart.OpResult([], True))[1],
    )
    monkeypatch.setattr(
        autostart,
        "install",
        lambda w, _cfg, **k: (
            seen_cls_at_autostart.append(classify_workspace(w.root)),
            SimpleNamespace(services=list(k.get("services") or []), enable_ok=True),
        )[1],
    )
    preview = preview_migration(ws)
    done = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        **_callbacks(),
    )
    assert done["status"] == "completed"
    # autostart_reinstall 启用时，工作区已落盘为 migrated，异步拉起的守护进程不会撞上 recovery_required。
    assert seen_cls_at_autostart == ["migrated"]

    # 新版运行期间合法写入了新数据，随后 restore 失败回滚至 rolled_back_pending。
    (ws.app_data("album") / "photos.db").write_text("runtime-new-data", encoding="utf-8")
    real_copytree = shutil.copytree

    def flaky_copytree(src, dst, *args, **kwargs):
        if "staging" in str(dst):
            raise OSError("disk full")
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", flaky_copytree)
    with pytest.raises(MigrationError):
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert read_journal(ws)["status"] == "rolled_back_pending"
    assert classify_workspace(ws.root) == "recovery_required"

    # 选择继续留在新版：重入不再被旧快照数据 SHA-256 锁死。
    monkeypatch.setattr(shutil, "copytree", real_copytree)
    preview2 = preview_migration(ws)
    resumed = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **_callbacks(),
    )
    assert resumed["status"] == "completed"
    assert classify_workspace(ws.root) == "migrated"
    assert (ws.app_data("album") / "photos.db").read_text(encoding="utf-8") == "runtime-new-data"


def test_failed_stop_after_uninstall_requires_recovery(tmp_path, monkeypatch):
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path, with_compose=False)
    autostart.write_manifest(ws, ["daemon"])
    installed = []

    def install(workspace, config, **opts):
        installed.append(opts["services"])
        autostart.write_manifest(workspace, opts["services"])
        return autostart.InstallResult(platform="test", services=opts["services"])

    monkeypatch.setattr(autostart, "install", install)
    monkeypatch.setattr(
        autostart, "uninstall",
        lambda w, cfg: (autostart._clear_manifest(w), autostart.OpResult([], True))[1],
    )

    def apply(resume):
        return execute_migration(
            ws, preview_digest=preview_migration(ws)["confirmationDigest"],
            backup_confirmed=True, confirm_external_dependencies=True,
            confirm_recovery=resume, **_callbacks(),
        )

    assert apply(False)["status"] == "completed"
    with pytest.raises(MigrationError, match="新版服务停止失败"):
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: False)
    assert classify_workspace(ws.root) == "recovery_required"
    assert apply(True)["status"] == "completed"
    assert installed == [["daemon"], ["daemon"]]


def test_project_probe_rejects_http_not_found(monkeypatch):
    import urllib.error
    from local_webpage_access import probe

    def missing(url, **kwargs):
        raise urllib.error.HTTPError(url, 404, "Missing", {}, None)

    monkeypatch.setattr(probe, "urlopen_direct", missing)
    monkeypatch.setattr(probe, "urlopen_no_redirect", missing)
    assert not vm._http_probe_ok("http://127.0.0.1:21001/")


@pytest.mark.parametrize("platform", ["macos", "linux"])
def test_autostart_exact_offline_units_without_start(tmp_path, monkeypatch, platform):
    from local_webpage_access import autostart

    ws = _legacy_workspace(tmp_path, with_compose=False)
    home = tmp_path / "offline-home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setattr(autostart, "detect_platform", lambda: platform)
    monkeypatch.setattr(autostart, "systemd_available", lambda: True)
    backend = autostart.select_backend(platform)
    assert backend.unit_path("daemon").is_relative_to(home)
    _restore_old_autostart(ws, {"paths": {"autostartServices": ["daemon"]}})
    assert autostart.installed_services(ws, backend) == ["daemon"]
    assert autostart.read_manifest(ws) == ["daemon"]
    with pytest.raises(autostart.AutostartError):
        autostart.install(
            ws, load_config(ws), enable=False, linger=False, services=["daemon", "unsupported"]
        )
    assert autostart.installed_services(ws, backend) == ["daemon"]


def test_migration_diagnostics_follow_autostart_and_cancel(tmp_path):
    from local_webpage_access.visibility_status import migration_journal_diagnostics

    ws = _legacy_workspace(tmp_path, with_compose=False)
    vm._write_journal(ws, {"status": "autostart_pending"})
    diagnostic = migration_journal_diagnostics(ws)
    assert diagnostic and diagnostic["unresolved"] and "自启" in diagnostic["message"]
    vm._write_journal(ws, {"status": "restored", "abortedBeforeSnapshot": True})
    diagnostic = migration_journal_diagnostics(ws)
    assert "快照前" in diagnostic["message"]
    assert "快照已消费" not in diagnostic["message"]
    vm._write_journal(ws, {"status": "restored", "reopenedPorts": [21001]})
    diagnostic = migration_journal_diagnostics(ws)
    assert "21001" in diagnostic["message"]
    assert "旧服务未自动启动" not in diagnostic["message"]
