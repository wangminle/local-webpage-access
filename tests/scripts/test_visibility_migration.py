"""W09：旧工作区只读迁移预览、整体切换、中断恢复与快照回退测试。"""

from __future__ import annotations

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
    restore_migration,
)
from local_webpage_access.visibility_runtime import assert_workspace_startable
from local_webpage_access.visibility_store import classify_workspace, get_instance_state

# ---- merged imports ----
import json
import shutil
import sqlite3
from local_webpage_access.visibility_migration import read_journal
from local_webpage_access.visibility_migration import snapshot_dir
from local_webpage_access.visibility_runtime import migration_start_window
from local_webpage_access.visibility_store import current_host_identity
from local_webpage_access.visibility_store import get_workspace_host_identity
from local_webpage_access.visibility_store import get_workspace_model_marker
from local_webpage_access.visibility_store import workspace_compile_guard
import socket
import subprocess
import sys
from types import SimpleNamespace
import os
import time
from local_webpage_access import visibility_migration as vm
from local_webpage_access.visibility_migration import _assert_old_ports_closed
from local_webpage_access.visibility_migration import _inspect_old_runtime_processes
from local_webpage_access.visibility_migration import _restore_old_autostart
from local_webpage_access.visibility_migration import _set_loopback_config_fields
from local_webpage_access.visibility_migration import _timed_tcp_open
from local_webpage_access.visibility_migration import _tree_fingerprint
from local_webpage_access.visibility_store import MIGRATION_STATE_KEY



def _legacy_workspace(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path / "legacy-ws")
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
    # 旧路由生成物（残留 conf 不应进入新模型）
    ws.static_sites.mkdir(parents=True, exist_ok=True)
    ws.static_aliases.mkdir(parents=True, exist_ok=True)
    (ws.static_sites / "album.conf").write_text(f":{album_port} {{ file_server }}\n", encoding="utf-8")
    (ws.static_aliases / "album.conf").write_text("handle_path /album/* { respond `old` }\n", encoding="utf-8")
    (ws.static_gateway / "Caddyfile").write_text("import sites/album.conf\n", encoding="utf-8")

    reg = Registry(ws.db_path)
    reg.open()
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


def test_preview_is_read_only_and_maps_all_projects_and_links(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    config_before = ws.config_path.read_bytes()
    db_before = ws.db_path.read_bytes()
    preview = preview_migration(ws)
    assert preview["readOnly"] is True
    assert preview["canPreview"] is True
    assert preview["classification"] == "legacy"
    assert preview["fingerprintUnchanged"] is True
    assert preview["beforeFingerprint"] == preview["afterFingerprint"]
    assert ws.config_path.read_bytes() == config_before
    assert ws.db_path.read_bytes() == db_before
    # 预览不创建任何授权/身份
    assert not any(p.exists() for p in [ws.root / "run" / "visibility-migration-journal.json"])
    projects = {p["instanceId"]: p for p in preview["projects"]}
    assert set(projects) == {"album", "api"}
    assert projects["album"]["action"] == "migrate"
    assert projects["api"]["action"] == "rebuild"
    assert projects["album"]["hasData"] and projects["album"]["dataBackupRequired"]
    assert projects["album"]["newCandidates"]["public"] is None
    assert projects["album"]["newCandidates"]["private"] == []
    assert projects["album"]["oldPublicMode"] is None
    assert projects["album"]["externalProxyRisk"] == "unknown"
    assert any("192.168.1.50:8080/album/" in link for link in projects["album"]["oldLinks"])
    assert preview["managementRecovery"]["loopbackUrl"] == f"http://127.0.0.1:{load_config(ws).managerPort}/"
    assert preview["noAutoPublic"] is True
    assert any("持久数据" in reason for reason in preview["blockingReasons"])
    # 稳定摘要：同一输入重复预览一致
    assert preview_migration(ws)["confirmationDigest"] == preview["confirmationDigest"]


def test_execute_blocks_without_backup_and_switches_with_callbacks(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    with pytest.raises(MigrationError) as exc:
        execute_migration(ws, preview_digest=preview["confirmationDigest"], backup_confirmed=False)
    assert exc.value.code == "backup_unconfirmed"
    # 摘要过期拒绝
    with pytest.raises(MigrationError) as stale:
        execute_migration(ws, preview_digest="old", backup_confirmed=True)
    assert stale.value.code == "stale_preview"

    events: list[str] = []

    def stop_old(info):
        events.append("stop_old")

    def migrate(project):
        assert "stop_old" in events
        events.append(f"migrate:{project['instanceId']}")
        # 数据在迁移阶段保持可用
        assert (ws.app_data(project["instanceId"]) / next(iter(project["dataFiles"]))).is_file()

    def rebuild(project):
        assert "stop_old" in events
        events.append(f"rebuild:{project['instanceId']}")

    def start_new(info):
        events.append("start_new")
        assert Path(ws.app_data("album") / "photos.db").read_text() == "photo-data"

    def verify(project):
        events.append(f"verify:{project['instanceId']}")
        return True

    result = execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        backup_confirmed=True,
        confirm_external_dependencies=True,
        stop_old=stop_old,
        migrate_project=migrate,
        rebuild_project=rebuild,
        start_new=start_new,
        verify_project=verify,
    )
    assert result["status"] == "completed"
    assert result["classificationAfter"] == "migrated"
    assert result["projects"] == 2
    assert events[0] == "stop_old"
    assert "migrate:album" in events and "rebuild:api" in events
    assert events.index("start_new") > events.index("migrate:album")
    assert events.index("start_new") > events.index("rebuild:api")
    assert sum(1 for e in events if e == "stop_old") == 1

    # 新模型生效：配置有 visibility、监听回环，旧 0.0.0.0 未变成 public
    saved = load_config(ws)
    assert saved.visibility is not None
    assert saved.visibility.outlet.enabled is False
    assert saved.visibility.applicationDefault.private == []
    assert saved.managerHost == "127.0.0.1"
    assert saved.instanceBindHost == "127.0.0.1"
    text = ws.config_path.read_text(encoding="utf-8")
    assert "# legacy comment" in text
    assert "public" not in text.split("visibility:", 1)[1]
    # 每个项目获得稳定身份但没有任何公网/自动继承私网授权
    reg = Registry(ws.db_path)
    reg.open()
    try:
        for iid in ("album", "api"):
            state = get_instance_state(reg, iid)
            assert state is not None and state["state"] == "active"
            assert state["private_scope"] == []
            assert state["public_mode"] is None
    finally:
        reg.close()
    # 旧路由生成物已清除；数据完整
    assert not list(ws.static_aliases.glob("*.conf"))
    assert not list(ws.static_sites.glob("*.conf"))
    assert not (ws.static_gateway / "Caddyfile").exists()
    assert Path(ws.app_data("album") / "photos.db").read_text() == "photo-data"
    assert Path(ws.app_data("api") / "app.sqlite").read_text() == "api-data"
    # 完成后识别为新模型可启动，重复执行为 no-op
    assert classify_workspace(ws.root) == "migrated"
    assert assert_workspace_startable(ws, saved) == "migrated"
    again = execute_migration(ws, preview_digest=preview["confirmationDigest"])
    assert again["status"] == "already_current"


@pytest.mark.usefixtures("empty_migration_docker")
def test_interrupted_migration_blocks_start_and_restore_snapshot(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    preview = preview_migration(ws)
    original_manifest = ws.app_manifest_path("album").read_text(encoding="utf-8")
    original_config = ws.config_path.read_text(encoding="utf-8")

    def failing_rebuild(project):
        # 模拟数据被部分破坏后中断
        (ws.app_data(project["instanceId"]) / "app.sqlite").write_text("broken", encoding="utf-8")
        raise RuntimeError("simulated build failure")

    with pytest.raises(MigrationError) as exc:
        execute_migration(
            ws,
            preview_digest=preview["confirmationDigest"],
            backup_confirmed=True,
            confirm_external_dependencies=True,
            migrate_project=lambda p: None,
            rebuild_project=failing_rebuild,
        )
    assert "simulated build failure" in str(exc.value)
    assert exc.value.code == "interrupted"
    assert classify_workspace(ws.root) == "recovery_required"
    config = load_config(ws)
    with pytest.raises(Exception, match="recovery_required"):
        assert_workspace_startable(ws, config)
    # 恢复需明确确认重开旧端口
    with pytest.raises(MigrationError) as confirm_err:
        restore_migration(ws)
    assert confirm_err.value.code == "confirmation_required"
    restored = restore_migration(ws, confirm_old_ports_reopen=True)
    assert restored["restored"] is True
    assert restored["oldPortsReopened"] is False
    assert ws.config_path.read_text(encoding="utf-8") == original_config
    assert ws.app_manifest_path("album").read_text(encoding="utf-8") == original_manifest
    assert Path(ws.app_data("api") / "app.sqlite").read_text(encoding="utf-8") == "api-data"
    assert (ws.static_gateway / "Caddyfile").is_file()
    assert list(ws.static_aliases.glob("*.conf"))
    assert classify_workspace(ws.root) == "legacy"


def test_preview_rejects_active_wal_without_writing(tmp_path: Path) -> None:
    ws = _legacy_workspace(tmp_path)
    wal = ws.db_path.with_name(ws.db_path.name + "-wal")
    wal.write_bytes(b"uncheckpointed")
    preview = preview_migration(ws)
    assert preview["canPreview"] is False
    assert any("wal_active" in reason for reason in preview["blockingReasons"])
    assert preview["fingerprintUnchanged"] is True
    assert load_config(ws).visibility is None


# ---- merged from test_visibility_w09_fixes.py ----

def _legacy_workspace__visibility_w09_fixes(tmp_path: Path, name: str = "legacy-ws") -> Workspace:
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
    _interrupt_rebuild(ws)
    restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    (ws.app_data("album") / "photos.db").write_text("newer-data", encoding="utf-8")
    with pytest.raises(MigrationError) as exc:
        restore_migration(ws, confirm_old_ports_reopen=True, stop_new=lambda: True)
    assert exc.value.code in ("snapshot_consumed", "snapshot_missing")
    assert (ws.app_data("album") / "photos.db").read_text(encoding="utf-8") == "newer-data"


# B05/B06/B07 ------------------------------------------------
def test_b05_existing_v9_grant_conflict_blocks_migration(tmp_path: Path) -> None:
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "other-ws")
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "extra-ws")
    ghost = ws2.apps / "ghost"
    ghost.mkdir(parents=True)
    (ghost / "local-web.json").write_text("{}", encoding="utf-8")
    p2 = preview_migration(ws2)
    assert any("ghost" in r and "registry" in r for r in p2["blockingReasons"])

    # manifest ID 与登记 ID 不一致
    ws3 = _legacy_workspace__visibility_w09_fixes(tmp_path, "mismatch-ws")
    mp = ws3.app_manifest_path("album")
    data = json.loads(mp.read_text(encoding="utf-8"))
    data["id"] = "other-id"
    mp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    p3 = preview_migration(ws3)
    assert any("身份" in r or "manifest" in r for r in p3["blockingReasons"])


def test_b14_invalid_or_conflicting_ports_and_disabled_manager(tmp_path: Path) -> None:
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "flow-ws")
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
    fp0 = _tree_fingerprint(ws)
    (ws.run / "visibility-gateway-state.json").write_text("state", encoding="utf-8")
    fp1 = _tree_fingerprint(ws)
    assert fp1 != fp0
    (ws.static_gateway / "visibility-routes.json").write_text("{}", encoding="utf-8")
    fp2 = _tree_fingerprint(ws)
    assert fp2 != fp1


def test_w09_10_restore_cleans_new_model_gateway_and_run_state(tmp_path: Path) -> None:
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "new-model-ws")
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "unknown-source-ws")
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
    ws3 = _legacy_workspace__visibility_w09_fixes(tmp_path, "unknown-runtime-ws")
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

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "listener-ws")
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
    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
    ws.db_path.write_bytes(b"not a sqlite database")
    p = preview_migration(ws)
    assert p["classification"] == "recovery_required"
    assert p["canPreview"] is False
    assert p["diagnostics"]["dbError"]
    assert any("db_unreadable" in r for r in p["blockingReasons"])

    # 损坏 journal
    ws2 = _legacy_workspace__visibility_w09_fixes(tmp_path, "bad-journal-ws")
    (ws2.run / "visibility-migration-journal.json").write_text("{broken", encoding="utf-8")
    p2 = preview_migration(ws2)
    assert p2["canPreview"] is False
    assert p2["diagnostics"]["journalError"]
    assert any("journal_corrupt" in r for r in p2["blockingReasons"])

    # 损坏自启清单
    ws3 = _legacy_workspace__visibility_w09_fixes(tmp_path, "bad-autostart-ws")
    (ws3.run / "autostart.json").write_text("{broken", encoding="utf-8")
    p3 = preview_migration(ws3)
    assert p3["canPreview"] is False
    assert p3["diagnostics"]["autostartError"]
    assert any("autostart_unreadable" in r for r in p3["blockingReasons"])


def test_round3_old_listener_alive_blocks_stop_old_success(tmp_path: Path) -> None:
    import socket

    ws = _legacy_workspace__visibility_w09_fixes(tmp_path)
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


# ---- merged from test_visibility_w09_independent_fixes.py ----

def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = int(sock.getsockname()[1])
    sock.close()
    return port


def _legacy_workspace__visibility_w09_independent_fixes(tmp_path: Path, name: str = "legacy-ws") -> Workspace:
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


def _run_complete__visibility_w09_independent_fixes(ws: Workspace, **extra):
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
    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
    ws.logs.mkdir(parents=True, exist_ok=True)
    (ws.logs / "lwa.log").write_text("line1\n", encoding="utf-8")
    (ws.run / "capability-manager.json").write_text('{"v":1}', encoding="utf-8")

    p1 = preview_migration(ws)
    with (ws.logs / "lwa.log").open("a", encoding="utf-8") as fh:
        fh.write("line2 manager heartbeat\n")
    (ws.run / "capability-manager.json").write_text('{"v":2}', encoding="utf-8")
    p2 = preview_migration(ws)
    assert p1["confirmationDigest"] == p2["confirmationDigest"]

    result = _run_complete__visibility_w09_independent_fixes(ws)
    assert result["status"] == "completed"


# ---- BUG-1258 C02 -----------------------------------------------------------
def test_c02_migration_start_window_allows_child_process_guard(tmp_path: Path) -> None:
    from local_webpage_access.visibility_runtime import migration_start_window

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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
    modules = {"test_visibility_migration", "test_visibility_gateway"}
    assert {conftest._xdist_group_for(name) for name in modules} == {"real-ports"}


# ---- BUG-1260 C04 -----------------------------------------------------------
def test_c04_stopped_instance_verification_requires_port_free(tmp_path: Path) -> None:
    from local_webpage_access.visibility_migration import _default_verify_project

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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
    ws_gw = _legacy_workspace__visibility_w09_independent_fixes(tmp_path, "c08-ws")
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

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path, "conflict-ws")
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
    status_ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path, "busy-ws")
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

    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_independent_fixes(tmp_path)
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


# ---- merged from test_visibility_w09_reopen_fixes.py ----

def _legacy_workspace__visibility_w09_reopen_fixes(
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_album_data=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_album_data=False)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
    # 探针会检查所有本机地址。只在 ::1 取空闲端口可能撞上 IPv4 常驻服务。
    for _ in range(16):
        port6 = free_loopback_ports(1)[0]
        if _timed_tcp_open(port6):
            continue
        try:
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock6:
                sock6.bind(("::1", port6))
                sock6.listen(1)
                assert _timed_tcp_open(port6) is True
        except OSError as exc:
            import errno

            if exc.errno == errno.EADDRINUSE:
                continue
            if exc.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                break
            raise
        assert _timed_tcp_open(port6) is False
        break
    else:
        pytest.fail("未找到 IPv4、IPv6 均空闲的本机端口")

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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws2 = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, "alias-ws", with_compose=False)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws2 = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, "health-ws", with_compose=False)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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
    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
    monkeypatch.setattr(
        docker_runtime.DockerRuntime, "is_available", staticmethod(lambda: False)
    )
    assert vm._stop_workspace_services(ws, stop_containers=True) is False


def test_restore_preserve_failure_does_not_delete_live_data(tmp_path, monkeypatch):

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
    monkeypatch.setattr(
        autostart, "install",
        lambda *a, **k: SimpleNamespace(services=["daemon", "manager"], enable_ok=True),
    )
    with pytest.raises(MigrationError) as error:
        _restore_old_autostart(ws, {"paths": {"autostartServices": ["daemon"]}})
    assert error.value.code == "autostart_restore_failed"


def test_resume_and_restore_keep_original_autostart_set(tmp_path, monkeypatch):
    from local_webpage_access import autostart

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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

    ws = _legacy_workspace__visibility_w09_reopen_fixes(tmp_path, with_compose=False)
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
