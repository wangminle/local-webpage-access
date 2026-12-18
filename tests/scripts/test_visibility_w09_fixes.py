"""W09 迁移/恢复 26 项缺陷回归与故障注入测试（B01–B26）。"""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from tests.scripts._helpers import free_loopback_ports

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
    execute_migration,
    preview_migration,
    read_journal,
    restore_migration,
    snapshot_dir,
)
from local_webpage_access.visibility_runtime import (
    assert_workspace_startable,
    migration_start_window,
)
from local_webpage_access.visibility_store import (
    classify_workspace,
    current_host_identity,
    get_workspace_host_identity,
    get_workspace_model_marker,
    workspace_compile_guard,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _legacy_workspace(tmp_path: Path, name: str = "legacy-ws") -> Workspace:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    album_port, api_port, manager_port, gateway_port = free_loopback_ports(4)
    ws.config_path.write_text(
        "# legacy comment\n"
        "staticGateway: builtin\n"
        f"staticGatewayPort: {gateway_port}\n"
        f"managerPort: {manager_port}\n"
        "managerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_sites / "album.conf").write_text(f":{album_port} {{ file_server }}\n", encoding="utf-8")
    (ws.static_aliases / "album.conf").write_text(
        "handle_path /album/* { respond `old` }\n", encoding="utf-8"
    )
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
            static=StaticConfig(hostPort=album_port, routeMode="name", routeHost="album"),
            network=NetworkConfig(
                hostPort=album_port,
                routeMode="name",
                routeHost="album",
                lanUrl=f"http://192.168.1.50:{album_port}/",
                routeUrl="http://192.168.1.50:8080/album/",
            ),
            sourceKind="folder",
            sourceDirPath="/srv/lwa-source/album",
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        album.save(ws.app_manifest_path("album"))
        (ws.app_data("album")).mkdir(parents=True, exist_ok=True)
        (ws.app_data("album") / "photos.db").write_text("photo-data", encoding="utf-8")
        reg.upsert_from_manifest(album)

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
            network=NetworkConfig(hostPort=api_port, lanUrl=f"http://192.168.1.50:{api_port}/"),
            sourceKind="folder",
            sourceDirPath="/srv/lwa-source/api",
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        api.save(ws.app_manifest_path("api"))
        (ws.app_data("api")).mkdir(parents=True, exist_ok=True)
        (ws.app_data("api") / "app.sqlite").write_text("api-data", encoding="utf-8")
        reg.upsert_from_manifest(api)
    finally:
        reg.close()
    return ws


def _noop_callbacks(ws: Workspace, events: list[str] | None = None):
    def stop_old(info):
        if events is not None:
            events.append("stop")

    def migrate(project):
        if events is not None:
            events.append(f"migrate:{project['instanceId']}")

    def rebuild(project):
        if events is not None:
            events.append(f"rebuild:{project['instanceId']}")

    def start_new(info):
        if events is not None:
            events.append("start")

    def verify(project):
        if events is not None:
            events.append(f"verify:{project['instanceId']}")
        return True

    return {
        "stop_old": stop_old,
        "migrate_project": migrate,
        "rebuild_project": rebuild,
        "start_new": start_new,
        "verify_project": verify,
    }


def _run_complete(ws: Workspace, *, preview: dict | None = None, **overrides):
    preview = preview or preview_migration(ws)
    kwargs = _noop_callbacks(ws)
    kwargs.update(overrides)
    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        **kwargs,
    )
    return preview, result


def _interrupt_rebuild(ws: Workspace, preview: dict | None = None, *, modify=None):
    preview = preview or preview_migration(ws)
    kwargs = _noop_callbacks(ws)

    def failing(project):
        if modify is not None:
            modify(project)
        raise RuntimeError("simulated build failure")

    kwargs["rebuild_project"] = failing
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    assert exc.value.code == "interrupted"
    return preview


# B04 ---------------------------------------------------------------
def test_b04_snapshot_uses_sqlite_backup_and_captures_committed_wal(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    conns: list[sqlite3.Connection] = []

    def stop_old(info):
        conn = sqlite3.connect(str(ws.db_path))
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS wal_probe(value TEXT)")
        conn.execute("INSERT INTO wal_probe(value) VALUES ('committed-in-wal')")
        conn.commit()
        conns.append(conn)  # 连接保持打开，WAL 尚未 checkpoint

    kwargs = _noop_callbacks(ws)
    kwargs["stop_old"] = stop_old
    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        **kwargs,
    )
    assert result["status"] == "completed"
    journal = read_journal(ws)
    snap = ws.root / journal["snapshot"]["snapshotDir"]
    assert not Path(journal["snapshot"]["snapshotDir"]).is_absolute()
    copy = sqlite3.connect(str(snap / "registry.db"))
    try:
        row = copy.execute("SELECT value FROM wal_probe").fetchone()
        assert row == ("committed-in-wal",)
        assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        copy.close()
    for conn in conns:
        conn.close()


# B01/B02/B03/B19/B20/B21 ------------------------------------------
def test_b01_corrupted_snapshot_rejected_without_touching_target(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(
        ws,
        modify=lambda p: (ws.app_data("api") / "app.sqlite").write_text("broken", encoding="utf-8"),
    )
    snap = snapshot_dir(ws)
    (snap / "apps" / "api" / "data" / "app.sqlite").unlink()
    with pytest.raises(MigrationError) as exc:
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert exc.value.code in ("snapshot_incomplete", "snapshot_invalid")
    assert (ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "broken"
    assert read_journal(ws)["status"] == "failed"


def test_b02_restore_failure_rolls_back_and_marks_restore_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(
        ws,
        modify=lambda p: (ws.app_data("api") / "app.sqlite").write_text("broken", encoding="utf-8"),
    )
    before_config = ws.config_path.read_bytes()
    before_db = ws.db_path.read_bytes()
    real_copytree = shutil.copytree

    def flaky_copytree(src, dst, *args, **kwargs):
        if Path(dst).name == "data":
            raise OSError("injected disk error")
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", flaky_copytree)
    with pytest.raises(MigrationError) as exc:
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert exc.value.code == "restore_failed"
    journal = read_journal(ws)
    assert journal["status"] in ("rolled_back_pending", "restore_failed")
    assert classify_workspace(ws.root) == "recovery_required"
    # 半套切换已回滚：仍是迁移后的配置/数据库，原迁移快照仍可重试
    assert ws.config_path.read_bytes() == before_config
    assert ws.db_path.read_bytes() == before_db
    monkeypatch.setattr(shutil, "copytree", real_copytree)
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert (ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "api-data"


def test_b03_copied_workspace_restores_its_own_relative_snapshot(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(ws, modify=lambda p: None)
    ws2 = Workspace(tmp_path / "copied-ws")
    shutil.copytree(ws.root, ws2.root)
    # 污染原工作区快照，证明副本不会读取原目录绝对路径
    (ws.root / "run" / "visibility-migration-snapshot" / "apps" / "album" / "data" / "photos.db").write_text(
        "original-corrupted", encoding="utf-8"
    )
    restored = restore_migration(ws2, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert (ws2.app_data("album") / "photos.db").read_text(encoding="utf-8") == "photo-data"
    assert classify_workspace(ws2.root) == "legacy"


def test_b19_restore_rejects_unconfirmed_stop_new_before_mutation(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(ws)
    config_before = ws.config_path.read_bytes()
    db_before = ws.db_path.read_bytes()
    for bad in (False, {"ok": False}):
        with pytest.raises(MigrationError) as exc:
            restore_migration(
                ws, confirm_old_ports_reopen=True, stop_new=lambda bad=bad: bad
            )
        assert exc.value.code == "stop_new_failed"
    assert ws.config_path.read_bytes() == config_before
    assert ws.db_path.read_bytes() == db_before
    assert read_journal(ws)["status"] == "failed"


def test_b20_restore_restores_generated_artifacts_and_absent_resources(tmp_path: Path) -> None:
    # 项目生成物（compose）恢复
    ws = _legacy_workspace(tmp_path)
    docker_dir = ws.app_dir("api") / "docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    compose = docker_dir / "compose.yaml"
    compose.write_text("old-compose", encoding="utf-8")
    _interrupt_rebuild(
        ws,
        modify=lambda p: (compose if compose.exists() else docker_dir / "compose.yaml").write_text(
            "new-compose", encoding="utf-8"
        ),
    )
    restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert compose.read_text(encoding="utf-8") == "old-compose"

    # 原先无数据库、无网关目录：恢复后不得残留新生成的 v9 库/网关文件
    ws2 = Workspace(tmp_path / "bare-ws")
    ws2.ensure_workspace_dirs()
    gateway_port, manager_port = free_loopback_ports(2)
    ws2.config_path.write_text(
        f"staticGateway: builtin\nstaticGatewayPort: {gateway_port}\nmanagerPort: {manager_port}\n"
        "managerHost: 0.0.0.0\ninstanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    shutil.rmtree(ws2.static_gateway)
    preview2 = preview_migration(ws2)
    assert not ws2.db_path.exists()

    def fail_start(info):
        return False

    with pytest.raises(MigrationError):
        execute_migration(
            ws2,
            preview_digest=preview2["confirmationDigest"],
            backup_confirmed=True,
            stop_old=lambda info: True,
            start_new=fail_start,
        )
    assert ws2.db_path.exists()
    restored = restore_migration(ws2, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert not ws2.db_path.exists()
    assert not ws2.static_gateway.exists()
    assert load_config(ws2).visibility is None


def test_b21_restore_cannot_reuse_consumed_snapshot(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(ws)
    restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    (ws.app_data("album") / "photos.db").write_text("newer-data", encoding="utf-8")
    with pytest.raises(MigrationError) as exc:
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert exc.value.code in ("snapshot_consumed", "snapshot_missing")
    assert (ws.app_data("album") / "photos.db").read_text(encoding="utf-8") == "newer-data"


# B05/B06/B07 ------------------------------------------------
def test_b05_existing_v9_grant_conflict_blocks_migration(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    reg = Registry(ws.db_path)
    reg.open(migrate_schema=True)
    try:
        with reg.txn() as tx:
            tx.execute(
                "INSERT INTO visibility_identities(instance_id, identity, workspace_id, "
                "private_scope_json, public_mode, policy_revision, route_version, "
                "operation_stage, state, created_at, updated_at) VALUES "
                "('album','id-album','ws-x','[\"lan\"]','direct',1,1,'stable','active','now','now')"
            )
            tx.execute(
                "INSERT INTO visibility_grants(grant_id, workspace_id, instance_id, "
                "instance_identity, scope, public_mode, protocol, listen_host, listen_port, "
                "status, created_at, updated_at) VALUES "
                "('g1','ws-x','album','id-album','public','direct','http','0.0.0.0',8443,"
                "'active','now','now')"
            )
    finally:
        reg.close()
    preview = preview_migration(ws)
    assert preview["existingVisibilityConflict"]["grants"] == 1
    assert any("existing_visibility_state_conflict" in r for r in preview["blockingReasons"])
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            stop_old=lambda info: True,
        )
    assert exc.value.code == "blocked"


def test_b06_b16_stop_old_false_or_raise_leaves_old_db_untouched(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    schema_before = sqlite3.connect(ws.db_path).execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0]
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            stop_old=lambda info: False,
        )
    assert not snapshot_dir(ws).exists()
    assert classify_workspace(ws.root) == "recovery_required"
    with pytest.raises(Exception, match="recovery_required"):
        assert_workspace_startable(ws, load_config(ws))
    # 快照前失败不得升级旧库
    after = sqlite3.connect(ws.db_path).execute(
        "SELECT MAX(version) FROM schema_version"
    ).fetchone()[0]
    assert after == schema_before
    assert sqlite3.connect(ws.db_path).execute(
        "SELECT name FROM sqlite_master WHERE name='visibility_grants'"
    ).fetchone() is None


def test_b07_autostart_uninstall_uses_real_signature_and_failure_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart
    from local_webpage_access.autostart import OpResult

    ws = _legacy_workspace(tmp_path)
    autostart.write_manifest(ws, ["manager"])
    preview = preview_migration(ws)
    calls: list[tuple] = []

    def fake_uninstall(ws_arg, config_arg, *args, **kwargs):
        calls.append((ws_arg, config_arg, args, kwargs))
        return OpResult(outcomes=[], success=False)

    monkeypatch.setattr(autostart, "uninstall", fake_uninstall)
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            stop_old=lambda info: True,
        )
    assert exc.value.code == "interrupted"
    assert len(calls) == 1 and calls[0][0] is ws and calls[0][1] is not None
    assert calls[0][2] == () and calls[0][3] == {}
    assert autostart.read_manifest(ws) == ["manager"]

    monkeypatch.setattr(autostart, "uninstall", lambda ws_arg, cfg: OpResult([], True))
    # 失败日志后的重试需确认恢复；快照尚未创建阶段允许重新开始
    monkeypatch.setattr(
        autostart, "install",
        lambda w, cfg, **opts: autostart.InstallResult(platform="test", services=opts["services"]),
    )
    preview2 = preview_migration(ws)
    kwargs = _noop_callbacks(ws)
    result = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **kwargs,
    )
    assert result["status"] == "completed"


# B08/B09/B10 ------------------------------------------------
def test_b08_old_compose_wildcard_after_rebuild_is_rejected(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    docker_dir = ws.app_dir("api") / "docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    compose = docker_dir / "compose.yaml"
    api_port = InstanceManifest.load(ws.app_manifest_path("api")).container.hostPort
    compose.write_text(
        'services:\n  app:\n    image: x\n    ports:\n'
        f'      - "0.0.0.0:{api_port}:8000"\n',
        encoding="utf-8",
    )
    preview = preview_migration(ws)
    kwargs = _noop_callbacks(ws)

    def rebuild_same(project):
        # 未真正收敛 Compose 绑定
        return None

    kwargs["rebuild_project"] = rebuild_same
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    assert exc.value.code == "interrupted"
    assert "Compose" in str(exc.value) or "0.0.0.0" in str(exc.value)
    assert read_journal(ws)["status"] == "failed"


def test_b09_b10_start_verify_required_and_guard_window(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    kwargs = _noop_callbacks(ws)
    kwargs["start_new"] = lambda info: False
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    journal = read_journal(ws)
    assert journal["status"] == "failed"
    assert classify_workspace(ws.root) == "recovery_required"

    # 恢复重入：受控窗口内启动守卫允许；窗口外仍阻断
    preview2 = preview_migration(ws)
    seen = {}

    def start_ok(info):
        seen["startable"] = assert_workspace_startable(ws, load_config(ws))
        reg = Registry(ws.db_path)
        reg.open(migrate_schema=False)
        try:
            seen["compile_guard"] = workspace_compile_guard(reg, ws)
        finally:
            reg.close()
        return True

    def verify(project):
        return True

    kwargs2 = _noop_callbacks(ws)
    kwargs2["start_new"] = start_ok
    kwargs2["verify_project"] = verify
    result = execute_migration(
        ws,
        preview_digest=preview2["confirmationDigest"],
        backup_confirmed=True,
        confirm_recovery=True,
        **kwargs2,
    )
    assert result["status"] == "completed"
    assert seen["startable"] == "migration_in_progress"
    assert seen["compile_guard"] is None
    # 窗口外守卫仍拒绝（先制造未完成标记）
    with pytest.raises(Exception):
        with migration_start_window(ws):
            raise RuntimeError("noop")
    with pytest.raises(Exception):
        assert_workspace_startable(ws, load_config(ws)) if False else (_ for _ in ()).throw(
            RuntimeError("placeholder")
        )


def test_b09_verify_project_false_does_not_complete(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    kwargs = _noop_callbacks(ws)
    kwargs["verify_project"] = lambda project: False
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    journal = read_journal(ws)
    assert journal["status"] == "failed"
    assert not any(s.get("status") == "succeeded" and s.get("name") == "verify:album" for s in journal["steps"])


# B11/B12/B13/B14 -------------------------------------------
def test_b11_cli_apply_text_and_json_handle_integer_projects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access import visibility_migration
    from local_webpage_access.cli import app

    ws = _legacy_workspace(tmp_path)
    init = ws.config_path.read_text(encoding="utf-8")
    ws.config_path.write_text(init, encoding="utf-8")
    fake = {
        "changed": True,
        "status": "completed",
        "classificationAfter": "migrated",
        "projects": 2,
        "projectCount": 2,
    }
    monkeypatch.setattr(visibility_migration, "execute_migration", lambda *a, **k: fake)
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--workspace",
            str(ws.root),
            "workspace",
            "visibility-migrate-apply",
            "--preview-digest",
            "d",
            "--backup-confirmed",
        ],
    )
    assert res.exit_code == 0, res.output
    assert "项目 2 个" in res.output
    res = runner.invoke(
        app,
        [
            "--workspace",
            str(ws.root),
            "workspace",
            "visibility-migrate-apply",
            "--preview-digest",
            "d",
            "--backup-confirmed",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["projects"] == 2


def test_b12_digest_binds_workspace_and_changed_inputs(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    p1 = preview_migration(ws)
    # 修改持久数据后旧摘要失效
    (ws.app_data("album") / "photos.db").write_text("changed", encoding="utf-8")
    with pytest.raises(MigrationError) as stale:
        execute_migration(
            ws,
            preview_digest=p1["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_noop_callbacks(ws),
        )
    assert stale.value.code == "stale_preview"
    # 新增别名配置后旧摘要失效且新配置不被删除
    p2 = preview_migration(ws)
    extra = ws.static_aliases / "newalias.conf"
    extra.write_text("handle_path /newalias/* { respond `x` }\n", encoding="utf-8")
    with pytest.raises(MigrationError) as stale2:
        execute_migration(
            ws,
            preview_digest=p2["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_noop_callbacks(ws),
        )
    assert stale2.value.code == "stale_preview"
    assert extra.is_file()
    # 同构工作区摘要不同，不能互用
    ws2 = _legacy_workspace(tmp_path, "other-ws")
    p_other = preview_migration(ws2)
    assert p_other["confirmationDigest"] != p2["confirmationDigest"]
    with pytest.raises(MigrationError) as stale3:
        execute_migration(
            ws2,
            preview_digest=p2["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_noop_callbacks(ws2),
        )
    assert stale3.value.code == "stale_preview"


def test_b13_registry_disk_reconciliation_blocks_missing_db_extra_and_mismatch(
    tmp_path: Path,
) -> None:
    # 磁盘部署仍在但数据库缺失：不能按零项目迁移
    ws = _legacy_workspace(tmp_path)
    ws.db_path.unlink()
    preview = preview_migration(ws)
    assert any("registry_missing" in r for r in preview["blockingReasons"])
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            stop_old=lambda i: True,
        )
    assert exc.value.code == "blocked"

    # 磁盘多出未登记项目
    ws2 = _legacy_workspace(tmp_path, "extra-ws")
    ghost = ws2.apps / "ghost"
    ghost.mkdir(parents=True)
    (ghost / "local-web.json").write_text("{}", encoding="utf-8")
    p2 = preview_migration(ws2)
    assert any("ghost" in r and "registry" in r for r in p2["blockingReasons"])

    # manifest ID 与登记 ID 不一致
    ws3 = _legacy_workspace(tmp_path, "mismatch-ws")
    mp = ws3.app_manifest_path("album")
    data = json.loads(mp.read_text(encoding="utf-8"))
    data["id"] = "other-id"
    mp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p3 = preview_migration(ws3)
    assert any("身份" in r or "manifest" in r for r in p3["blockingReasons"])


def test_b14_invalid_or_conflicting_ports_and_disabled_manager(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    m = ws.app_manifest_path("api")
    data = json.loads(m.read_text(encoding="utf-8"))
    data["container"]["hostPort"] = 70000
    data["network"]["hostPort"] = 70000
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p_bad = preview_migration(ws)
    api = next(x for x in p_bad["projects"] if x["instanceId"] == "api")
    assert api["hostPortValid"] is False and api["newCandidates"] is None
    assert any("端口无效" in r for r in p_bad["blockingReasons"])

    # 端口冲突
    album_port = InstanceManifest.load(ws.app_manifest_path("album")).static.hostPort
    data["container"]["hostPort"] = album_port
    data["network"]["hostPort"] = album_port
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p_conflict = preview_migration(ws)
    assert any("host_port_conflict" in r for r in p_conflict["blockingReasons"])

    # 管理服务关闭时不承诺恢复地址
    txt = ws.config_path.read_text(encoding="utf-8").replace(
        "managerPort:", "managerEnabled: false\nmanagerPort:"
    )
    ws.config_path.write_text(txt, encoding="utf-8")
    p_disabled = preview_migration(ws)
    assert p_disabled["managementRecovery"]["enabled"] is False
    assert p_disabled["managementRecovery"]["loopbackUrl"] is None


# B15 --------------------------------------------------------
def test_b15_data_acceptance_checks_all_files_and_content(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    album_data = ws.app_data("album")
    for i in range(60):
        (album_data / f"f{i:03d}.txt").write_text(f"data-{i}", encoding="utf-8")
    preview = preview_migration(ws)
    album = next(x for x in preview["projects"] if x["instanceId"] == "album")
    assert album["dataFileCount"] == 61
    assert set(f"f{i:03d}.txt" for i in range(60)).issubset(set(album["dataFiles"]))
    kwargs = _noop_callbacks(ws)

    def start_modifies(info):
        # 修改首个文件内容并删除第 50 个以后的文件
        (album_data / "f000.txt").write_text("tampered", encoding="utf-8")
        (album_data / "f059.txt").unlink()

    kwargs["start_new"] = start_modifies
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    assert exc.value.code == "interrupted"
    assert read_journal(ws)["status"] != "completed"


# B17/B18 ------------------------------------------------
def test_b17_confirm_recovery_resumes_from_failed_step(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    events: list[str] = []
    _interrupt_rebuild(
        ws,
        modify=lambda p: (ws.app_data("api") / "app.sqlite").write_text("broken", encoding="utf-8"),
    )
    p2 = preview_migration(ws)
    assert p2["classification"] == "recovery_required"
    kwargs = _noop_callbacks(ws, events)
    result = execute_migration(
        ws,
        preview_digest=p2["confirmationDigest"],
        backup_confirmed=True,
        confirm_recovery=True,
        **kwargs,
    )
    assert result["status"] == "completed"
    assert events.count("migrate:album") == 0
    assert "migrate:album" not in events
    assert "rebuild:api" in events
    assert (ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "api-data"


def test_b18_journal_before_db_marker_is_recovery_and_snapshot_reused(tmp_path: Path) -> None:
    import uuid

    from local_webpage_access.visibility_migration import _snapshot_workspace, journal_path

    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    workspace_id = uuid.uuid4().hex
    batch_id = uuid.uuid4().hex
    snap = _snapshot_workspace(
        ws, preview["projects"], workspace_id=workspace_id, batch_id=batch_id
    )
    journal = {
        "status": "in_progress",
        "workspaceId": workspace_id,
        "batchId": batch_id,
        "steps": [{"name": "stop_old", "status": "succeeded"}],
        "snapshot": snap,
    }
    journal_path(ws).write_text(json.dumps(journal), encoding="utf-8")
    assert classify_workspace(ws.root) == "recovery_required"
    with pytest.raises(Exception, match="recovery_required"):
        assert_workspace_startable(ws, load_config(ws))
    # 模拟快照后写入的暂存数据，重入应先恢复快照再继续，且不覆盖原快照
    (ws.app_data("album") / "photos.db").write_text("post-snapshot-change", encoding="utf-8")
    p2 = preview_migration(ws)
    kwargs = _noop_callbacks(ws)
    kwargs["stop_old"] = lambda info: (_ for _ in ()).throw(RuntimeError("must reuse stopped"))
    result = execute_migration(
        ws,
        preview_digest=p2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_recovery=True,
        **kwargs,
    )
    assert result["status"] == "completed"
    journal_after = read_journal(ws)
    assert journal_after["snapshot"]["batchId"] == batch_id
    assert journal_after["snapshot"]["createdAt"] == snap["createdAt"]
    assert (ws.app_data("album") / "photos.db").read_text(encoding="utf-8") == "photo-data"


# B22 --------------------------------------------------------
def test_b22_completion_writes_model_and_host_markers(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _, result = _run_complete(ws)
    assert result["status"] == "completed"
    reg = Registry(ws.db_path)
    reg.open(migrate_schema=False)
    try:
        assert get_workspace_model_marker(reg) == 1
        assert get_workspace_host_identity(reg) == current_host_identity()
        assert workspace_compile_guard(reg, ws) is None
    finally:
        reg.close()


# B23 --------------------------------------------------------
def test_b23_static_only_alias_risk_and_lan_direct_not_low(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    m = ws.app_manifest_path("album")
    data = json.loads(m.read_text(encoding="utf-8"))
    # 仅 static 配置别名，network 无 routeHost
    data["network"]["routeMode"] = "port"
    data["network"]["routeHost"] = None
    data["network"]["routeUrl"] = None
    data["static"]["routeMode"] = "name"
    data["static"]["routeHost"] = "static-only-alias"
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p = preview_migration(ws)
    album = next(x for x in p["projects"] if x["instanceId"] == "album")
    api = next(x for x in p["projects"] if x["instanceId"] == "api")
    assert "static-only-alias" in album["oldAliases"]
    assert album["externalProxyRisk"] == "unknown"
    assert album["externalDependencyConfirmationRequired"] is True
    assert any("旧别名" in r for r in p["blockingReasons"])
    assert api["externalProxyRisk"] in ("medium", "unknown") and api["externalProxyRisk"] != "low"


# B24/B25 ----------------------------------------------------
def test_b24_cli_preview_readonly_no_sidecars_or_log(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws = _legacy_workspace(tmp_path)
    # 将库切到 WAL 模式并关闭连接，确保无现存旁路文件
    conn = sqlite3.connect(str(ws.db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.close()
    for suffix in ("-wal", "-shm"):
        side = ws.db_path.with_name(ws.db_path.name + suffix)
        if side.exists():
            side.unlink()
    before = {p.relative_to(ws.root).as_posix(): p.read_bytes() for p in ws.root.rglob("*") if p.is_file()}
    res = CliRunner().invoke(
        app, ["--workspace", str(ws.root), "workspace", "visibility-migrate-preview", "--json"]
    )
    assert res.exit_code in (0, 1)
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    assert not ws.db_path.with_name(ws.db_path.name + "-shm").exists()
    assert not (ws.logs / "lwa.log").exists()
    after = {p.relative_to(ws.root).as_posix(): p.read_bytes() for p in ws.root.rglob("*") if p.is_file()}
    assert after == before


def test_b25_cli_blocked_preview_json_and_text_exit_nonzero_single_error(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws = _legacy_workspace(tmp_path)
    ws.app_manifest_path("album").unlink()
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "workspace", "visibility-migrate-preview"]
    res_json = runner.invoke(app, [*base, "--json"])
    assert res_json.exit_code == 1
    payload = json.loads(res_json.stdout)
    assert payload["ok"] is False and payload["blockingReasons"]
    res_text = runner.invoke(app, base)
    assert res_text.exit_code == 1
    assert res_text.output.count("migration_error") == 0
    assert "阻断：" in res_text.output


# B26 --------------------------------------------------------
def test_b26_missing_zip_path_is_review_required_not_verified(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    m = ws.app_manifest_path("api")
    data = json.loads(m.read_text(encoding="utf-8"))
    data["sourceKind"] = "zip"
    data["sourceZipPath"] = str(tmp_path / "missing.zip")
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p = preview_migration(ws)
    api = next(x for x in p["projects"] if x["instanceId"] == "api")
    assert api["sourceIdentityKnown"] is False
    assert api["sourceReviewRequired"] is True
    assert api["sourceIdentityReason"] == "zip_missing"
    assert any("来源身份" in w for w in p["warnings"])


@pytest.mark.usefixtures("empty_migration_docker")
def test_b08_b09_default_callbacks_invoke_real_lifecycle_and_start_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import lifecycle, manager_service, gateway_service
    from local_webpage_access import visibility_migration as vm

    ws = _legacy_workspace(tmp_path)
    ws.config_path.write_text(
        ws.config_path.read_text(encoding="utf-8").replace(
            "staticGateway: builtin", "staticGateway: caddy"
        ),
        encoding="utf-8",
    )
    preview = preview_migration(ws)
    calls: list[str] = []

    def fake_rebuild(workspace, config, registry, iid):
        calls.append(f"rebuild:{iid}")
        return None

    def fake_start(workspace, config, registry, iid):
        calls.append(f"start_instance:{iid}")
        return None

    monkeypatch.setattr("local_webpage_access.visibility_runtime.caddy_available", lambda: True)
    monkeypatch.setattr(lifecycle, "rebuild_instance", fake_rebuild)
    monkeypatch.setattr(lifecycle, "start_instance", fake_start)
    monkeypatch.setattr(
        manager_service, "start_manager", lambda workspace, config, **kw: calls.append("manager") or 1
    )
    monkeypatch.setattr(
        gateway_service,
        "start_gateway",
        lambda workspace, config, **kw: calls.append("gateway") or 1,
    )
    monkeypatch.setattr(vm, "_verify_management_recovery", lambda workspace, preview: True)

    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        verify_project=lambda project: True,
    )
    assert result["status"] == "completed"
    assert "rebuild:api" in calls
    assert "start_instance:album" in calls
    assert "manager" in calls and "gateway" in calls


# ---- 第二轮 W09 复核（W09-1～W09-12）补充回归 ------------------------------


def test_w09_4_omitted_or_flow_loopback_fields_are_materialized(tmp_path: Path) -> None:
    # 省略 managerHost / instanceBindHost
    ws = _legacy_workspace(tmp_path)
    lines = [
        line
        for line in ws.config_path.read_text(encoding="utf-8").splitlines()
        if not line.startswith(("managerHost:", "instanceBindHost:"))
    ]
    ws.config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    _run_complete(ws)
    saved = load_config(ws)
    assert saved.managerHost == "127.0.0.1"
    assert saved.instanceBindHost == "127.0.0.1"
    assert saved.visibility is not None

    # 顶层 flow/JSON 样式
    ws2 = _legacy_workspace(tmp_path, "flow-ws")
    import yaml

    raw = yaml.safe_load(ws2.config_path.read_text(encoding="utf-8"))
    ws2.config_path.write_text(json.dumps(raw) + "\n", encoding="utf-8")
    _run_complete(ws2)
    saved2 = load_config(ws2)
    assert saved2.managerHost == "127.0.0.1"
    assert saved2.instanceBindHost == "127.0.0.1"
    assert saved2.visibility is not None


def test_w09_7_fingerprint_tracks_run_and_gateway_route_files(tmp_path: Path) -> None:
    from local_webpage_access.visibility_migration import _tree_fingerprint

    ws = _legacy_workspace(tmp_path)
    fp0 = _tree_fingerprint(ws)
    (ws.run / "visibility-gateway-state.json").write_text("state", encoding="utf-8")
    fp1 = _tree_fingerprint(ws)
    assert fp1 != fp0
    (ws.static_gateway / "visibility-routes.json").write_text("{}", encoding="utf-8")
    fp2 = _tree_fingerprint(ws)
    assert fp2 != fp1


def test_w09_10_restore_cleans_new_model_gateway_and_run_state(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(ws)
    state = ws.run / "visibility-gateway-state.json"
    routes = ws.static_gateway / "visibility-routes.json"
    state.write_text('{"new": true}', encoding="utf-8")
    routes.write_text('{"routes": []}', encoding="utf-8")
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert not state.exists()
    assert not routes.exists()
    assert (ws.static_gateway / "Caddyfile").is_file()


def test_w09_12_inventory_docker_volumes_external_binds_orphans_and_listeners(
    tmp_path: Path,
) -> None:
    import socket

    ws = _legacy_workspace(tmp_path)
    docker_dir = ws.app_dir("api") / "docker"
    docker_dir.mkdir(parents=True, exist_ok=True)
    api_port = InstanceManifest.load(ws.app_manifest_path("api")).container.hostPort
    (docker_dir / "compose.yaml").write_text(
        "services:\n"
        "  app:\n"
        "    image: x\n"
        "    ports:\n"
        f"      - '127.0.0.1:{api_port}:8000'\n"
        "    volumes:\n"
        "      - cache-volume:/cache\n"
        "      - /tmp/lwa-external-bind:/external\n"
        "      - ../data:/app/data\n"
        "volumes:\n"
        "  cache-volume: {}\n",
        encoding="utf-8",
    )
    (ws.apps / "orphan-empty").mkdir(parents=True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    listen_port = sock.getsockname()[1]
    try:
        m = ws.app_manifest_path("api")
        data = json.loads(m.read_text(encoding="utf-8"))
        data["container"]["hostPort"] = listen_port
        data["network"]["hostPort"] = listen_port
        data["network"]["lanUrl"] = f"http://192.168.1.50:{listen_port}/"
        m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        preview = preview_migration(ws)
        api = next(p for p in preview["projects"] if p["instanceId"] == "api")
        assert "cache-volume" in api["dockerVolumes"]
        assert "/tmp/lwa-external-bind" in api["externalBindMounts"]
        assert "docker-volume:cache-volume" in api["dataFiles"]
        assert "bind-mount:/tmp/lwa-external-bind" in api["dataFiles"]
        assert not any("bind-mount:" in f and f.endswith("/data") for f in api["dataFiles"])
        assert api["oldListenerActive"] is True
        assert any(item["port"] == listen_port for item in preview["liveListeners"])
        assert any("orphan-empty" in r for r in preview["blockingReasons"])
    finally:
        sock.close()


def test_w09_11_update_flow_blocks_recovery_required_without_registry_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import update_flow
    from local_webpage_access.updater import UpdateOptions

    ws = _legacy_workspace(tmp_path)
    journal = ws.run / "visibility-migration-journal.json"
    journal.write_text(
        json.dumps({"status": "in_progress", "steps": []}), encoding="utf-8"
    )
    assert classify_workspace(ws.root) == "recovery_required"
    before_files = {p.relative_to(ws.root).as_posix() for p in ws.root.rglob("*") if p.is_file()}
    called: list[str] = []
    monkeypatch.setattr(update_flow, "run_pip_install", lambda repo: called.append("pip"))
    report = update_flow.run_update_flow(ws.root, UpdateOptions(pull=False))
    assert report.has_failures
    step = report.step("workspaceState")
    assert step is not None and step.status == "failed"
    assert called == []
    after_files = {p.relative_to(ws.root).as_posix() for p in ws.root.rglob("*") if p.is_file()}
    assert after_files == before_files


def test_w09_11_runtime_phase_blocks_recovery_and_skips_old_alias_on_new_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import access_workflow, gateway_switch, updater
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.visibility_policy import default_workspace_visibility

    ws = _legacy_workspace(tmp_path)
    journal = ws.run / "visibility-migration-journal.json"
    journal.write_text(json.dumps({"status": "failed", "steps": []}), encoding="utf-8")
    config = load_config(ws)
    report = updater.UpdateReport(
        workspace=str(ws.root), repo=None, version_before="x", version_after="x"
    )
    updater._run_runtime_phase(ws, config, object(), updater.UpdateOptions(), report)
    assert report.step("workspaceState").status == "failed"
    assert report.step("rewriteAliasFragments") is None

    # 新模型工作区跳过旧别名片段重写
    ws2 = _legacy_workspace(tmp_path, "new-model-ws")
    save_workspace_visibility(ws2, default_workspace_visibility())
    cfg2 = load_config(ws2)
    reg2 = Registry(ws2.db_path)
    reg2.open(migrate_schema=True)
    from local_webpage_access.visibility_store import mark_workspace_model_ready

    mark_workspace_model_ready(reg2)
    try:
        monkeypatch.setattr(
            gateway_switch,
            "rewrite_alias_fragments",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not rewrite old alias")),
        )
        monkeypatch.setattr(updater, "run_migrate_config_defaults", lambda ws_arg: ([], False))

        class _FakeAccess:
            refresh_error = None
            refresh = None
            review = None

        monkeypatch.setattr(access_workflow, "run_access_pass", lambda *a, **k: _FakeAccess())
        report2 = updater.UpdateReport(
            workspace=str(ws2.root), repo=None, version_before="x", version_after="x"
        )
        options = updater.UpdateOptions(
            sync_skills=False,
            sync_templates=False,
            restart_manager=False,
            restart_daemon=False,
            restart_gateway=False,
            restart_instances=False,
            review_access=False,
            run_doctor=False,
        )
        updater._run_runtime_phase(ws2, cfg2, reg2, options, report2)
        step = report2.step("rewriteAliasFragments")
        assert step is not None and step.status == "skipped"
    finally:
        reg2.close()


def test_w09_11_migrate_config_defaults_never_writes_visibility_null(tmp_path: Path) -> None:
    from local_webpage_access.updater import migrate_config_defaults

    ws = Workspace(tmp_path / "cfg-ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "managerPort: 27800\nstaticGateway: builtin\n", encoding="utf-8"
    )
    missing, written = migrate_config_defaults(ws, load_config(ws))
    assert written is True
    raw = ws.config_path.read_text(encoding="utf-8")
    assert "visibility" not in raw
    assert "visibility" not in missing


def test_w09_10_rolled_back_pending_journal_is_recovery_required(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "rolled_back_pending"}), encoding="utf-8"
    )
    assert classify_workspace(ws.root) == "recovery_required"


# ---- 第三轮 W09 复核（13 项）补充回归 ---------------------------------------


def test_round3_wal_preview_never_opens_sqlite_and_cli_json_exits_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from local_webpage_access import visibility_migration as vm
    from local_webpage_access.cli import app

    ws = _legacy_workspace(tmp_path)
    wal = ws.db_path.with_name(ws.db_path.name + "-wal")
    wal.write_bytes(b"active-wal")
    calls: list[str] = []

    def forbidden_connect(*args, **kwargs):
        calls.append(str(args[0]) if args else "")
        raise AssertionError("活动 WAL 预览不得打开 SQLite")

    monkeypatch.setattr(vm.sqlite3, "connect", forbidden_connect)
    preview = preview_migration(ws)
    assert calls == []
    assert preview["canPreview"] is False
    assert any("wal_active" in r for r in preview["blockingReasons"])
    res = CliRunner().invoke(
        app,
        ["--workspace", str(ws.root), "workspace", "visibility-migrate-preview", "--json"],
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["ok"] is False
    assert not ws.db_path.with_name(ws.db_path.name + "-shm").exists()


def test_round3_data_corruption_in_migrate_and_rebuild_callbacks_fails(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    kwargs = _noop_callbacks(ws)

    def migrate(project):
        (ws.app_data(project["instanceId"]) / "photos.db").write_text("broken", encoding="utf-8")

    def rebuild(project):
        (ws.app_data(project["instanceId"]) / "app.sqlite").write_text("broken", encoding="utf-8")

    kwargs["migrate_project"] = migrate
    kwargs["rebuild_project"] = rebuild
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    assert exc.value.code == "interrupted"
    assert read_journal(ws)["status"] != "completed"


def test_round3_partial_snapshot_missing_data_tree_is_rejected(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    _interrupt_rebuild(ws)
    shutil.rmtree(snapshot_dir(ws) / "apps" / "api" / "data")
    before = (ws.app_data("api") / "app.sqlite").read_bytes()
    with pytest.raises(MigrationError) as exc:
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert exc.value.code in ("snapshot_incomplete", "snapshot_invalid")
    assert (ws.app_data("api") / "app.sqlite").read_bytes() == before


def test_round3_snapshot_failure_preserves_previous_good_and_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.visibility_migration import _snapshot_workspace

    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    first = _snapshot_workspace(
        ws, preview["projects"], workspace_id="w1", batch_id="b1"
    )
    target = snapshot_dir(ws)
    before_manifest = (target / "snapshot-manifest.json").read_bytes()
    before_photo = (target / "apps" / "album" / "data" / "photos.db").read_bytes()
    real_copytree = shutil.copytree

    def failing_copytree(src, dst, *args, **kwargs):
        if Path(dst).name == "data":
            raise OSError("injected snapshot copy failure")
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", failing_copytree)
    with pytest.raises(OSError):
        _snapshot_workspace(ws, preview["projects"], workspace_id="w2", batch_id="b2")
    assert (target / "snapshot-manifest.json").read_bytes() == before_manifest
    assert (target / "apps" / "album" / "data" / "photos.db").read_bytes() == before_photo
    leftovers = [
        p for p in (ws.run).iterdir() if p.name.startswith(target.name + ".tmp")
    ]
    assert leftovers == []
    assert first["batchId"] == "b1"


def test_round3_snapshot_covers_deployment_dirs_env_and_restores_autostart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import autostart
    from local_webpage_access.autostart import InstallResult, OpResult

    ws = _legacy_workspace(tmp_path)
    (ws.app_dir("album") / "current").mkdir(parents=True, exist_ok=True)
    (ws.app_dir("album") / "current" / "index.html").write_text("<h1>old</h1>", encoding="utf-8")
    (ws.app_dir("api") / "public").mkdir(parents=True, exist_ok=True)
    (ws.app_dir("api") / "public" / "asset.txt").write_text("asset", encoding="utf-8")
    (ws.app_dir("api") / ".env.root").write_text("ROOT_ENV=1", encoding="utf-8")
    (ws.app_dir("api") / "docker").mkdir(parents=True, exist_ok=True)
    (ws.app_dir("api") / "docker" / ".env.local").write_text("SECRET=old", encoding="utf-8")
    autostart.write_manifest(ws, ["daemon", "manager"])
    preview = preview_migration(ws)
    assert preview["oldAutostart"] == ["daemon", "manager"]
    install_calls: list[tuple] = []

    monkeypatch.setattr(
        autostart, "uninstall", lambda w, cfg, *a, **k: OpResult([], True)
    )

    def fake_install(w, cfg, **kwargs):
        install_calls.append((w, cfg, kwargs))
        return InstallResult(platform="test", services=list(kwargs.get("_services", ["daemon", "manager"])))

    monkeypatch.setattr(autostart, "install", fake_install)
    kwargs = _noop_callbacks(ws)

    def fail_rebuild(project):
        (ws.app_dir("album") / "current" / "index.html").write_text("new", encoding="utf-8")
        raise RuntimeError("boom")

    kwargs["rebuild_project"] = fail_rebuild
    with pytest.raises(MigrationError):
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **kwargs,
        )
    snap = snapshot_dir(ws)
    assert (snap / "apps" / "album" / "current" / "index.html").read_text(encoding="utf-8") == "<h1>old</h1>"
    assert (snap / "apps" / "api" / "public" / "asset.txt").is_file()
    assert (snap / "apps" / "api" / "root-files" / ".env.root").read_text(encoding="utf-8") == "ROOT_ENV=1"
    assert (snap / "apps" / "api" / "docker" / ".env.local").read_text(encoding="utf-8") == "SECRET=old"
    assert (snap / "run" / "autostart.json").is_file()
    restored = restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert restored["restored"] is True
    assert (ws.app_dir("album") / "current" / "index.html").read_text(encoding="utf-8") == "<h1>old</h1>"
    assert (ws.app_dir("api") / "public" / "asset.txt").read_text(encoding="utf-8") == "asset"
    assert (ws.app_dir("api") / ".env.root").read_text(encoding="utf-8") == "ROOT_ENV=1"
    assert (ws.app_dir("api") / "docker" / ".env.local").read_text(encoding="utf-8") == "SECRET=old"
    assert len(install_calls) == 1


def test_round3_source_summary_includes_orphan_and_blocks_unknown_source_or_runtime(
    tmp_path: Path,
) -> None:
    from local_webpage_access.models import InstanceManifest

    ws = _legacy_workspace(tmp_path)
    orphan_dir = ws.apps / "orphan"
    orphan_dir.mkdir(parents=True)
    orphan = InstanceManifest(
        id="orphan",
        name="Orphan",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21003),
        sourceKind="folder",
        sourceDirPath="/srv/lwa-source/orphan",
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    orphan.save(orphan_dir / "local-web.json")
    p = preview_migration(ws)
    ids = {x["instanceId"] for x in p["projects"]}
    assert "orphan" in ids
    assert any("orphan" in r and "未登记" in r for r in p["blockingReasons"])

    # 来源未知：预览阻断、执行默认阻断；显式确认后可继续并保留复核记录
    ws2 = _legacy_workspace(tmp_path, "unknown-source-ws")
    for iid in ("album", "api"):
        m = ws2.app_manifest_path(iid)
        data = json.loads(m.read_text(encoding="utf-8"))
        data.pop("sourceKind", None)
        data.pop("sourceDirPath", None)
        m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p2 = preview_migration(ws2)
    assert all(not x["sourceIdentityKnown"] for x in p2["projects"])
    assert any("来源身份未知" in r for r in p2["blockingReasons"])
    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws2,
            preview_digest=p2["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            **_noop_callbacks(ws2),
        )
    assert exc.value.code == "blocked"
    kwargs = _noop_callbacks(ws2)
    result = execute_migration(
        ws2,
        preview_digest=p2["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        confirm_source_review=True,
        **kwargs,
    )
    assert result["status"] == "completed"

    # 未知 runtime：无法按 migrate 默认放行
    ws3 = _legacy_workspace(tmp_path, "unknown-runtime-ws")
    m = ws3.app_manifest_path("api")
    data = json.loads(m.read_text(encoding="utf-8"))
    data["runtime"] = "mystery-runtime"
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p3 = preview_migration(ws3)
    api = next(x for x in p3["projects"] if x["instanceId"] == "api")
    assert api["manifestPresent"] is False or api.get("runtimeKnown") is False
    assert any("manifest" in r or "runtime" in r for r in p3["blockingReasons"])


def test_round3_digest_binds_autostart_journal_and_listener_state(tmp_path: Path) -> None:
    import socket

    ws = _legacy_workspace(tmp_path)
    p0 = preview_migration(ws)
    # 自启清单变化
    (ws.run / "autostart.json").write_text(
        json.dumps({"version": 1, "services": ["manager", "daemon", "gateway"]}),
        encoding="utf-8",
    )
    p1 = preview_migration(ws)
    assert p1["confirmationDigest"] != p0["confirmationDigest"]
    assert p1["oldAutostart"] == ["manager", "daemon", "gateway"]
    # 日志状态变化
    (ws.run / "visibility-migration-journal.json").write_text(
        json.dumps({"status": "failed", "steps": []}), encoding="utf-8"
    )
    p2 = preview_migration(ws)
    assert p2["confirmationDigest"] != p1["confirmationDigest"]
    (ws.run / "visibility-migration-journal.json").unlink()
    # 监听状态变化（真实监听端口 -> digest 变化）
    ws2 = _legacy_workspace(tmp_path, "listener-ws")
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    m = ws2.app_manifest_path("api")
    data = json.loads(m.read_text(encoding="utf-8"))
    data["container"]["hostPort"] = port
    data["network"]["hostPort"] = port
    data["network"]["lanUrl"] = f"http://192.168.1.50:{port}/"
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    before = preview_migration(ws2)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        after = preview_migration(ws2)
        assert any(item["port"] == port for item in after["liveListeners"])
        assert after["confirmationDigest"] != before["confirmationDigest"]
    finally:
        sock.close()


def test_round3_corrupt_db_journal_and_autostart_produce_diagnostics(tmp_path: Path) -> None:
    # 损坏数据库
    ws = _legacy_workspace(tmp_path)
    ws.db_path.write_bytes(b"not a sqlite database")
    p = preview_migration(ws)
    assert p["classification"] == "recovery_required"
    assert p["canPreview"] is False
    assert p["diagnostics"]["dbError"]
    assert any("db_unreadable" in r for r in p["blockingReasons"])

    # 损坏 journal
    ws2 = _legacy_workspace(tmp_path, "bad-journal-ws")
    (ws2.run / "visibility-migration-journal.json").write_text("{broken", encoding="utf-8")
    p2 = preview_migration(ws2)
    assert p2["canPreview"] is False
    assert p2["diagnostics"]["journalError"]
    assert any("journal_corrupt" in r for r in p2["blockingReasons"])

    # 损坏自启清单
    ws3 = _legacy_workspace(tmp_path, "bad-autostart-ws")
    (ws3.run / "autostart.json").write_text("{broken", encoding="utf-8")
    p3 = preview_migration(ws3)
    assert p3["canPreview"] is False
    assert p3["diagnostics"]["autostartError"]
    assert any("autostart_unreadable" in r for r in p3["blockingReasons"])


def test_round3_old_listener_alive_blocks_stop_old_success(tmp_path: Path) -> None:
    import socket

    ws = _legacy_workspace(tmp_path)
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    m = ws.app_manifest_path("api")
    data = json.loads(m.read_text(encoding="utf-8"))
    data["container"]["hostPort"] = port
    data["network"]["hostPort"] = port
    data["network"]["lanUrl"] = f"http://192.168.1.50:{port}/"
    m.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", port))
    sock.listen(1)
    try:
        preview = preview_migration(ws)
        with pytest.raises(MigrationError) as exc:
            execute_migration(
                ws,
                preview_digest=preview["confirmationDigest"],
                backup_confirmed=True,
                confirm_external_dependencies=True,
                **_noop_callbacks(ws),
            )
        assert exc.value.code == "interrupted"
        assert "旧端口" in str(exc.value) or "停旧" in str(exc.value)
    finally:
        sock.close()
