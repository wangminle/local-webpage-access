"""W00/W01–W05 独立复核问题 R01–R13 的回归测试。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from local_webpage_access import gateway_switch as gs
from local_webpage_access import rollback as rb
from local_webpage_access.config import Config, load_config
from local_webpage_access.errors import ConfigError
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_store import get_operation, update_operation
from local_webpage_access.updater import (
    _config_migration_defaults,
    _plan_config_migration,
    migrate_config_defaults,
)
from tests.scripts.test_s3_01_rollback import _h7_instrument, _verify
from tests.scripts.test_visibility_public import (
    FakeGateway__visibility_public_modes,
    _H5Gateway,
    _h5_disable,
    _h5_prepare_two_public_entries,
    _seed,
    preview_publish,
    apply_publish,
    preview_outlet_change,
    apply_outlet_change,
    get_instance_state,
)
from local_webpage_access import hosting, path_alias, rebuild_txn, versions
from local_webpage_access.config import new_workspace_config_text
from local_webpage_access.models import DesiredState, Status
from tests.scripts._helpers import make_container_manifest
from unittest.mock import MagicMock


class _Interrupted(BaseException):
    pass


COMPOSE_CURRENT = "services:\n  app:\n    image: current\n"
COMPOSE_OLD = "services:\n  app:\n    image: old\n"


@pytest.fixture()
def env(tmp_path: Path):
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, "demo")
    _seed(reg, "blog", private=["lan", "tailscale"])
    yield ws, reg, FakeGateway__visibility_public_modes()
    reg.close()


@pytest.fixture()
def deployed(workspace, registry):
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest(
        "demo", status=Status.RUNNING, desiredState=DesiredState.RUNNING
    )
    manifest.appPath = str(workspace.app_current("demo"))
    manifest.container.containerId = "cur-container"
    manifest.container.imageId = "img-current"
    manifest.container.hostPort = 21001
    manifest.container.composePath = str(workspace.app_compose_path("demo"))
    manifest.container.dockerfilePath = str(workspace.app_dockerfile_path("demo"))
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    docker_dir = workspace.app_docker("demo")
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir / "compose.yaml").write_text(COMPOSE_CURRENT, encoding="utf-8")
    (docker_dir / "Dockerfile").write_text("FROM x\n", encoding="utf-8")
    (docker_dir / ".env").write_text("A=1\n", encoding="utf-8")
    b1 = registry.add_build("demo", status="running")
    registry.finish_build(b1, status="success")
    snap = workspace.app_docker("demo") / "builds" / str(b1)
    snap.mkdir(parents=True)
    (snap / "compose.yaml").write_text(COMPOSE_OLD, encoding="utf-8")
    (snap / "Dockerfile").write_text("FROM x\n", encoding="utf-8")
    (snap / ".env").write_text("A=1\n", encoding="utf-8")
    registry.record_build_artifacts(
        b1,
        image_ref=f"lwa-demo-app:b{b1}",
        image_id="img-old",
        source_hash="hash-old",
        config_snapshot=str(snap),
    )
    b2 = registry.add_build("demo", status="running")
    registry.finish_build(b2, status="failed", error_summary="simulated new failure")
    return {"manifest": manifest, "b1": b1, "b2": b2}


@pytest.fixture()
def rt(monkeypatch):
    runtime = MagicMock(name="runtime")
    order: list[str] = []
    tags: list[tuple[str, str]] = []
    runtime.container_id.return_value = "old-container"
    runtime.image_id.return_value = "img-old"
    running = {"state": True}

    def _down(*a, **k):
        order.append("down")
        running["state"] = False

    def _up(*a, **k):
        order.append("up")
        running["state"] = True

    runtime.down.side_effect = _down
    runtime.up.side_effect = _up
    runtime.is_running.side_effect = lambda *a, **k: running["state"]
    monkeypatch.setattr(rb, "DockerRuntime", MagicMock(return_value=runtime))
    monkeypatch.setattr(rebuild_txn, "tag_image", lambda src, dst: tags.append((src, dst)))
    monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", lambda *a, **k: True)
    monkeypatch.setattr("local_webpage_access.versions.image_exists", lambda ref: True)

    def _resolve_latest(repo):
        suffix = f"{repo}:latest"
        for src, dst in reversed(tags):
            if dst == suffix:
                return str(src).removeprefix("sha256:")
        return None

    monkeypatch.setattr(versions, "resolve_repo_image_id", _resolve_latest)
    monkeypatch.setattr(hosting, "stop_or_abort", lambda *a, **k: order.append("stop"))
    return runtime, order, tags


# ---- W01/R01/R07/R08/R13 ------------------------------------------------------


def test_r01_stale_retry_does_not_revoke_same_identity_reauth(env) -> None:
    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="off-previous")
    assert "demo" in first["failed"]
    gateway.fail_apply_instances.clear()
    for on in (False, True):
        cfg = load_config(ws)
        preview = preview_outlet_change(ws, reg, on, config=cfg, gateway=gateway)
        state = apply_outlet_change(
            ws,
            reg,
            on,
            preview_digest=preview["confirmationDigest"],
            confirmed=True,
            config=cfg,
            gateway=gateway,
            operation_id=f"other-{on}",
        )
        assert state["failed"] == {}
    args = dict(
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=42075,
        config=load_config(ws),
        gateway=gateway,
    )
    preview = preview_publish(ws, reg, "demo", **args)
    apply_publish(
        ws,
        reg,
        "demo",
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        **args,
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    gateway.apply_calls.clear()
    result = _h5_disable(ws, reg, config, off, gateway, operation_id="off-previous")
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    assert gateway.apply_calls == []
    assert result["enabled"] is True  # 响应反映实际出口状态（已重新启用）
    assert "demo" in result["superseded"]
    assert load_config(ws).visibility.outlet.enabled is True


def test_r07_interrupted_after_manifest_persisted_before_outlet_save_resumes(env, monkeypatch) -> None:
    import local_webpage_access.config_edit as config_edit

    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    real_save = config_edit.save_workspace_visibility

    def _abort(*args, **kwargs):
        raise _Interrupted("crash before outlet intent persisted")

    monkeypatch.setattr(config_edit, "save_workspace_visibility", _abort)
    with pytest.raises(_Interrupted):
        _h5_disable(ws, reg, config, off, gateway, operation_id="off-r07")
    op = get_operation(reg, "off-r07")
    assert op is not None and op["status"] == "running" and op["stage"] == "cleanup"
    assert isinstance(op["result"], dict) and isinstance(op["result"].get("cleanup"), dict)
    assert load_config(ws).visibility.outlet.enabled is True  # 关闭意图尚未落盘
    monkeypatch.setattr(config_edit, "save_workspace_visibility", real_save)
    result = _h5_disable(ws, reg, config, off, gateway, operation_id="off-r07")
    assert result["possiblyPublic"] is False
    assert load_config(ws).visibility.outlet.enabled is False
    assert get_operation(reg, "off-r07")["status"] == "succeeded"


def test_r07_interrupted_mid_cleanup_preserves_unvisited_pending_entries(
    env, monkeypatch
) -> None:
    """多实例清理中第 1 项落盘后、第 2 项前中断时，持久化 pending 不得丢弃未处理实例。"""
    import local_webpage_access.visibility_service as visibility_service

    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    real_revoke = visibility_service.revoke_public_visibility
    calls: list[str] = []

    def _interrupt_on_second(registry, instance_id, *args, **kwargs):
        calls.append(instance_id)
        if len(calls) == 2:
            raise _Interrupted(f"crash before revoking second instance {instance_id}")
        return real_revoke(registry, instance_id, *args, **kwargs)

    monkeypatch.setattr(visibility_service, "revoke_public_visibility", _interrupt_on_second)
    with pytest.raises(_Interrupted):
        _h5_disable(ws, reg, config, off, gateway, operation_id="off-r07-mid")

    op = get_operation(reg, "off-r07-mid")
    assert op is not None and op["status"] == "running" and op["stage"] == "cleanup"
    persisted_cleanup = (op.get("result") or {}).get("cleanup") or {}
    assert len(calls) == 2
    first_id, second_id = calls[0], calls[1]
    assert first_id in (persisted_cleanup.get("revoked") or [])
    pending_ids = [item.get("instance_id") for item in (persisted_cleanup.get("pending") or [])]
    assert second_id in pending_ids, f"中断前未处理的 {second_id} 不得从持久化 pending 丢失"
    assert first_id not in pending_ids

    monkeypatch.setattr(visibility_service, "revoke_public_visibility", real_revoke)
    resumed = _h5_disable(ws, reg, config, off, gateway, operation_id="off-r07-mid")
    assert resumed["possiblyPublic"] is False
    assert resumed["failed"] == {}
    assert get_instance_state(reg, first_id)["public_mode"] is None
    assert get_instance_state(reg, second_id)["public_mode"] is None
    final_op = get_operation(reg, "off-r07-mid")
    assert final_op is not None and final_op["status"] == "succeeded"
    assert final_op["error"] is None


def test_r08_legacy_partial_success_rechecks_cleanup_and_safe_replay(env) -> None:
    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    gateway.fail_apply_instances = {"demo"}

    def run(op_id: str):
        return _h5_disable(ws, reg, config, off, gateway, operation_id=op_id)

    first = run("off-old")
    for key in ("cleanup", "gatewaySynced", "superseded", "outletDisabled"):
        first.pop(key, None)
    update_operation(
        reg, "off-old", stage="partial_failure", status="succeeded", result=first
    )
    gateway.fail_apply_instances.clear()
    gateway.apply_calls.clear()
    replay = run("off-old")
    assert replay["possiblyPublic"] is False
    assert gateway.apply_calls == ["demo"]
    op = get_operation(reg, "off-old")
    assert op is not None and op["status"] == "succeeded"
    assert op["error"] is None
    assert get_instance_state(reg, "demo")["public_mode"] is None


def test_r08_legacy_missing_generation_never_revokes_new_auth(env) -> None:
    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="off-stale")
    for key in ("cleanup", "gatewaySynced", "superseded", "outletDisabled"):
        first.pop(key, None)
    update_operation(
        reg, "off-stale", stage="partial_failure", status="succeeded", result=first
    )
    gateway.fail_apply_instances.clear()
    for on in (False, True):
        cfg = load_config(ws)
        preview = preview_outlet_change(ws, reg, on, config=cfg, gateway=gateway)
        apply_outlet_change(
            ws,
            reg,
            on,
            preview_digest=preview["confirmationDigest"],
            confirmed=True,
            config=cfg,
            gateway=gateway,
            operation_id=f"clean-reauth-{on}",
        )
    args = dict(
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=42077,
        config=load_config(ws),
        gateway=gateway,
    )
    p = preview_publish(ws, reg, "demo", **args)
    apply_publish(
        ws, reg, "demo", preview_digest=p["confirmation_digest"], confirmed=True, **args
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    gateway.apply_calls.clear()
    stale = _h5_disable(ws, reg, config, off, gateway, operation_id="off-stale")
    assert gateway.apply_calls == []
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    assert "demo" in stale["superseded"]
    assert stale["enabled"] is True
    assert load_config(ws).visibility.outlet.enabled is True


def test_r13_retry_success_clears_previous_operation_error(env) -> None:
    gateway = _H5Gateway()
    ws, reg, config, off = _h5_prepare_two_public_entries(env, gateway)
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="off-new")
    assert "demo" in first["failed"]
    assert (get_operation(reg, "off-new") or {}).get("error")
    gateway.fail_apply_instances.clear()
    _h5_disable(ws, reg, config, off, gateway, operation_id="off-new")
    op = get_operation(reg, "off-new")
    assert op is not None and op["status"] == "succeeded"
    assert op["error"] is None


# ---- W02/R02/R03/R04 ---------------------------------------------------------


def test_r02_generated_files_mismatch_never_starts_compensation(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed"), _verify("passed")])
    monkeypatch.setattr(rb, "_generated_matches", lambda *a: False)
    with pytest.raises(rb.HostingError) as excinfo:
        rb.rollback_instance(workspace, config, registry, "demo")
    assert "生成物" in str(excinfo.value)
    assert order.count("up") == 1
    assert order == ["stop", "up", "route", "verify", "down"]


def test_r03_health_failure_stops_compensation_and_keeps_identity_if_stop_fails(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.errors import DockerError

    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed"), _verify("failed")])
    original_down = runtime.down.side_effect
    calls = {"n": 0}

    def _down_with_second_failure(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 2:
            order.append("down")
            raise DockerError("stop failed", instance_id="demo", action="down")
        return original_down(*args, **kwargs)

    runtime.down.side_effect = _down_with_second_failure
    with pytest.raises(rb.HostingError) as excinfo:
        rb.rollback_instance(workspace, config, registry, "demo")
    assert order[-1] == "down"
    assert "补偿容器停止失败" in str(excinfo.value)
    assert "补偿容器未确认停止" in str(excinfo.value)
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status.value == "failed"
    assert saved.container is not None
    assert saved.container.containerId == "old-container"


def test_r04_route_failure_is_retried_not_reported_success(tmp_path, monkeypatch) -> None:
    from local_webpage_access import port_migration as pm
    from tests.scripts.test_port_migration_p06 import _h8_setup

    ws, preview, before, state = _h8_setup(tmp_path, monkeypatch)
    calls: list[int] = []

    def routes(*a, **kw):
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("temporary route failure")
        return {"ok": True, "status": "verified"}

    with pytest.raises(pm.PortMigrationError):
        pm.apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-r04",
            route_applier=routes,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=lambda stage: RuntimeError("test") if stage == "verify" else None,
            listeners=[],
        )
    journal = pm.read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "rollback_failed"
    assert journal["rollback"]["routeRollbackError"]
    assert "routes_restored" not in journal["rollback"]["completedSteps"]
    calls.clear()
    result = pm.rollback_port_migration(
        ws,
        operation_id="op-r04",
        route_applier=routes,
        service_restarter=lambda *a: {"ok": True},
    )
    assert calls, "第二次回滚必须实际重调路由恢复"
    assert result["status"] == "rolled_back"
    assert result["routeRollbackApplied"] is True
    assert result["routeRollbackError"] is None
    assert "routes_restored" in result["completedSteps"]
    assert result["pendingSteps"] == []


# ---- W03/R05/R11 -------------------------------------------------------------


def test_r05_build_output_root_symlink_rejected_and_old_public_preserved(tmp_path: Path) -> None:
    from local_webpage_access.hosting import find_build_output, sync_dir_from_root
    from local_webpage_access.restricted_fs import RestrictedPathError

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "index.html").write_text("OUTSIDE-SECRET", encoding="utf-8")
    project = tmp_path / "project"
    project.mkdir()
    (project / "dist").symlink_to(outside, target_is_directory=True)
    (project / "web").mkdir()
    (project / "web" / "dist").symlink_to(outside, target_is_directory=True)
    assert find_build_output(project) is None
    assert find_build_output(project, hint="dist") is None
    assert find_build_output(project, hint="web/dist") is None
    public = tmp_path / "public"
    public.mkdir()
    (public / "index.html").write_text("OLD-SITE", encoding="utf-8")
    with pytest.raises(RestrictedPathError):
        sync_dir_from_root(project, "dist", public)
    assert (public / "index.html").read_text(encoding="utf-8") == "OLD-SITE"
    assert not any("OUTSIDE-SECRET" in p.read_text(errors="ignore") for p in public.rglob("*") if p.is_file())


def test_r11_spa_directory_without_index_falls_back_root_for_get_and_head(tmp_path: Path) -> None:
    from tests.scripts.test_builtin_static_server import _request, _serve_dir

    (tmp_path / "index.html").write_text("spa-root", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.txt").write_text("note", encoding="utf-8")
    with _serve_dir(tmp_path, spa_fallback=True) as base:
        for path in ("/docs", "/docs/"):
            assert _request(base + path) == (200, "spa-root")
            assert _request(base + path, method="HEAD") == (200, "")
    with _serve_dir(tmp_path, spa_fallback=False) as base:
        status, body = _request(base + "/docs/")
        assert status == 200 and "Directory listing" in body
        assert _request(base + "/docs")[0] == 200  # urllib 自动跟随 301 到目录列表


# ---- W04/R06 -----------------------------------------------------------------


def test_r06_sqlite_copy_failure_aborts_env_leaves_no_partial_or_temp(
    workspace: Workspace, monkeypatch
) -> None:
    from local_webpage_access import restricted_fs
    from tests.scripts.test_compose import _h10_manifest, generate_env

    workspace.ensure_app_dirs("api")
    src = workspace.app_current("api") / "bookshelf.db"
    data = workspace.app_data("api") / "bookshelf.db"
    payload = b"a" * (1024 * 1024 + 512)
    src.write_bytes(payload)
    manifest = _h10_manifest()
    orig = os.read

    def fail_read(fd, n):
        if os.fstat(fd).st_ino == src.stat().st_ino and os.lseek(fd, 0, 1) > 0:
            raise OSError("simulated read failure")
        return orig(fd, n)

    with monkeypatch.context() as m:
        m.setattr(restricted_fs.os, "read", fail_read)
        with pytest.raises(ConfigError, match="复制源 SQLite 文件失败"):
            generate_env(manifest, workspace, host_port=18000)
    assert not data.exists()
    assert not workspace.app_env_path("api").exists()
    leftovers = [p for p in workspace.app_data("api").iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []
    env_path = generate_env(manifest, workspace, host_port=18000)
    assert env_path.is_file()
    assert data.read_bytes() == payload


# ---- W05/R09/R10/R12 ---------------------------------------------------------


def test_r09_config_write_preserves_concurrent_field(workspace: Workspace) -> None:
    config = Config(staticGateway="builtin")
    config.save(workspace.config_path)
    other = load_config(workspace)
    other.managerTokenRotateHours = 96
    other.save(workspace.config_path)
    gs._write_config_backend(workspace, config, "builtin")
    assert load_config(workspace).managerTokenRotateHours == 96


def test_r09_rollback_config_restores_gateway_fields_only(workspace: Workspace) -> None:
    config = Config(staticGateway="builtin")
    config.save(workspace.config_path)
    reg = Registry(workspace.db_path)
    reg.open()
    try:
        snap = gs._take_snapshot(workspace, reg, "builtin")
        gs._write_config_backend(workspace, config, "caddy")
        other = load_config(workspace)
        other.managerTokenRotateHours = 96
        other.save(workspace.config_path)
        gs._restore_snapshot(workspace, reg, snap)
    finally:
        reg.close()
    final = load_config(workspace)
    assert final.managerTokenRotateHours == 96
    assert final.staticGateway == "builtin"


def test_r10_backups_are_private_even_when_existing_wide(workspace: Workspace) -> None:
    config = Config(staticGateway="builtin")
    config.save(workspace.config_path)
    backup = workspace.config_path.with_suffix(".yml.bak")
    backup.write_text("old", encoding="utf-8")
    backup.chmod(0o644)
    old = os.umask(0o022)
    try:
        gs._backup_yml(workspace, "gateway: caddy\n")
        assert backup.stat().st_mode & 0o077 == 0
        backup.chmod(0o644)
        defaults = _config_migration_defaults()
        data = yaml.safe_load(yaml.safe_dump(defaults, allow_unicode=True, sort_keys=False))
        del data["portPool"]["start"]
        workspace.config_path.write_text(
            yaml.safe_dump(data, allow_unicode=True, sort_keys=False), encoding="utf-8"
        )
        _missing, written = migrate_config_defaults(workspace, load_config(workspace))
        assert written is True
        assert backup.stat().st_mode & 0o077 == 0
    finally:
        os.umask(old)


def test_r12_m24_test_uses_full_config_with_only_nested_key_missing(workspace: Workspace) -> None:
    defaults = _config_migration_defaults()
    data = yaml.safe_load(yaml.safe_dump(defaults, allow_unicode=True, sort_keys=False))
    data["portPool"]["end"] = 23456
    del data["portPool"]["start"]
    raw = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    plan = _plan_config_migration(raw, defaults)
    assert plan.missing == []
    assert plan.nested_done == {"portPool": {"start": Config().portPool.start}}