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


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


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