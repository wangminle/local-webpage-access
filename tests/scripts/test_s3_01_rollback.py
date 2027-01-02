"""S3-01 有限回滚：rollback_instance 编排、D8 确认、revision CAS、daemon 自愈、CLI。

覆盖契约：
- 回滚到指定/默认上一可用版本：停当前容器 → 恢复快照生成物 → 目标镜像打回 latest
  → up → 验证 → lastOperation(rollback, succeeded) + revision +1 + 别名守卫；
- 回滚后验证失败：补偿恢复原生成物与原镜像并重新 up，抛 HostingError，操作记 failed；
- preStart/buildHooks 含迁移命令时未 --yes 抛 RollbackNeedsYes，零副作用；
- expected_revision 不符抛 revision_conflict；
- daemon 自愈 selfHealPreferLastGood：最近操作失败且容器缺失时优先拉回上一可用版本，
  失败回退 start_instance；
- CLI：lwa versions / lwa rollback 输出与退出码。
"""

from __future__ import annotations

import contextlib
import json
from unittest.mock import MagicMock

import pytest

from local_webpage_access import hosting, path_alias, rebuild_txn, rollback, versions
from local_webpage_access.errors import DockerError, HostingError, LifecycleError
from local_webpage_access.models import DesiredState, InstanceManifest, Status
from tests.scripts._helpers import make_container_manifest

# ---- merged imports ----
import subprocess
from pathlib import Path
import os
import threading
from types import SimpleNamespace
from local_webpage_access.config import Config
from local_webpage_access.consistency import CONSISTENCY_EVENT_TYPE
from local_webpage_access.consistency import collect_drifts
from local_webpage_access.consistency import run_consistency_patrol
from local_webpage_access.daemon import run_watcher
from local_webpage_access.doctor import STATUS_OK
from local_webpage_access.doctor import STATUS_WARN
from local_webpage_access.doctor import check_state_consistency
from local_webpage_access.models import ContainerConfig
from local_webpage_access.models import Kind
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import StaticConfig
import zipfile
from fastapi.testclient import TestClient
from typer.testing import CliRunner
from local_webpage_access.cli import app as cli_app
from local_webpage_access.config import PortPool
from local_webpage_access.manager_api import create_app
from local_webpage_access.manager_api import ensure_token
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.registry.connection import CURRENT_SCHEMA_VERSION
from local_webpage_access.registry.connection import get_schema_version
from local_webpage_access.timeline import build_timeline
from local_webpage_access.timeline import format_timeline_lines
from local_webpage_access.cli import app
from local_webpage_access.instance_settings import update_instance_settings
import inspect
from typing import Any
from fastapi import FastAPI
from local_webpage_access.config import example_config_text
from local_webpage_access.lifecycle import _compute_config_fingerprint
from tests.scripts import test_s3_01_rollback as s301
import functools
import plistlib
from local_webpage_access import autostart as asm
from local_webpage_access import workspace_migrate as wm
from local_webpage_access.hosting import _frontend_needs_pm_shims
from local_webpage_access.hosting import _resolve_host_build_command
from local_webpage_access.hosting import _split_shell_and_segments
from tests.scripts.test_autostart import _fake_runner
import socket
import textwrap
import time
import urllib.request
import uuid
from tests.scripts.conftest import requires_docker_opt_in

COMPOSE_CURRENT = "services:\n  app:\n    image: current\n"
COMPOSE_OLD = "services:\n  app:\n    image: old\n"


@pytest.fixture()
def deployed(workspace, registry):
    """running 容器实例：当前构建 b2（img-current），历史可用 b1（img-old + 快照）。"""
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
    registry.finish_build(b2, status="failed", error_summary="模拟新版本验证失败")
    return {"manifest": manifest, "b1": b1, "b2": b2}


@pytest.fixture()
def rt(monkeypatch):
    """mock DockerRuntime，记录 down/up 顺序与 tag 操作。"""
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
    monkeypatch.setattr(rollback, "DockerRuntime", MagicMock(return_value=runtime))
    monkeypatch.setattr(
        rebuild_txn, "tag_image", lambda src, dst: tags.append((src, dst))
    )
    monkeypatch.setattr(
        path_alias, "maybe_verify_alias_after_start", lambda *a, **k: True
    )
    monkeypatch.setattr("local_webpage_access.versions.image_exists", lambda ref: True)

    def _resolve_latest(repo):
        suffix = f"{repo}:latest"
        for src, dst in reversed(tags):
            if dst == suffix:
                return str(src).removeprefix("sha256:")
        return None

    monkeypatch.setattr(versions, "resolve_repo_image_id", _resolve_latest)
    monkeypatch.setattr(
        hosting, "stop_or_abort", lambda *a, **k: order.append("stop")
    )
    return runtime, order, tags


def _verify(status: str):
    return {
        "overall_status": status,
        "liveness_passed": status != "failed",
        "mandatory_all_passed": status != "failed",
        "optional_warnings": [],
        "probe_notes": [],
        "observed_capabilities": [],
    }


# ---- 成功路径 -----------------------------------------------------------------


def test_rollback_to_previous_good(workspace, registry, config, deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    before = registry.get_revision("demo")

    manifest = rollback.rollback_instance(workspace, config, registry, "demo")

    assert order == ["stop", "up"]
    assert (f"lwa-demo-app:b{deployed['b1']}", "lwa-demo-app:latest") in tags
    # 快照生成物已恢复到 docker/
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_OLD
    assert manifest.status == Status.RUNNING
    assert manifest.container.imageId == "img-old"
    assert manifest.container.containerId == "old-container"
    op = registry.get_instance("demo")["last_operation_json"]
    op = json.loads(op)
    assert op["kind"] == "rollback" and op["status"] == "succeeded"
    assert op["toBuildId"] == deployed["b1"]
    assert registry.get_revision("demo") == before + 1
    events = registry.list_events("demo")
    assert any(e["event_type"] == "rollback" for e in events)


def test_rollback_explicit_to_build(workspace, registry, config, deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    manifest = rollback.rollback_instance(
        workspace, config, registry, "demo", to_build_id=deployed["b1"]
    )
    assert manifest.container.imageId == "img-old"


def test_rollback_uses_alias_guard(workspace, registry, config, deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    calls: list[str] = []

    def _guard(ws, cfg, reg, iid, manifest, **k):
        calls.append(iid)
        return True

    monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", _guard)
    rollback.rollback_instance(workspace, config, registry, "demo")
    assert calls == ["demo"]


# ---- 失败与守卫 ----------------------------------------------------------------


def test_rollback_verification_failure_restores_previous(workspace, registry, config,
                                                         deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    outcomes = [_verify("failed"), _verify("passed")]

    def _verify_seq(*a, **k):
        return outcomes.pop(0)

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _verify_seq)
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")

    assert "已恢复原版本" in str(excinfo.value)
    assert order == ["stop", "up", "down", "up"]
    # 原生成物与原镜像恢复
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_CURRENT
    assert ("img-current", "lwa-demo-app:latest") in tags
    op = json.loads(registry.get_instance("demo")["last_operation_json"])
    assert op["kind"] == "rollback" and op["status"] == "failed"


def test_rollback_compensation_verification_failure_reports_unrecovered(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """BUG-812：补偿 up 成功不代表服务存活——原版本验证不过时不得登记 running。"""
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    outcomes = [_verify("failed"), _verify("failed")]

    def _verify_seq(*a, **k):
        return outcomes.pop(0)

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _verify_seq)
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")

    assert "未能恢复原版本" in str(excinfo.value)
    assert "验证未通过" in str(excinfo.value)
    assert order == ["stop", "up", "down", "up", "down"]
    # 未确认恢复：补偿健康验证失败后停下容器并核实路由隔离；确认停止后清 containerId
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None and saved.container.containerId is None
    assert registry.get_instance("demo")["status"] == Status.FAILED.value
    op = json.loads(registry.get_instance("demo")["last_operation_json"])
    assert op["kind"] == "rollback" and op["status"] == "failed"


def test_rollback_tag_failure_after_stop_recovers_original(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """BUG-799：停机成功后、改写 latest 前的失败（docker tag 抛错）也必须补偿。

    旧代码以 switched（已恢复快照+打回 latest）为补偿门槛：此窗口失败会按
    「现场未被改写」收尾——容器已停无人拉起，且快照生成物已被恢复成旧版。
    """
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    attempts = {"n": 0}

    def _tag_fail_first(src, dst):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise DockerError("docker tag 拒绝", instance_id="demo", action="tag")
        tags.append((src, dst))

    monkeypatch.setattr(rebuild_txn, "tag_image", _tag_fail_first)
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )

    with pytest.raises(HostingError, match="已恢复原版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")

    # 停机 → 补偿 down → 恢复原生成物 → 原镜像打回 latest → up 拉回原版本
    assert order == ["stop", "down", "up"]
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_CURRENT
    assert tags == [("img-current", "lwa-demo-app:latest")]
    op = json.loads(registry.get_instance("demo")["last_operation_json"])
    assert op["kind"] == "rollback" and op["status"] == "failed"


def test_rollback_missing_snapshot_after_stop_recovers_original(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """BUG-799 同窗口：快照在选定后、恢复前消失（TOCTOU）——同样补偿拉回原版本。"""
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    monkeypatch.setattr(versions, "restore_config_snapshot", lambda *a, **k: False)
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )

    with pytest.raises(HostingError, match="已恢复原版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")

    assert order == ["stop", "down", "up"]
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_CURRENT
    assert tags == [("img-current", "lwa-demo-app:latest")]


def test_rollback_requires_yes_when_prestart_migration(workspace, registry, config,
                                                       deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    manifest = deployed["manifest"]
    manifest.preStart = "alembic upgrade head"
    manifest.save(workspace.app_manifest_path("demo"))
    with pytest.raises(rollback.RollbackNeedsYes):
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert order == [] and tags == []
    # 生成物未被改动
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_CURRENT


def test_rollback_build_hooks_migration_also_requires_yes(workspace, registry, config,
                                                          deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    manifest = deployed["manifest"]
    manifest.buildHooks = ["npx prisma migrate deploy"]
    manifest.save(workspace.app_manifest_path("demo"))
    with pytest.raises(rollback.RollbackNeedsYes):
        rollback.rollback_instance(workspace, config, registry, "demo", yes=False)


def test_rollback_yes_proceeds_with_migration_warning(workspace, registry, config,
                                                      deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    manifest = deployed["manifest"]
    manifest.preStart = "alembic upgrade head"
    manifest.save(workspace.app_manifest_path("demo"))
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    rollback.rollback_instance(workspace, config, registry, "demo", yes=True)
    assert order == ["stop", "up"]


def test_rollback_unknown_target(workspace, registry, config, deployed, rt) -> None:
    runtime, order, tags = rt
    with pytest.raises(HostingError):
        rollback.rollback_instance(workspace, config, registry, "demo", to_build_id=9999)
    with pytest.raises(HostingError):
        rollback.rollback_instance(workspace, config, registry, "demo", to_build_id=deployed["b2"])
    assert order == []


def test_rollback_revision_conflict(workspace, registry, config, deployed, rt) -> None:
    runtime, order, tags = rt
    with pytest.raises(LifecycleError) as excinfo:
        rollback.rollback_instance(
            workspace, config, registry, "demo", expected_revision=999
        )
    assert excinfo.value.code == "revision_conflict"
    assert order == []


def test_rollback_rejects_static_instance(workspace, registry, config, rt) -> None:
    from tests.scripts._helpers import make_static_manifest

    runtime, order, tags = rt
    workspace.ensure_app_dirs("stat")
    manifest = make_static_manifest("stat")
    manifest.save(workspace.app_manifest_path("stat"))
    registry.upsert_from_manifest(manifest)
    with pytest.raises(HostingError):
        rollback.rollback_instance(workspace, config, registry, "stat")
    assert order == [] and tags == []


# ---- daemon 自愈 ----------------------------------------------------------------


def _reconcile_with(workspace, registry, cfg, restarter):
    from local_webpage_access import daemon

    return daemon.reconcile(
        workspace, cfg, registry, restarter=restarter, monotonic=lambda: 10_000.0
    )


def _patch_observe_failed(monkeypatch) -> None:
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.observe_status",
        lambda *a, **k: Status.FAILED,
    )


def _patch_container_missing(monkeypatch) -> MagicMock:
    """容器确实不存在：严格查询（含已退出容器）成功并返回 None。"""
    runtime = MagicMock(name="daemon-runtime")
    runtime.container_id.return_value = None
    runtime.container_id_strict.return_value = None
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime",
        MagicMock(return_value=runtime),
    )
    return runtime


def test_daemon_self_heal_prefers_last_good(workspace, registry, config, deployed,
                                            rt, monkeypatch) -> None:
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    probe = _patch_container_missing(monkeypatch)
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == []  # 未回退常规 start_instance
    # 走回滚：停 → up 旧版本
    assert order == ["stop", "up"]
    assert (f"lwa-demo-app:b{deployed['b1']}", "lwa-demo-app:latest") in tags
    probe.container_id_strict.assert_called_with("demo", all_containers=True)
    assert any(
        e["event_type"] == "rollback_self_heal"
        for e in registry.list_events("demo")
    )


def test_daemon_self_heal_rollback_fails_falls_back_to_restart(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    _patch_container_missing(monkeypatch)
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    # 回滚验证必败 → 补偿后抛错 → 回退 start_instance
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("failed")
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]


def test_daemon_self_heal_disabled_falls_back_to_restart(workspace, registry, config,
                                                         deployed, rt, monkeypatch) -> None:
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    _patch_container_missing(monkeypatch)
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": False})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]  # 回退到常规 start_instance
    assert order == []


def test_daemon_self_heal_skips_when_container_present(workspace, registry, config,
                                                       deployed, rt, monkeypatch) -> None:
    """容器仍在（如旧版本仍服务）→ 不触发回滚，走常规 start。"""
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    present = MagicMock(name="daemon-runtime")
    present.container_id.return_value = "cur-container"
    present.container_id_strict.return_value = "cur-container"
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime",
        MagicMock(return_value=present),
    )
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]
    assert order == []
    present.container_id_strict.assert_called_with("demo", all_containers=True)


def test_daemon_self_heal_skips_when_last_op_ok(workspace, registry, config, deployed,
                                                rt, monkeypatch) -> None:
    """最近一次操作不是失败 → 不触发回滚。"""
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    _patch_container_missing(monkeypatch)
    registry.update_last_operation(
        "demo",
        {"kind": "stop", "status": "succeeded", "startedAt": "t", "source": "cli"},
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]
    assert order == []


# ---- CLI ----------------------------------------------------------------------


@pytest.fixture()
def ws_config(workspace, config):
    """CLI 测试需要 local-web.yml 才能定位工作区。"""
    workspace.config_path.write_text(config.to_yaml(), encoding="utf-8")
    return workspace


def test_cli_versions_lists_builds(ws_config, registry, config, deployed, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    monkeypatch.chdir(ws_config.root)
    monkeypatch.setattr(
        "local_webpage_access.versions.image_exists", lambda ref: ref.endswith(f":b{deployed['b1']}")
    )
    monkeypatch.setattr(
        "local_webpage_access.versions.image_disk_usage_bytes", lambda refs: 42
    )
    result = CliRunner().invoke(app, ["versions", "demo"])
    assert result.exit_code == 0, result.output
    assert f"b{deployed['b1']}" in result.output
    assert "hash-old" in result.output
    assert "success" in result.output
    assert "占用" in result.output


def test_cli_versions_rejects_static(ws_config, registry, config, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from tests.scripts._helpers import make_static_manifest

    ws_config.ensure_app_dirs("stat")
    manifest = make_static_manifest("stat")
    manifest.save(ws_config.app_manifest_path("stat"))
    registry.upsert_from_manifest(manifest)
    monkeypatch.chdir(ws_config.root)
    result = CliRunner().invoke(app, ["versions", "stat"])
    assert result.exit_code == 1


def test_cli_rollback_success(ws_config, registry, config, deployed, rt, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runtime, order, tags = rt
    monkeypatch.chdir(ws_config.root)
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    result = CliRunner().invoke(app, ["rollback", "demo", "--yes"])
    assert result.exit_code == 0, result.output
    assert "已回滚实例：demo" in result.output
    assert order == ["stop", "up"]


def test_cli_rollback_migration_requires_yes(ws_config, registry, config, deployed,
                                             rt, monkeypatch) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    runtime, order, tags = rt
    manifest = deployed["manifest"]
    manifest.preStart = "alembic upgrade head"
    manifest.save(ws_config.app_manifest_path("demo"))
    monkeypatch.chdir(ws_config.root)
    result = CliRunner().invoke(app, ["rollback", "demo"])
    assert result.exit_code == 1
    assert "--yes" in result.output
    assert "数据库" in result.output  # D8 醒目提示
    assert order == []


def test_status_shows_retained_usage(ws_config, registry, config, deployed, monkeypatch) -> None:
    """lwa status <id> 对容器实例显示保留版本占用；无产物行时不显示。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    monkeypatch.chdir(ws_config.root)
    monkeypatch.setattr(
        "local_webpage_access.versions.image_disk_usage_bytes", lambda refs: 1024
    )
    monkeypatch.setattr(
        "local_webpage_access.status.sync_status", lambda *a, **k: None
    )

    # 无成功产物行（b1 是旧成功行）——先清掉 versions 占用显示条件
    result = CliRunner().invoke(app, ["status", "demo"])
    assert result.exit_code == 0, result.output
    assert "保留版本" in result.output
    assert "1.0KiB" in result.output


# ---- hosting 集成：成功部署留档 + GC --------------------------------------------


def test_host_container_archives_build_and_runs_gc(workspace, registry, config,
                                                   deployed, monkeypatch) -> None:
    """S3-01：host_container 成功路径——build 后打 b<id> 标签 + 生成物快照 +
    builds 行产物信息；部署成功后以新镜像为 in-use 执行 GC。"""
    rt = MagicMock(name="runtime")
    rt.is_running.return_value = True
    # 观测到的容器镜像即新镜像（GC 的 in-use 依据）
    rt.image_id.return_value = "img-new"
    rt.container_id.return_value = "new-container"
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(rebuild_txn, "tag_image", lambda *a, **k: None)
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a: None,
    )
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild",
                        lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "passed", "liveness_passed": True,
            "mandatory_all_passed": True, "optional_warnings": [],
            "probe_notes": [], "observed_capabilities": [],
        },
    )
    monkeypatch.setattr(
        "local_webpage_access.versions.resolve_repo_image_id", lambda repo: "img-new"
    )
    gc_calls: list[dict] = []
    monkeypatch.setattr(
        "local_webpage_access.versions.gc_build_artifacts",
        lambda *a, **k: gc_calls.append(k) or {"kept": [], "removed": []},
    )
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.preStart = "alembic upgrade head"
    manifest.save(workspace.app_manifest_path("demo"))

    hosting.host_container(workspace, config, registry, "demo")

    rows = {int(r["id"]): r for r in registry.list_builds("demo")}
    build_id = max(rows)
    assert rows[build_id]["image_ref"] == f"lwa-demo-app:b{build_id}"
    assert rows[build_id]["image_id"] == "img-new"
    assert rows[build_id]["source_hash"]  # 源码目录指纹已回写
    snap = workspace.app_docker("demo") / "builds" / str(build_id)
    assert (snap / "compose.yaml").is_file()
    assert (snap / "migration-commands.txt").read_text(encoding="utf-8") == "alembic upgrade head"
    # GC 以新镜像为 in-use 触发
    assert len(gc_calls) == 1
    assert gc_calls[0].get("in_use_image_id") == "img-new"


# ---- 默认回滚目标不得是当前在用版本 ----------------------------------------------------


def _add_current_good_build(workspace, registry, *, image_id: str = "img-current") -> int:
    """当前在用版本对应的**成功**构建（最新一条，带镜像引用与完整快照）。"""
    build_id = registry.add_build("demo", status="running")
    registry.finish_build(build_id, status="success")
    snap = workspace.app_docker("demo") / "builds" / str(build_id)
    snap.mkdir(parents=True)
    (snap / "compose.yaml").write_text(COMPOSE_CURRENT, encoding="utf-8")
    (snap / "Dockerfile").write_text("FROM x\n", encoding="utf-8")
    (snap / ".env").write_text("A=1\n", encoding="utf-8")
    registry.record_build_artifacts(
        build_id,
        image_ref=f"lwa-demo-app:b{build_id}",
        image_id=image_id,
        source_hash=f"hash-{build_id}",
        config_snapshot=str(snap),
    )
    return build_id


def test_default_rollback_skips_the_version_currently_in_use(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """当前版本自身的构建是最近一个成功构建：未指定 --to 时必须退到更早的 b1，
    而不是把当前版本当“上一可用版本”原地重部署。"""
    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    current_build = _add_current_good_build(workspace, registry)

    manifest = rollback.rollback_instance(workspace, config, registry, "demo")

    assert (f"lwa-demo-app:b{deployed['b1']}", "lwa-demo-app:latest") in tags
    assert all(src != f"lwa-demo-app:b{current_build}" for src, _dst in tags)
    assert manifest.container.imageId == "img-old"
    op = json.loads(registry.get_instance("demo")["last_operation_json"])
    assert op["toBuildId"] == deployed["b1"]


def test_select_rollback_target_excludes_in_use_image_with_sha256_prefix(
    workspace, registry, deployed, monkeypatch
) -> None:
    monkeypatch.setattr("local_webpage_access.versions.image_exists", lambda ref: True)
    current_build = _add_current_good_build(workspace, registry)

    # 不排除：最新成功构建（当前版本自身）被选中——这正是需要 exclude 的原因
    assert rollback.select_rollback_target(workspace, registry, "demo")["id"] == current_build
    # 排除在用镜像（容忍 docker 的 sha256: 前缀写法）：选中更早的 b1
    for in_use in ("img-current", "sha256:img-current"):
        target = rollback.select_rollback_target(
            workspace, registry, "demo", exclude_image_id=in_use
        )
        assert target is not None and target["id"] == deployed["b1"]


def test_default_rollback_with_only_current_version_errors_without_side_effects(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """没有比当前更早的可用版本：明确报错，不停容器、不改镜像。"""
    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    # 去掉历史版本 b1 的镜像可用性，只剩当前版本自身
    _add_current_good_build(workspace, registry)
    monkeypatch.setattr(
        "local_webpage_access.versions.image_exists",
        lambda ref: not ref.endswith(f":b{deployed['b1']}"),
    )

    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")

    assert "没有可回滚的留档版本" in str(excinfo.value)
    assert order == [] and tags == []


# ---- P1/P2：锁外提交、回滚钉住、补偿身份收敛 ------------------------------------------


def test_rollback_commit_inside_lock_does_not_overwrite_concurrent_stop(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """回滚成功落盘必须在实例锁内。锁释放后并发 stop 写入 STOPPED，不得被锁外 save 盖回 RUNNING。"""
    from local_webpage_access.lifecycle import instance_lock as real_lock
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )

    @contextlib.contextmanager
    def wrapping_lock(ws, iid, **kwargs):
        with real_lock(ws, iid, **kwargs):
            yield
        stopped = InstanceManifest.load(ws.app_manifest_path(iid))
        stopped.status = Status.STOPPED
        stopped.desiredState = DesiredState.STOPPED
        stopped.save(ws.app_manifest_path(iid))
        registry.update_status(
            iid, Status.STOPPED.value, desired_state=DesiredState.STOPPED.value
        )

    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", wrapping_lock)
    rollback.rollback_instance(workspace, config, registry, "demo")
    final = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert final.status == Status.STOPPED
    assert final.desiredState == DesiredState.STOPPED
    row = registry.get_instance("demo")
    assert row["status"] == Status.STOPPED.value


def test_rollback_pins_so_start_does_not_rerender_current_source(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """回滚后 start/restart 不得按当前源码重渲染生成物（否则等于重新部署新版本）。"""
    from local_webpage_access.lifecycle import _deployed_action
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    rollback.rollback_instance(workspace, config, registry, "demo")
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    fps = manifest.deploymentFingerprints or {}
    assert fps.get("rollbackBuildId") == deployed["b1"]
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_OLD

    called: list[int] = []

    def _boom(*_a, **_k):
        called.append(1)
        raise AssertionError("回滚钉住期间不得 converge 当前源码")

    monkeypatch.setattr(
        "local_webpage_access.generated_convergence.converge_generated_artifacts", _boom
    )
    action, changed = _deployed_action(workspace, config, registry, "demo", manifest)
    assert action == "none" and changed == []
    assert called == []
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_OLD


def test_rollback_compensation_refreshes_identity_after_reup(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """补偿 up 之后必须观测新 containerId/imageId 并写回，状态收敛为 RUNNING。"""
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    runtime.container_id.return_value = "compensated-cid"
    runtime.image_id.return_value = "img-current"
    # 首次（回滚主路径）验证失败触发补偿；补偿 up 后的实证验证（BUG-812）通过
    outcomes = [_verify("failed"), _verify("passed")]

    def _verify_seq(*a, **k):
        return outcomes.pop(0)

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _verify_seq)
    with pytest.raises(HostingError, match="已恢复原版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")

    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert manifest.container.containerId == "compensated-cid"
    assert manifest.container.imageId == "img-current"
    assert manifest.status == Status.RUNNING
    row = registry.get_instance("demo")
    assert row["status"] == Status.RUNNING.value
    container = registry.get_container("demo") or {}
    assert container.get("container_id") == "compensated-cid"


def test_rollback_rereads_state_inside_lock(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """等锁期间写入的 manifest / 生成物必须在锁内重读，成功落盘不得盖回锁前副本。"""
    from local_webpage_access.lifecycle import instance_lock as real_lock
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )

    @contextlib.contextmanager
    def wrapping_lock(ws, iid, **kwargs):
        fresh = InstanceManifest.load(ws.app_manifest_path(iid))
        fresh.buildHooks = ["echo configured"]
        fresh.save(ws.app_manifest_path(iid))
        with real_lock(ws, iid, **kwargs):
            yield

    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", wrapping_lock)
    rollback.rollback_instance(workspace, config, registry, "demo")
    final = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert final.buildHooks == ["echo configured"]


def test_rollback_compensation_uses_files_seen_inside_lock(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """补偿必须恢复进锁时的现场，不得用锁前读到的旧生成物撤销期间已完成的回滚。"""
    from local_webpage_access.lifecycle import instance_lock as real_lock
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    # 首次（回滚主路径）验证失败触发补偿；补偿 up 后的实证验证（BUG-812）通过
    outcomes = [_verify("failed"), _verify("passed")]

    def _verify_seq(*a, **k):
        return outcomes.pop(0)

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _verify_seq)
    newer = "services:\n  app:\n    image: concurrent\n"

    @contextlib.contextmanager
    def wrapping_lock(ws, iid, **kwargs):
        docker_dir = ws.app_docker(iid)
        (docker_dir / "compose.yaml").write_text(newer, encoding="utf-8")
        fresh = InstanceManifest.load(ws.app_manifest_path(iid))
        fresh.container.imageId = "img-concurrent"
        fresh.save(ws.app_manifest_path(iid))
        with real_lock(ws, iid, **kwargs):
            yield

    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", wrapping_lock)
    runtime.image_id.return_value = "img-concurrent"
    with pytest.raises(HostingError, match="已恢复原版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == newer
    assert ("img-concurrent", "lwa-demo-app:latest") in tags


def test_rollback_rechecks_migration_inside_lock(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """等锁期间新增的迁移命令必须在锁内再次拦截，且尚未停机。"""
    from local_webpage_access.lifecycle import instance_lock as real_lock
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt

    @contextlib.contextmanager
    def wrapping_lock(ws, iid, **kwargs):
        fresh = InstanceManifest.load(ws.app_manifest_path(iid))
        fresh.buildHooks = ["alembic upgrade head"]
        fresh.save(ws.app_manifest_path(iid))
        with real_lock(ws, iid, **kwargs):
            yield

    monkeypatch.setattr("local_webpage_access.lifecycle.instance_lock", wrapping_lock)
    with pytest.raises(rollback.RollbackNeedsYes):
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert order == []


def test_rollback_compensation_up_failure_does_not_claim_running(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """补偿 up 失败时不得仍登记 running，也不得声称已恢复原版本。"""
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    calls = {"n": 0}

    def _up(*_a, **_k):
        calls["n"] += 1
        order.append("up")
        if calls["n"] >= 2:
            raise DockerError("up failed", instance_id="demo")

    runtime.up.side_effect = _up
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("failed")
    )
    with pytest.raises(HostingError, match="未能恢复原版本") as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "已恢复原版本" not in str(excinfo.value)
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert manifest.status == Status.FAILED
    assert manifest.container.containerId is None
    row = registry.get_instance("demo")
    assert row["status"] == Status.FAILED.value
    container = registry.get_container("demo") or {}
    assert not container.get("container_id")


def test_rollback_syncs_fingerprints_so_change_action_is_not_full_rebuild(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """回滚必须把 deploymentFingerprints 同步成留档基线；否则 _fingerprint_change_action
    会因 imageId 不一致返回 full_rebuild，普通 restart 把当前源码再部署回来。"""
    from local_webpage_access.lifecycle import (
        _compute_deployment_fingerprints,
        _fingerprint_change_action,
    )
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    before = InstanceManifest.load(workspace.app_manifest_path("demo"))
    before.deploymentFingerprints = {
        "sourceHash": "new-src",
        "planHash": "new-plan",
        "configHash": "new-cfg",
        "buildConfigHash": "new-build",
        "runtimeConfigHash": "new-rt",
        "imageId": "img-current",
    }
    before.save(workspace.app_manifest_path("demo"))

    rollback.rollback_instance(workspace, config, registry, "demo")
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    fps = manifest.deploymentFingerprints or {}
    assert fps.get("imageId") == "img-old"
    assert fps.get("rollbackBuildId") == deployed["b1"]
    current = _compute_deployment_fingerprints(workspace, manifest)
    action, changed = _fingerprint_change_action(fps, current)
    assert action == "none", changed


def test_rollback_rewrites_restored_host_port_before_verify(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """快照 .env 的 HOST_PORT 可能是历史分配；验证与登记必须用当前 hostPort。"""
    from local_webpage_access.models import InstanceManifest

    runtime, order, tags = rt
    snap = workspace.app_docker("demo") / "builds" / str(deployed["b1"])
    (snap / ".env").write_text("HOST_PORT=18000\nA=1\n", encoding="utf-8")
    seen: list[int] = []

    def _capture(port, *a, **k):
        seen.append(port)
        return _verify("passed")

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _capture)
    rollback.rollback_instance(workspace, config, registry, "demo")
    env_text = (workspace.app_docker("demo") / ".env").read_text(encoding="utf-8")
    assert "HOST_PORT=21001" in env_text
    assert "HOST_PORT=18000" not in env_text
    assert seen == [21001]
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert manifest.container.hostPort == 21001


def _host_mocks(monkeypatch, registry, *, running: bool, image_id: str, verify_failed: bool):
    """host_container 的 Docker/生成器替身。build 成功时把 builds 行标成 success。"""
    rt = MagicMock(name="runtime")
    rt.is_running.return_value = running
    rt.image_id.return_value = image_id
    rt.container_id.return_value = "new-container"
    tags: list[tuple[str, str]] = []

    def _build(iid, *, build_id=None, **_k):
        if build_id is not None:
            registry.finish_build(build_id, status="success")

    rt.build.side_effect = _build
    rt.status.return_value = None
    rt.inspect_state.return_value = {}
    rt.logs.return_value = ""
    monkeypatch.setattr(hosting, "DockerRuntime", MagicMock(return_value=rt))
    monkeypatch.setattr(rebuild_txn, "tag_image", lambda src, dst: tags.append((src, dst)))
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *a: None,
    )
    monkeypatch.setattr(hosting, "_rescue_container_data_before_rebuild", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_dockerfile", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_compose", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "generate_env", lambda *a, **k: None)
    monkeypatch.setattr(hosting, "_ensure_container_port", lambda *a, **k: (21001, False))
    monkeypatch.setattr(hosting, "_wait_for_http", lambda *a, **k: True)
    monkeypatch.setattr(
        "local_webpage_access.versions.resolve_repo_image_id", lambda repo: image_id
    )
    monkeypatch.setattr("local_webpage_access.versions.image_exists", lambda ref: True)
    status = "failed" if verify_failed else "passed"
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify(status)
    )
    return rt, tags


def test_failed_probe_does_not_keep_build_as_rollback_target(
    workspace, registry, config, deployed, monkeypatch
) -> None:
    """镜像构建成功但必选探针失败：该版本不得成为默认回滚目标。

    imageRetention=1 的后续成功部署必须保护真正可用的旧版本，而不是这次失败版本。
    """
    from local_webpage_access.models import InstanceManifest

    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.container.rebuildStrategy = "stop-first"
    manifest.save(workspace.app_manifest_path("demo"))
    _rt, tags = _host_mocks(
        monkeypatch, registry, running=False, image_id="img-failed", verify_failed=True
    )

    with pytest.raises(HostingError, match="必选探针未通过"):
        hosting.host_container(workspace, config, registry, "demo")

    rows = {int(row["id"]): row for row in registry.list_builds("demo")}
    failed_id = max(rows)
    assert failed_id != deployed["b1"]
    assert not rows[failed_id].get("image_ref")
    assert not any(str(dst).endswith(f":b{failed_id}") for _src, dst in tags)
    target = rollback.select_rollback_target(
        workspace, registry, "demo", exclude_image_id="img-current"
    )
    assert target is not None and target["id"] == deployed["b1"]

    good = _add_current_good_build(workspace, registry, image_id="img-c")
    monkeypatch.setattr("local_webpage_access.versions._image_rm", lambda ref: None)
    monkeypatch.setattr(
        "local_webpage_access.versions.image_inspect_status", lambda ref: "missing"
    )
    cfg = config.model_copy(update={"imageRetention": 1})
    result = versions.gc_build_artifacts(
        workspace, cfg, registry, "demo", in_use_image_id="img-c"
    )
    assert deployed["b1"] in result["kept"]
    assert deployed["b1"] not in result["removed"]
    assert good in result["kept"]
    kept_row = next(row for row in registry.list_builds("demo") if int(row["id"]) == deployed["b1"])
    assert kept_row["image_ref"]


def test_build_first_probe_failure_revokes_archived_eligibility(
    workspace, registry, config, deployed, monkeypatch
) -> None:
    """先建后换在探针失败并补偿回旧版本后，失败构建不再保有可回滚资格。"""
    _host_mocks(
        monkeypatch, registry, running=True, image_id="img-failed", verify_failed=True
    )
    with pytest.raises(HostingError, match="已回滚到旧版本并恢复服务"):
        hosting.host_container(workspace, config, registry, "demo")

    rows = {int(row["id"]): row for row in registry.list_builds("demo")}
    failed_id = max(rows)
    assert not rows[failed_id].get("image_ref")
    target = rollback.select_rollback_target(workspace, registry, "demo")
    assert target is not None and target["id"] == deployed["b1"]


def test_rollback_target_dockerfile_cmd_requires_yes_without_current_hooks(
    workspace, registry, config, deployed, rt
) -> None:
    """当前 manifest 已无迁移钩子，但目标快照 Dockerfile 的 CMD 仍含迁移。"""
    runtime, order, tags = rt
    snap = workspace.app_docker("demo") / "builds" / str(deployed["b1"])
    (snap / "Dockerfile").write_text(
        'FROM x\nCMD ["sh", "-c", "alembic upgrade head && exec uvicorn app:app"]\n',
        encoding="utf-8",
    )
    with pytest.raises(rollback.RollbackNeedsYes, match="目标构建"):
        rollback.rollback_instance(workspace, config, registry, "demo", yes=False)
    assert order == [] and tags == []


def test_rollback_archived_migration_commands_require_yes(
    workspace, registry, config, deployed, rt
) -> None:
    """显式留档的迁移命令即使不在当前 manifest，也要求确认。"""
    runtime, order, tags = rt
    snap = workspace.app_docker("demo") / "builds" / str(deployed["b1"])
    (snap / "migration-commands.txt").write_text("npx prisma migrate deploy\n", encoding="utf-8")
    with pytest.raises(rollback.RollbackNeedsYes):
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert order == [] and tags == []


def test_rollback_yes_allows_target_migration_command(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    snap = workspace.app_docker("demo") / "builds" / str(deployed["b1"])
    (snap / "migration-commands.txt").write_text("alembic upgrade head\n", encoding="utf-8")
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    rollback.rollback_instance(workspace, config, registry, "demo", yes=True)
    assert order == ["stop", "up"]


def test_versions_payload_requires_confirm_for_target_migration(
    workspace, registry, config, deployed
) -> None:
    from local_webpage_access.manager_history_routes import versions_payload

    snap = workspace.app_docker("demo") / "builds" / str(deployed["b1"])
    (snap / "Dockerfile").write_text(
        'FROM x\nCMD ["sh", "-c", "alembic upgrade head && exec uvicorn"]\n',
        encoding="utf-8",
    )
    payload = versions_payload(workspace, config, registry, "demo")
    assert payload is not None
    assert payload["requiresConfirm"] is True
    matched = [item for item in payload["versions"] if item["id"] == deployed["b1"]]
    assert matched and matched[0]["hasMigration"] is True
    assert matched[0]["requiresConfirm"] is True


def test_compensation_retag_failure_does_not_claim_original_restored(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """目标镜像已是 latest、补偿 retag 失败时，探针通过也不能宣称恢复了原版本。"""
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-old"
    calls = {"tag": 0, "up": 0}

    def _tag(src, dst):
        calls["tag"] += 1
        if calls["tag"] >= 2:
            raise DockerError("原镜像 retag 失败", instance_id="demo", action="tag")
        tags.append((src, dst))

    def _up(*_a, **_k):
        calls["up"] += 1
        order.append("up")
        if calls["up"] == 1:
            raise DockerError("首次 up 暂时失败", instance_id="demo", action="up")

    runtime.up.side_effect = _up
    monkeypatch.setattr(rebuild_txn, "tag_image", _tag)
    monkeypatch.setattr(
        hosting, "_evaluate_container_verification", lambda *a, **k: _verify("passed")
    )
    with pytest.raises(HostingError, match="未能恢复原版本") as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "已恢复原版本" not in str(excinfo.value)
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None
    assert saved.container.containerId is None
    assert saved.container.imageId == "img-current"
    assert registry.get_instance("demo")["status"] == Status.FAILED.value


def test_daemon_self_heal_skips_when_only_exited_container_remains(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """已退出容器仍在：不得因运行中查询为空而自动回滚。"""
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    probe = MagicMock(name="daemon-runtime")
    probe.container_id.return_value = None
    probe.container_id_strict.return_value = "exited-container"
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime",
        MagicMock(return_value=probe),
    )
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]
    assert order == []
    probe.container_id_strict.assert_called_with("demo", all_containers=True)


def test_daemon_self_heal_skips_when_container_query_fails(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    """Docker 查询失败不是容器缺失，必须回退轻量恢复而不是自动回滚。"""
    runtime, order, tags = rt
    _patch_observe_failed(monkeypatch)
    probe = MagicMock(name="daemon-runtime")
    probe.container_id_strict.side_effect = DockerError("daemon 不可达", instance_id="demo")
    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime",
        MagicMock(return_value=probe),
    )
    registry.update_last_operation(
        "demo",
        {"kind": "rebuild", "status": "failed", "buildId": deployed["b2"],
         "startedAt": "t", "source": "host_container"},
    )
    restarts: list[str] = []

    def _restarter(ws, cfg2, reg, iid):
        restarts.append(iid)

    cfg = config.model_copy(update={"selfHealPreferLastGood": True})
    restarted = _reconcile_with(workspace, registry, cfg, _restarter)
    assert restarted == ["demo"]
    assert restarts == ["demo"]
    assert order == []


# ---- merged from test_s3_01_versions.py ----

COMPOSE_V1 = "services:\n  app:\n    image: v1\n"
COMPOSE_V2 = "services:\n  app:\n    image: v2\n"
DOCKERFILE = "FROM python:3.13-slim\n"
ENV = "PORT=8000\n"


@pytest.fixture()
def deployed__s3_01_versions(workspace, registry):
    """容器实例（running）+ docker/ 下当前生成物。"""
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.container.containerId = "cur-container"
    manifest.container.imageId = "img-current"
    manifest.container.hostPort = 21001
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    docker_dir = workspace.app_docker("demo")
    docker_dir.mkdir(parents=True, exist_ok=True)
    (docker_dir / "compose.yaml").write_text(COMPOSE_V2, encoding="utf-8")
    (docker_dir / "Dockerfile").write_text(DOCKERFILE, encoding="utf-8")
    (docker_dir / ".env").write_text(ENV, encoding="utf-8")
    return manifest


def _mk_build(registry, instance_id: str, *, status: str = "success",
              image_id: str | None = "img", with_artifacts: bool = True) -> int:
    """登记一条构建行（可选产物信息），返回 build_id。"""
    build_id = registry.add_build(instance_id, status="running")
    registry.finish_build(build_id, status=status)
    if with_artifacts and status == "success":
        registry.record_build_artifacts(
            build_id,
            image_ref=f"lwa-demo-app:b{build_id}",
            image_id=image_id,
            source_hash=f"hash-{build_id}",
            config_snapshot=str(Path(f"/snap/{build_id}")),
        )
    return build_id


# ---- 快照往返 -----------------------------------------------------------------


def test_snapshot_and_restore_roundtrip(workspace, deployed__s3_01_versions) -> None:
    snap = versions.snapshot_config(workspace, "demo", 7)
    assert snap is not None and snap.is_dir()
    assert (snap / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_V2

    # 改动现场（含删除一个生成物、增加一个无关文件）后恢复
    docker_dir = workspace.app_docker("demo")
    (docker_dir / "compose.yaml").write_text("# tampered\n", encoding="utf-8")
    (docker_dir / ".env").unlink()
    (docker_dir / "unrelated.txt").write_text("keep\n", encoding="utf-8")

    assert versions.restore_config_snapshot(workspace, "demo", 7) is True
    assert (docker_dir / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_V2
    assert (docker_dir / ".env").read_text(encoding="utf-8") == ENV
    assert (docker_dir / "Dockerfile").read_text(encoding="utf-8") == DOCKERFILE
    # 快照之外的文件不动
    assert (docker_dir / "unrelated.txt").read_text(encoding="utf-8") == "keep\n"


def test_restore_missing_snapshot_is_noop(workspace, deployed__s3_01_versions) -> None:
    assert versions.restore_config_snapshot(workspace, "demo", 999) is False
    assert (workspace.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8") == COMPOSE_V2


# ---- GC 保留规则 ---------------------------------------------------------------


@pytest.fixture()
def rm_calls(monkeypatch):
    """记录 GC 触达的 docker image rm 调用。"""
    calls: list[str] = []
    monkeypatch.setattr(versions, "_image_rm", lambda ref: calls.append(ref))
    return calls


def _mk_snapshot_dir(workspace, registry, build_id: int) -> Path:
    snap = versions.build_snapshot_dir(workspace, "demo", build_id)
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "compose.yaml").write_text(COMPOSE_V1, encoding="utf-8")
    # 把真实快照路径回写到 builds 行（GC 按行里的 config_snapshot 清理）
    registry.record_build_artifacts(
        build_id, config_snapshot=str(snap),
        image_ref=f"lwa-demo-app:b{build_id}", image_id=f"img-{build_id}",
        source_hash=f"hash-{build_id}",
    )
    return snap


def test_gc_keeps_retention_count_and_never_removes_in_use(workspace, registry, config,
                                                           deployed__s3_01_versions, rm_calls) -> None:
    ids = [_mk_build(registry, "demo", image_id=f"img-{i}") for i in range(1, 6)]
    snaps = {bid: _mk_snapshot_dir(workspace, registry, bid) for bid in ids}
    # 当前在用 img-5（最新成功）——保留 3 个：img-5/img-4/img-3
    result = versions.gc_build_artifacts(workspace, config, registry,
                                         "demo", in_use_image_id="img-5")

    assert set(result["removed"]) == {ids[0], ids[1]}
    # GC 按新→旧遍历：先删次旧 b2，再删最旧 b1
    assert rm_calls == [f"lwa-demo-app:b{ids[1]}", f"lwa-demo-app:b{ids[0]}"]
    assert not snaps[ids[0]].exists() and not snaps[ids[1]].exists()
    assert snaps[ids[2]].exists() and snaps[ids[4]].exists()


def test_gc_never_removes_previous_good_when_not_in_use(workspace, registry, config,
                                                        deployed__s3_01_versions, rm_calls) -> None:
    """in-use 是手动指定的旁支镜像时，最近一个成功版本仍受保护。"""
    ids = [_mk_build(registry, "demo", image_id=f"img-{i}") for i in range(1, 5)]
    _mk_snapshot_dir(workspace, registry, ids[3])
    result = versions.gc_build_artifacts(workspace, config, registry,
                                         "demo", in_use_image_id="img-side")
    # retention=3：img-4（上一可用，受保护）/img-3/img-2 保留，img-1 删除
    assert result["removed"] == [ids[0]]
    assert rm_calls == [f"lwa-demo-app:b{ids[0]}"]


def test_gc_failed_builds_and_rows_without_artifacts_are_skipped(workspace, registry, config,
                                                                 deployed__s3_01_versions, rm_calls) -> None:
    ok1 = _mk_build(registry, "demo", image_id="img-a")
    failed = _mk_build(registry, "demo", status="failed", image_id="img-f")
    registry.record_build_artifacts(
        failed, image_ref=f"lwa-demo-app:b{failed}", image_id="img-f",
        source_hash=None, config_snapshot=None,
    )
    bare = registry.add_build("demo", status="success")  # 无产物信息（S3-01 之前的老行）
    registry.finish_build(bare, status="success")
    _mk_snapshot_dir(workspace, registry, ok1)
    result = versions.gc_build_artifacts(workspace, config, registry,
                                         "demo", in_use_image_id="img-a")
    assert result["removed"] == []
    assert rm_calls == []
    # 行本身不被改动
    rows = {r["id"]: r for r in registry.list_builds("demo")}
    assert rows[failed]["image_ref"] == f"lwa-demo-app:b{failed}"
    assert rows[bare]["image_ref"] is None


def test_gc_uses_config_retention(workspace, registry, config, deployed__s3_01_versions, rm_calls) -> None:
    # config fixture 默认 imageRetention=3；此处显式造 2 校验配置生效
    from local_webpage_access.config import Config, PortPool

    cfg = Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050),
                 imageRetention=2)
    ids = [_mk_build(registry, "demo", image_id=f"img-{i}") for i in range(1, 5)]
    result = versions.gc_build_artifacts(workspace, cfg, registry, "demo",
                                         in_use_image_id="img-4")
    assert result["removed"] == [ids[1], ids[0]]
    assert rm_calls == [f"lwa-demo-app:b{ids[1]}", f"lwa-demo-app:b{ids[0]}"]


def test_gc_falls_back_to_registry_container_image(workspace, registry, config, deployed__s3_01_versions, rm_calls) -> None:
    """未显式传 in_use 时，用 containers 子表登记的 image_id。"""
    [_mk_build(registry, "demo", image_id=f"img-{i}") for i in range(1, 4)]
    row = registry.get_container("demo") or {}
    assert row.get("image_id") == "img-current"
    result = versions.gc_build_artifacts(workspace, config, registry, "demo")
    # img-current 不在构建行里：保护最近成功 img-3，retention=3 → 全保留
    assert result["removed"] == []


# ---- docker 查询辅助（mock subprocess）------------------------------------------


def _cp(stdout: str = "", returncode: int = 0) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(["docker"], returncode, stdout, "")


def test_resolve_repo_image_id(monkeypatch) -> None:
    monkeypatch.setattr(versions, "_docker",
                        lambda args, timeout=60: _cp("sha256:abc123\n"))
    assert versions.resolve_repo_image_id("lwa-demo-app") == "abc123"
    monkeypatch.setattr(versions, "_docker",
                        lambda args, timeout=60: _cp("", returncode=1))
    assert versions.resolve_repo_image_id("lwa-demo-app") is None


def test_image_exists_and_disk_usage(monkeypatch) -> None:
    payload = json.dumps([{"Size": 100}, {"Size": 250}])
    seen: list[list[str]] = []

    def _fake(args, timeout=60):
        seen.append(args)
        if args[:2] == ["image", "inspect"] and len(args) == 3:
            return _cp("", returncode=1)  # image_exists 单查路径
        return _cp(payload)

    monkeypatch.setattr(versions, "_docker", _fake)
    assert versions.image_exists("lwa-demo-app:b1") is False
    assert versions.image_disk_usage_bytes(["lwa-demo-app:b1", "lwa-demo-app:b2"]) == 350


def test_list_versions_reports_presence_and_fields(workspace, registry, deployed__s3_01_versions, monkeypatch) -> None:
    b1 = _mk_build(registry, "demo", image_id="img-old")
    registry.add_build("demo", status="running")  # 一条进行中的行，无产物
    present: set[str] = set()

    def _fake(args, timeout=60):
        ref = args[-1]
        return _cp("", returncode=0 if ref in present else 1)

    monkeypatch.setattr(versions, "_docker", _fake)
    rows = versions.list_versions(registry, "demo")
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == b1
    assert row["imageRef"] == f"lwa-demo-app:b{b1}"
    assert row["imageId"] == "img-old"
    assert row["sourceHash"] == f"hash-{b1}"
    assert row["imagePresent"] is False
    present.add(f"lwa-demo-app:b{b1}")
    assert versions.list_versions(registry, "demo")[0]["imagePresent"] is True


def test_disk_usage_counts_existing_images_when_some_refs_were_gced(monkeypatch) -> None:
    """GC 过的旧引用让 ``docker image inspect`` 以非零退出，但 stdout 仍含存在镜像的 JSON：
    占用统计必须累加它们，不能因返回码非零整组归零。"""
    payload = json.dumps([{"Size": 100}, {"Size": 250}])
    monkeypatch.setattr(versions, "_docker", lambda args, timeout=60: _cp(payload, returncode=1))
    assert versions.image_disk_usage_bytes(["gone:b1", "lwa-demo-app:b2", "lwa-demo-app:b3"]) == 350


def test_disk_usage_is_zero_when_nothing_parsable(monkeypatch) -> None:
    for out in ("", "not json", json.dumps({"Size": 5})):
        monkeypatch.setattr(versions, "_docker", lambda args, timeout=60, _o=out: _cp(_o, 1))
        assert versions.image_disk_usage_bytes(["gone:b1"]) == 0
    assert versions.image_disk_usage_bytes([]) == 0


def test_image_inspect_context_not_found_is_unavailable(monkeypatch) -> None:
    """DOCKER_CONTEXT 错误的 context not found 不是镜像缺失。"""

    def _fake(args, timeout=60):
        return subprocess.CompletedProcess(
            args, 1, "", 'error during connect: context "nope": context not found\n'
        )

    monkeypatch.setattr(versions, "_docker", _fake)
    assert versions.image_inspect_status("lwa-demo-app:b1") == "unavailable"


# ---- purge 引用枚举（BUG-821）----------------------------------------------------


def test_iter_image_refs_falls_back_to_containers_row(workspace, registry, deployed__s3_01_versions) -> None:
    """BUG-821：manifest 缺失且无任何留档行时，从 containers 表兜底推导并纳入 image_id。"""
    # deployed fixture：containers 行有 compose_project/service_name/image_id，builds 无产物行
    refs = versions.iter_instance_image_refs(registry, "demo", manifest=None)

    assert refs == [
        "lwa-demo-app:latest",
        "lwa-demo-app:prev",
        "img-current",  # containers.image_id 置于末尾：先摘标签再按 ID 删
    ]


def test_iter_image_refs_prefers_manifest_and_build_refs(workspace, registry, deployed__s3_01_versions) -> None:
    """manifest 在场时以 manifest 仓库名为准；image_id 不重复纳入（remove 路径单独清）。"""
    from tests.scripts._helpers import make_container_manifest

    manifest = make_container_manifest("demo")
    bid = _mk_build(registry, "demo", image_id="img-9")
    refs = versions.iter_instance_image_refs(registry, "demo", manifest=manifest)

    assert f"lwa-demo-app:b{bid}" in refs
    assert "lwa-demo-app:latest" in refs and "lwa-demo-app:prev" in refs
    assert "img-current" not in refs


def test_image_inspect_no_such_image_is_missing(monkeypatch) -> None:
    def _fake(args, timeout=60):
        return subprocess.CompletedProcess(args, 1, "", "Error: No such image: lwa-demo-app:b1\n")

    monkeypatch.setattr(versions, "_docker", _fake)
    assert versions.image_inspect_status("lwa-demo-app:b1") == "missing"


def test_finalize_build_artifacts_failure_removes_orphan_tag(
    workspace, registry, deployed__s3_01_versions, monkeypatch
) -> None:
    """快照失败时撤回已打上的 b 标签，并清掉残缺快照目录。"""
    from local_webpage_access import hosting

    build_id = registry.add_build("demo", status="running")
    registry.finish_build(build_id, status="success")
    removed: list[str] = []
    monkeypatch.setattr(versions, "resolve_repo_image_id", lambda _repo: "img-x")
    monkeypatch.setattr(versions, "tag_build_image", lambda *_a, **_k: None)
    monkeypatch.setattr(versions, "_image_rm", lambda ref: removed.append(ref))

    def _snap(*_a, **_k):
        snap = versions.build_snapshot_dir(workspace, "demo", build_id)
        snap.mkdir(parents=True, exist_ok=True)
        (snap / "compose.yaml").write_text("partial\n", encoding="utf-8")
        raise OSError("disk full")

    monkeypatch.setattr(versions, "snapshot_config", _snap)
    hosting._finalize_build_artifacts(workspace, registry, "demo", deployed__s3_01_versions, build_id)
    assert removed == [f"lwa-demo-app:b{build_id}"]
    assert not versions.build_snapshot_dir(workspace, "demo", build_id).exists()
    row = next(r for r in registry.list_builds("demo") if int(r["id"]) == build_id)
    assert row["image_ref"] is None


@pytest.mark.parametrize("exc", [OSError("disk full"), RuntimeError("snapshot boom")])
def test_finalize_build_artifacts_snapshot_failure_does_not_block_deploy(
    workspace, registry, deployed__s3_01_versions, monkeypatch, exc
) -> None:
    """生成物快照失败只告警，不得阻断本次部署（镜像标签已打上也不回滚）。"""
    from local_webpage_access import hosting

    build_id = registry.add_build("demo", status="running")
    registry.finish_build(build_id, status="success")
    tagged: list[tuple[str, str]] = []
    recorded: list[int] = []
    monkeypatch.setattr(versions, "resolve_repo_image_id", lambda _repo: "img-x")
    monkeypatch.setattr(
        versions, "tag_build_image", lambda image_id, ref: tagged.append((image_id, ref))
    )
    monkeypatch.setattr(
        versions,
        "snapshot_config",
        lambda *_a, **_k: (_ for _ in ()).throw(exc),
    )
    monkeypatch.setattr(
        registry, "record_build_artifacts", lambda *_a, **_k: recorded.append(1)
    )
    hosting._finalize_build_artifacts(workspace, registry, "demo", deployed__s3_01_versions, build_id)
    assert tagged == [("img-x", f"lwa-demo-app:b{build_id}")]
    assert recorded == []


def test_gc_does_not_keep_every_row_sharing_cached_image_id(
    workspace, registry, config, deployed__s3_01_versions, rm_calls
) -> None:
    """构建缓存命中时多次构建同一 image_id；imageRetention=3 只保留 3 个版本标签。"""
    ids = [_mk_build(registry, "demo", image_id="img-cached") for _ in range(7)]
    snaps: dict[int, Path] = {}
    for bid in ids:
        snap = versions.build_snapshot_dir(workspace, "demo", bid)
        snap.mkdir(parents=True, exist_ok=True)
        (snap / "compose.yaml").write_text(COMPOSE_V1, encoding="utf-8")
        snaps[bid] = snap
    result = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-cached"
    )
    assert set(result["kept"]) == set(ids[-3:])
    assert set(result["removed"]) == set(ids[:4])
    for bid in ids[:4]:
        assert not snaps[bid].exists()
    for bid in ids[-3:]:
        assert snaps[bid].exists()


def test_gc_does_not_clear_artifacts_when_docker_unavailable(
    workspace, registry, config, deployed__s3_01_versions, monkeypatch
) -> None:
    """Docker daemon 不可达时不得把产物列清空，否则后续 GC 无法重试。"""
    from local_webpage_access.errors import DockerError

    ids = [_mk_build(registry, "demo", image_id=f"img-{i}") for i in range(1, 5)]
    _mk_snapshot_dir(workspace, registry, ids[0])

    def _boom(*_a, **_k):
        raise DockerError("Cannot connect to the Docker daemon")

    monkeypatch.setattr(versions, "_docker", _boom)
    result = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-4"
    )
    assert ids[0] in result["removed"]
    rows = {r["id"]: r for r in registry.list_builds("demo")}
    assert rows[ids[0]]["image_ref"] == f"lwa-demo-app:b{ids[0]}"


def test_gc_cleans_snapshot_under_current_workspace_when_stored_path_is_stale(
    workspace, registry, config, deployed__s3_01_versions, rm_calls
) -> None:
    """工作区迁移后 config_snapshot 仍指向旧根时，GC 须按当前工作区推导路径清理。"""
    bid = _mk_build(registry, "demo", image_id="img-old")
    for _ in range(3):
        _mk_build(registry, "demo", image_id=f"img-keep-{_}")
    snap = versions.build_snapshot_dir(workspace, "demo", bid)
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "compose.yaml").write_text(COMPOSE_V1, encoding="utf-8")
    registry.record_build_artifacts(
        bid,
        image_ref=f"lwa-demo-app:b{bid}",
        image_id="img-old",
        source_hash="hash-stale",
        config_snapshot="/old-ws/apps/demo/docker/builds/" + str(bid),
    )
    result = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-keep-2"
    )
    assert bid in result["removed"]
    assert not snap.exists()


# ---- merged from test_s3_02_consistency.py ----

def _static(hostport: int = 18100, route_mode: str = "port", route_host: str | None = None):
    m = InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        version="1",
        servingMode="shared-static",
        static=StaticConfig(routeMode=route_mode, routeHost=route_host, hostPort=hostport),
    )
    return m


def _container(host_port: int = 18200, extra: list[str] | None = None, container_id=None):
    return InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        version="1",
        servingMode=ServingMode.CONTAINER,
        status=Status.RUNNING,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            hostPort=host_port,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            extraVolumes=list(extra or []),
            containerId=container_id,
        ),
    )


def _seed(workspace, registry, manifest: InstanceManifest) -> None:
    workspace.ensure_app_dirs("demo")
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)


def _families(drifts) -> list[str]:
    return [d.family for d in drifts]


def test_clean_static_instance_has_no_drift(workspace, registry) -> None:
    _seed(workspace, registry, _static())
    assert collect_drifts(workspace, Config(staticGateway="builtin"), registry) == []


def test_missing_manifest_is_reported(workspace, registry) -> None:
    _seed(workspace, registry, _static())
    workspace.app_manifest_path("demo").unlink()
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert _families(drifts) == ["manifest_registry"]
    assert "缺失" in drifts[0].message


def test_corrupt_manifest_is_reported(workspace, registry) -> None:
    _seed(workspace, registry, _static())
    workspace.app_manifest_path("demo").write_text("{not json", encoding="utf-8")
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any("读取失败" in d.message for d in drifts)


def test_status_mismatch_between_manifest_and_registry(workspace, registry) -> None:
    _seed(workspace, registry, _static())
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.status = Status.RUNNING
    manifest.save(workspace.app_manifest_path("demo"))
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any("status 不一致" in d.message for d in drifts)


def test_container_host_port_mismatch(workspace, registry) -> None:
    _seed(workspace, registry, _container(host_port=18201))
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.container.hostPort = 18200
    manifest.save(workspace.app_manifest_path("demo"))
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any("hostPort 不一致" in d.message for d in drifts)


def test_artifact_drift_when_compose_edited_after_manifest(workspace, registry) -> None:
    from local_webpage_access.lifecycle import _compute_config_fingerprint

    m = _container()
    m.deploymentFingerprints = {"configHash": "stale-baseline"}
    _seed(workspace, registry, m)
    compose = workspace.app_compose_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    t = compose.stat().st_mtime
    os.utime(workspace.app_manifest_path("demo"), (t - 60, t - 60))

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any(d.family == "artifacts" for d in drifts)

    m.deploymentFingerprints = {
        "configHash": _compute_config_fingerprint(
            compose, workspace.app_dockerfile_path("demo"), workspace.app_env_path("demo")
        )
    }
    m.save(workspace.app_manifest_path("demo"))
    os.utime(workspace.app_manifest_path("demo"), (t + 60, t + 60))
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert not [d for d in drifts if d.family == "artifacts"]


def test_pending_configure_is_not_reported_as_manual_edit(workspace, registry) -> None:
    """configure 刚改 manifest、尚未 restart：生成物旧于 manifest，属正常待生效，不算手改。"""
    m = _container()
    m.deploymentFingerprints = {"configHash": "older-render"}
    _seed(workspace, registry, m)
    compose = workspace.app_compose_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    dockerfile = workspace.app_dockerfile_path("demo")
    env = workspace.app_env_path("demo")
    dockerfile.write_text("FROM x\n", encoding="utf-8")
    env.write_text("A=1\n", encoding="utf-8")
    t = compose.stat().st_mtime
    os.utime(compose, (t - 120, t - 120))
    os.utime(dockerfile, (t - 120, t - 120))
    os.utime(env, (t - 120, t - 120))
    os.utime(workspace.app_manifest_path("demo"), (t, t))

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert not [d for d in drifts if d.family == "artifacts"]


def _docker_runner(mounts, returncode: int = 0):
    calls: list[list[str]] = []

    def runner(cmd, **kwargs):
        calls.append(list(cmd))
        return SimpleNamespace(returncode=returncode, stdout=json.dumps(mounts), stderr="")

    runner.calls = calls
    return runner


def test_mounts_check_flags_missing_extra_volume(workspace, registry) -> None:
    _seed(
        workspace,
        registry,
        _container(extra=["/mnt/lwa-a:/mnt/a:ro"], container_id="cid123"),
    )
    runner = _docker_runner([{"Destination": "/app/data"}])
    drifts = collect_drifts(
        workspace, Config(staticGateway="builtin"), registry, runner=runner
    )
    mount_drifts = [d for d in drifts if d.family == "mounts"]
    assert len(mount_drifts) == 1
    assert "/mnt/a" in mount_drifts[0].message
    assert runner.calls[0][:2] == ["docker", "inspect"]


def test_mounts_check_passes_when_destination_present(workspace, registry) -> None:
    _seed(
        workspace,
        registry,
        _container(extra=["/mnt/lwa-a:/mnt/a:ro"], container_id="cid123"),
    )
    runner = _docker_runner(
        [{"Destination": "/mnt/a", "Source": "/mnt/lwa-a", "RW": False}]
    )
    drifts = collect_drifts(
        workspace, Config(staticGateway="builtin"), registry, runner=runner
    )
    assert not [d for d in drifts if d.family == "mounts"]


def test_mounts_check_flags_source_path_mismatch(workspace, registry) -> None:
    """CHK-402：源路径被外部改写（同目标挂了别的宿主目录）要如实报告。"""
    _seed(
        workspace,
        registry,
        _container(extra=["/mnt/lwa-a:/mnt/a:ro"], container_id="cid123"),
    )
    runner = _docker_runner(
        [{"Destination": "/mnt/a", "Source": "/mnt/other", "RW": False}]
    )
    drifts = collect_drifts(
        workspace, Config(staticGateway="builtin"), registry, runner=runner
    )
    mount_drifts = [d for d in drifts if d.family == "mounts"]
    assert len(mount_drifts) == 1
    assert "源路径" in mount_drifts[0].message


def test_mounts_check_flags_rw_mode_mismatch(workspace, registry) -> None:
    """CHK-402：配置 ro 但容器实际挂成 rw（或反之）要如实报告。"""
    _seed(
        workspace,
        registry,
        _container(extra=["/mnt/lwa-a:/mnt/a:ro"], container_id="cid123"),
    )
    runner = _docker_runner(
        [{"Destination": "/mnt/a", "Source": "/mnt/lwa-a", "RW": True}]
    )
    drifts = collect_drifts(
        workspace, Config(staticGateway="builtin"), registry, runner=runner
    )
    mount_drifts = [d for d in drifts if d.family == "mounts"]
    assert len(mount_drifts) == 1
    assert "读写模式" in mount_drifts[0].message


def test_mounts_check_normalizes_host_mnt_prefix(workspace, registry) -> None:
    """Docker Desktop（macOS）的 /host_mnt 翻译前缀不构成源路径漂移。"""
    _seed(
        workspace,
        registry,
        _container(extra=["/Users/x/vol:/mnt/a:ro"], container_id="cid123"),
    )
    runner = _docker_runner(
        [{"Destination": "/mnt/a", "Source": "/host_mnt/Users/x/vol", "RW": False}]
    )
    drifts = collect_drifts(
        workspace, Config(staticGateway="builtin"), registry, runner=runner
    )
    assert not [d for d in drifts if d.family == "mounts"]


@pytest.mark.parametrize("source", ["../data", "./cache/../data", "~/lwa-data"])
def test_mounts_check_resolves_source_from_compose_directory(
    workspace, registry, monkeypatch, tmp_path, source
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    _seed(workspace, registry, _container(extra=[f"{source}:/mnt/a:ro"], container_id="cid123"))
    expected = Path(source).expanduser()
    if not expected.is_absolute():
        expected = workspace.app_compose_path("demo").parent / expected
    runner = _docker_runner([
        {"Destination": "/mnt/a", "Source": str(expected.resolve()), "RW": False}
    ])
    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry, runner=runner)
    assert not [d for d in drifts if d.family == "mounts"]


@pytest.mark.parametrize("actual_source", ["data", "other"])
def test_mounts_check_resolves_interpolation_using_manifest(
    workspace, registry, tmp_path, actual_source
) -> None:
    """Compose 负责环境/.env/默认值展开；仍按 manifest 检查真实源路径漂移。"""
    source = "${LWA_MOUNT_ROOT:-../data}"
    _seed(workspace, registry, _container(extra=[f"{source}:/mnt/a:ro"], container_id="cid123"))
    workspace.app_env_path("demo").write_text("LWA_MOUNT_ROOT=../data\n", encoding="utf-8")
    resolved = str(tmp_path / "data")

    def runner(cmd, **kwargs):
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([
                {"Destination": "/mnt/a", "Source": str(tmp_path / actual_source), "RW": False}
            ]))
        assert cmd[:2] == ["docker", "compose"]
        assert cmd[cmd.index("--env-file") + 1] == str(workspace.app_env_path("demo"))
        assert cmd[cmd.index("--project-directory") + 1] == str(
            workspace.app_compose_path("demo").parent
        )
        assert kwargs["cwd"] == str(workspace.app_dir("demo"))
        assert json.loads(kwargs["input"])["services"]["app"]["volumes"] == [
            f"{source}:/mnt/a:ro"
        ]
        return SimpleNamespace(returncode=0, stdout=json.dumps({"services": {"app": {
            "volumes": [{"type": "bind", "source": resolved, "target": "/mnt/a"}]
        }}}))

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry, runner=runner)
    mount_drifts = [d for d in drifts if d.family == "mounts"]
    assert len(mount_drifts) == (actual_source == "other")
    if mount_drifts:
        assert "源路径" in mount_drifts[0].message


def test_mounts_check_skipped_without_runner_or_on_docker_error(workspace, registry) -> None:
    _seed(
        workspace,
        registry,
        _container(extra=["/mnt/lwa-a:/mnt/a"], container_id="cid123"),
    )
    assert not [
        d
        for d in collect_drifts(workspace, Config(staticGateway="builtin"), registry)
        if d.family == "mounts"
    ]
    failing = _docker_runner([], returncode=1)
    assert not [
        d
        for d in collect_drifts(
            workspace, Config(staticGateway="builtin"), registry, runner=failing
        )
        if d.family == "mounts"
    ]


def _alias_static(alias: str = "first", hostport: int = 18100):
    m = _static(hostport=hostport, route_mode="name", route_host=alias)
    m.status = Status.RUNNING
    m.desiredState = DesiredState.RUNNING
    return m


def test_alias_fragment_clean_then_stale_then_missing(workspace, registry, monkeypatch) -> None:
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="builtin")
    _seed(workspace, registry, _alias_static())
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    rendered = StaticGateway(workspace, config).render_alias_fragment(
        "demo", "first", 18100, runtime="shared-static"
    )
    # 实际后端 builtin：别名不走 Caddy 片段（enable 不生成、disable 清残留），
    # 片段陈旧或缺失都不构成漂移（BUG-815）
    frag.write_text("# stale\n", encoding="utf-8")
    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    frag.unlink()
    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]

    caddy = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    frag.write_text(rendered, encoding="utf-8")
    assert not [d for d in collect_drifts(workspace, caddy, registry) if d.family == "alias"]
    frag.write_text("# stale\n", encoding="utf-8")
    drifts = [d for d in collect_drifts(workspace, caddy, registry) if d.family == "alias"]
    assert drifts and "不一致" in drifts[0].message
    frag.unlink()
    drifts = [d for d in collect_drifts(workspace, caddy, registry) if d.family == "alias"]
    assert drifts and "缺少片段文件" in drifts[0].message


def test_alias_residue_for_instance_without_alias(workspace, registry, monkeypatch) -> None:
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    _seed(workspace, registry, _static())
    residue = workspace.static_aliases / "demo.conf"
    residue.parent.mkdir(parents=True, exist_ok=True)
    residue.write_text("# residue\n", encoding="utf-8")
    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert drifts and "残留" in drifts[0].message


def test_orphan_fragment_without_registry_entry(workspace, registry) -> None:
    config = Config(staticGateway="builtin")
    _seed(workspace, registry, _static())
    ghost = workspace.static_sites / "ghost.conf"
    ghost.parent.mkdir(parents=True, exist_ok=True)
    ghost.write_text("# ghost\n", encoding="utf-8")
    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "fragments"]
    assert len(drifts) == 1 and drifts[0].instance_id == "ghost"


def test_caddy_dangling_import_and_unimported_fragment(workspace, registry, monkeypatch) -> None:
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    _seed(workspace, registry, _alias_static())
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text(
        StaticGateway(workspace, config).render_alias_fragment(
            "demo", "first", 18100, runtime="shared-static"
        ),
        encoding="utf-8",
    )
    main = workspace.static_gateway / "Caddyfile"
    main.write_text(f"import `{workspace.root / 'missing-fragment.conf'}`\n", encoding="utf-8")

    drifts = collect_drifts(workspace, config, registry)
    caddy = [d for d in drifts if d.family == "caddy"]
    assert any("不存在" in d.message for d in caddy)
    assert any(d.instance_id == "demo" and "未被主 Caddyfile 引用" in d.message for d in caddy)

    main.write_text(f"import `{frag.as_posix()}`\n", encoding="utf-8")
    drifts = collect_drifts(workspace, config, registry)
    assert not [d for d in drifts if d.family == "caddy"]


def test_caddy_checks_skipped_for_builtin_gateway(workspace, registry) -> None:
    _seed(workspace, registry, _static())
    main = workspace.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text("import `/nope.conf`\n", encoding="utf-8")
    assert not [
        d for d in collect_drifts(workspace, Config(staticGateway="builtin"), registry)
        if d.family == "caddy"
    ]


def test_patrol_records_drift_event_once_per_signature(workspace, registry) -> None:
    config = Config(staticGateway="builtin")
    _seed(workspace, registry, _static())
    workspace.app_manifest_path("demo").unlink()

    run_consistency_patrol(workspace, config, registry)
    run_consistency_patrol(workspace, config, registry)

    events = [
        e for e in registry.list_events("demo", limit=50)
        if e["event_type"] == CONSISTENCY_EVENT_TYPE
    ]
    assert len(events) == 1
    assert events[0]["source"] == "daemon"


def test_doctor_check_state_consistency_ok_and_warn(workspace, registry) -> None:
    config = Config(staticGateway="builtin")
    _seed(workspace, registry, _static())
    assert check_state_consistency(workspace, config, registry).status == STATUS_OK

    workspace.app_manifest_path("demo").unlink()
    result = check_state_consistency(workspace, config, registry)
    assert result.status == STATUS_WARN
    assert "副本漂移" in result.message
    assert result.detail and "manifest/registry" in result.detail
    assert result.suggestion


def test_daemon_runs_consistency_check_on_interval(workspace, registry) -> None:
    import time

    config = Config(staticGateway="builtin")
    _seed(workspace, registry, _static())
    calls: list[float] = []
    stop = threading.Event()

    def check(ws, cfg, reg) -> None:
        calls.append(time.monotonic())
        if len(calls) >= 2:
            stop.set()

    run_watcher(
        workspace,
        config,
        registry,
        stop_event=stop,
        poll_interval=0.02,
        process_fn=lambda *a, **k: {"action": "skipped"},
        consistency_check=check,
        consistency_interval=0.2,
        capability_initial_delay=1e9,
    )
    assert len(calls) == 2
    assert calls[1] - calls[0] >= 0.15


@pytest.mark.parametrize("edited", ["dockerfile", "env"])
def test_artifact_drift_when_only_dockerfile_or_env_edited(workspace, registry, edited) -> None:
    """只手改 Dockerfile 或 .env（compose 未动）也必须报告漂移：
    判定取三个生成物中最新的 mtime，而非只看 compose。"""
    m = _container()
    m.deploymentFingerprints = {"configHash": "stale-baseline"}
    _seed(workspace, registry, m)
    compose = workspace.app_compose_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    dockerfile = workspace.app_dockerfile_path("demo")
    env = workspace.app_env_path("demo")
    dockerfile.write_text("FROM x\n", encoding="utf-8")
    env.write_text("A=1\n", encoding="utf-8")
    t = compose.stat().st_mtime
    manifest_mtime = t
    # compose 与未编辑的那个生成物都早于 manifest；被编辑的那个晚于 manifest
    for path in (compose, dockerfile, env):
        os.utime(path, (t - 120, t - 120))
    os.utime(workspace.app_manifest_path("demo"), (manifest_mtime, manifest_mtime))
    edited_path = dockerfile if edited == "dockerfile" else env
    os.utime(edited_path, (t + 120, t + 120))

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any(d.family == "artifacts" for d in drifts)


def test_artifact_drift_when_dockerfile_or_env_deleted(workspace, registry) -> None:
    """删除 Dockerfile 或 .env（compose 未动、mtime 仍旧于 manifest）也必须报告漂移。"""
    m = _container()
    m.deploymentFingerprints = {"configHash": "stale-baseline"}
    _seed(workspace, registry, m)
    compose = workspace.app_compose_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    dockerfile = workspace.app_dockerfile_path("demo")
    env = workspace.app_env_path("demo")
    dockerfile.write_text("FROM x\n", encoding="utf-8")
    env.write_text("A=1\n", encoding="utf-8")
    t = compose.stat().st_mtime
    os.utime(compose, (t - 120, t - 120))
    os.utime(env, (t - 120, t - 120))
    os.utime(workspace.app_manifest_path("demo"), (t, t))
    dockerfile.unlink()

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any(d.family == "artifacts" for d in drifts)


def test_stopped_instance_missing_alias_fragment_is_not_drift(workspace, registry, monkeypatch) -> None:
    """正常 stop 会撤掉别名片段，不得报「缺少片段文件」。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="builtin")
    m = _alias_static()
    m.status = Status.STOPPED
    m.desiredState = DesiredState.STOPPED
    _seed(workspace, registry, m)
    assert not workspace.app_alias_config("demo").is_file()
    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]

    m.status = Status.RUNNING
    m.desiredState = DesiredState.RUNNING
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)
    # builtin 不生成 Caddy 片段，routeMode=name 只是保留的元数据
    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    caddy = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    drifts = [d for d in collect_drifts(workspace, caddy, registry) if d.family == "alias"]
    assert drifts and "缺少片段文件" in drifts[0].message


def test_degraded_builtin_backend_skips_alias_fragment_checks(workspace, registry, monkeypatch) -> None:
    """BUG-815：配置 caddy 但二进制缺失被降级 builtin 时，缺片段不是漂移。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "builtin")
    _seed(workspace, registry, _alias_static())
    assert not workspace.app_alias_config("demo").is_file()

    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert not [d for d in collect_drifts(workspace, config, registry) if d.family == "caddy"]


def test_stopped_container_residual_fragment_is_not_drift(workspace, registry, monkeypatch) -> None:
    """容器 stop 有意保留别名片段（不动网关，start 即恢复）——不得按残留误报。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    m = _container()
    m.container.routeMode = "name"
    m.container.routeHost = "first"
    m.status = Status.STOPPED
    m.desiredState = DesiredState.STOPPED
    _seed(workspace, registry, m)
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text("# kept by container stop\n", encoding="utf-8")

    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert drifts == []


def test_stopped_static_residual_fragment_reports_accurate_message(workspace, registry, monkeypatch) -> None:
    """静态 stop 会撤掉片段：残留是真漂移，但文案不得说「已无路径别名」。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    m = _alias_static()
    m.status = Status.STOPPED
    m.desiredState = DesiredState.STOPPED
    _seed(workspace, registry, m)
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text("# residual after stop\n", encoding="utf-8")

    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert len(drifts) == 1
    assert "已停止" in drifts[0].message and "已无路径别名" not in drifts[0].message
    assert "lwa stop" in (drifts[0].suggestion or "")


def test_building_static_residual_fragment_is_not_drift(workspace, registry, monkeypatch) -> None:
    """BUG-825：host_static 开始登记 building、旧片段正常存在——不得判为停止残留。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    m = _alias_static()
    m.status = Status.BUILDING
    _seed(workspace, registry, m)
    registry.update_status("demo", Status.BUILDING.value)
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text("# fragment while rebuilding\n", encoding="utf-8")

    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert drifts == []


def test_no_alias_instance_residual_fragment_keeps_original_message(workspace, registry, monkeypatch) -> None:
    """别名已移除的实例残留片段：保留原「已无路径别名」判定与文案。"""
    from local_webpage_access.static_gateway import StaticGateway

    config = Config(staticGateway="caddy", staticGatewayPort=8080)
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    _seed(workspace, registry, _alias_static())
    manifest = InstanceManifest.load(workspace.app_manifest_path("demo"))
    manifest.static.routeMode = "port"
    manifest.static.routeHost = None
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    frag = workspace.app_alias_config("demo")
    frag.parent.mkdir(parents=True, exist_ok=True)
    frag.write_text("# stale\n", encoding="utf-8")

    drifts = [d for d in collect_drifts(workspace, config, registry) if d.family == "alias"]
    assert len(drifts) == 1 and "已无路径别名" in drifts[0].message


# ---- merged from test_s3_04_timeline.py ----

def _make_static_zip(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", "<h1>hello</h1>")


@pytest.fixture()
def manager_env(workspace_root: Path):
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    from local_webpage_access.config import example_config_text

    if not ws.config_path.is_file():
        ws.config_path.write_text(example_config_text(), encoding="utf-8")
    config = Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))
    reg = Registry(ws.db_path)
    reg.open()

    from local_webpage_access.importer import Importer

    zip_path = ws.inbox / "static.zip"
    _make_static_zip(zip_path)
    result = Importer(ws, config, reg).import_zip(str(zip_path))

    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    with TestClient(app) as client:
        yield {
            "workspace": ws,
            "config": config,
            "registry": reg,
            "client": client,
            "token": token,
            "instance_id": result.instance_id,
        }


def _headers(env: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {env['token']}"}


def _seed_demo(workspace: Workspace, registry: Registry) -> None:
    from local_webpage_access.models import Kind, Runtime

    workspace.ensure_app_dirs("demo")
    m = InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        version="1",
        servingMode="shared-static",
    )
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)


# ---- schema / 事件来源 -------------------------------------------------------


def test_schema_v8_adds_event_source_column(workspace_root: Path) -> None:
    reg = Registry(Workspace(workspace_root).db_path)
    reg.open()
    try:
        assert get_schema_version(reg.conn) == CURRENT_SCHEMA_VERSION >= 9
        columns = {row["name"] for row in reg.conn.execute("PRAGMA table_info(events)")}
        assert "source" in columns
    finally:
        reg.close()


def test_add_event_defaults_source_to_current_op_source(
    workspace: Workspace, registry: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LWA_OP_SOURCE", "daemon")
    _seed_demo(workspace, registry)
    registry.add_event("demo", "lifecycle_stage", "stage=x")
    row = registry.list_events("demo", limit=1)[0]
    assert row["source"] == "daemon"

    registry.add_event("demo", "config", "显式来源", source="agent")
    row = registry.list_events("demo", limit=1)[0]
    assert row["source"] == "agent"


# ---- 合并与排序 ----------------------------------------------------------------


def test_build_timeline_merges_and_sorts_newest_first(
    workspace: Workspace, registry: Registry
) -> None:
    _seed_demo(workspace, registry)
    registry.add_event("demo", "lifecycle_stage", "stage=early", source="cli")
    registry.conn.execute("UPDATE events SET created_at = '2001-01-01T00:00:00+00:00'")
    build_id = registry.add_build("demo", status="running", started_at="2000-01-01T00:00:00+00:00")
    registry.finish_build(build_id, status="failed", error_summary="构建失败：缺少依赖")

    items = build_timeline(
        registry,
        "demo",
        last_operation={
            "kind": "rebuild",
            "status": "failed",
            "startedAt": "2099-01-01T00:00:00+00:00",
            "finishedAt": "2099-01-01T00:01:30+00:00",
            "error": "构建失败",
            "source": "manager",
        },
    )

    kinds = [item["kind"] for item in items]
    assert kinds == ["operation", "build", "event"]
    op = items[0]
    assert op["source"] == "manager" and op["status"] == "failed"
    assert op["durationSeconds"] == 90
    build = items[1]
    assert build["status"] == "failed" and build["message"] == "构建失败：缺少依赖"
    assert build["source"] == "unknown"
    assert items[2]["source"] == "cli"


def test_build_timeline_prefers_registry_last_operation(
    workspace: Workspace, registry: Registry
) -> None:
    """构建失败只写 registry.last_operation_json 时，不得因 manifest 陈旧而漏掉失败操作。"""
    _seed_demo(workspace, registry)
    registry.update_last_operation(
        "demo",
        {
            "kind": "rebuild",
            "status": "failed",
            "startedAt": "2099-01-01T00:00:00+00:00",
            "finishedAt": "2099-01-01T00:00:08+00:00",
            "error": "构建失败，旧版本仍在服务",
            "source": "cli",
        },
    )
    items = build_timeline(
        registry,
        "demo",
        last_operation={
            "kind": "start",
            "status": "succeeded",
            "startedAt": "2000-01-01T00:00:00+00:00",
            "finishedAt": "2000-01-01T00:00:01+00:00",
            "source": "cli",
        },
    )
    ops = [item for item in items if item["kind"] == "operation"]
    assert ops and ops[0]["status"] == "failed"
    assert ops[0]["message"] == "构建失败，旧版本仍在服务"


def test_build_timeline_marks_legacy_event_source_unknown(
    workspace: Workspace, registry: Registry
) -> None:
    _seed_demo(workspace, registry)
    registry.add_event("demo", "start", "旧事件")
    registry.conn.execute("UPDATE events SET source = NULL")
    items = build_timeline(registry, "demo")
    assert items[0]["source"] == "unknown"


def test_build_timeline_respects_limit_and_skips_missing_timestamps(
    workspace: Workspace, registry: Registry
) -> None:
    _seed_demo(workspace, registry)
    for i in range(5):
        registry.add_event("demo", "start", f"事件 {i}")
    items = build_timeline(
        registry,
        "demo",
        last_operation={"kind": "start", "status": "running"},  # 无时间戳 → 跳过
        limit=3,
    )
    assert len(items) == 3
    assert all(item["kind"] == "event" for item in items)


def test_format_timeline_lines_shows_source_and_status() -> None:
    lines = format_timeline_lines(
        [
            {
                "at": "2026-10-14T10:00:00+08:00",
                "kind": "operation",
                "type": "rebuild",
                "status": "failed",
                "source": "daemon",
                "message": "构建失败",
                "durationSeconds": 12,
            }
        ]
    )
    assert lines == [
        "2026-10-14T10:00:00+08:00  [daemon] rebuild (failed) 耗时 12s  构建失败"
    ]


# ---- API ----------------------------------------------------------------------


def test_timeline_api_returns_merged_items(manager_env: dict) -> None:
    iid = manager_env["instance_id"]
    reg = manager_env["registry"]
    reg.add_event(iid, "lifecycle_stage", "stage=manual", source="manager")

    ws = manager_env["workspace"]
    manifest = InstanceManifest.load(ws.app_manifest_path(iid))
    manifest.lastOperation = {
        "kind": "rebuild",
        "status": "failed",
        "startedAt": "2099-01-01T00:00:00+00:00",
        "finishedAt": "2099-01-01T00:00:05+00:00",
        "error": "验证失败",
        "source": "daemon",
    }
    manifest.save(ws.app_manifest_path(iid))

    resp = manager_env["client"].get(
        f"/api/instances/{iid}/timeline?limit=10", headers=_headers(manager_env)
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["instanceId"] == iid
    items = body["items"]
    assert items[0]["kind"] == "operation"
    assert items[0]["source"] == "daemon"
    assert items[0]["status"] == "failed"
    event = next(item for item in items if item["kind"] == "event" and item["source"] == "manager")
    assert event["type"] == "lifecycle_stage"


def test_instance_detail_includes_timeline_drawer_data(manager_env: dict) -> None:
    iid = manager_env["instance_id"]
    resp = manager_env["client"].get(f"/api/instances/{iid}", headers=_headers(manager_env))
    assert resp.status_code == 200
    timeline = resp.json()["timeline"]
    assert isinstance(timeline["items"], list)
    assert timeline["items"] and all("source" in item for item in timeline["items"])


def test_timeline_api_unknown_instance_404(manager_env: dict) -> None:
    resp = manager_env["client"].get(
        "/api/instances/no-such-instance/timeline", headers=_headers(manager_env)
    )
    assert resp.status_code == 404


def test_timeline_api_limit_validation(manager_env: dict) -> None:
    iid = manager_env["instance_id"]
    resp = manager_env["client"].get(
        f"/api/instances/{iid}/timeline?limit=0", headers=_headers(manager_env)
    )
    assert resp.status_code == 422


# ---- CLI ----------------------------------------------------------------------


def test_logs_timeline_cli_prints_sources(
    manager_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    iid = manager_env["instance_id"]
    manager_env["registry"].add_event(iid, "lifecycle_stage", "stage=cli", source="cli")

    def open_env():
        return manager_env["workspace"], manager_env["config"], manager_env["registry"]

    monkeypatch.setattr("local_webpage_access.cli.lifecycle.open_workspace_registry", open_env)
    result = CliRunner().invoke(cli_app, ["logs", iid, "--timeline", "--tail", "5"])
    assert result.exit_code == 0, result.output
    assert "[cli] lifecycle_stage" in result.output


def test_logs_timeline_cli_unknown_instance_exits_1(
    manager_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    def open_env():
        return manager_env["workspace"], manager_env["config"], manager_env["registry"]

    monkeypatch.setattr("local_webpage_access.cli.lifecycle.open_workspace_registry", open_env)
    result = CliRunner().invoke(cli_app, ["logs", "no-such", "--timeline"])
    assert result.exit_code == 1


def test_logs_timeline_cli_survives_corrupt_manifest(
    manager_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """manifest 损坏时 CLI 时间线降级为只含事件/构建（并提示），不能抛异常中断。"""
    iid = manager_env["instance_id"]
    manager_env["registry"].add_event(iid, "lifecycle_stage", "stage=cli", source="cli")
    manager_env["workspace"].app_manifest_path(iid).write_text("{not json", encoding="utf-8")

    def open_env():
        return manager_env["workspace"], manager_env["config"], manager_env["registry"]

    monkeypatch.setattr("local_webpage_access.cli.lifecycle.open_workspace_registry", open_env)
    result = CliRunner().invoke(cli_app, ["logs", iid, "--timeline", "--tail", "5"])
    assert result.exit_code == 0, result.output
    assert "manifest 读取失败" in result.output
    assert "[cli] lifecycle_stage" in result.output


# ---- merged from test_s3_05_extra_volumes.py ----

def _container_manifest(**kw) -> InstanceManifest:
    return InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.PYTHON,
        runtime=Runtime.DOCKER_COMPOSE,
        version="1",
        servingMode=ServingMode.CONTAINER,
        status=Status.STOPPED,
        container=ContainerConfig(
            projectName="demo",
            internalPort=8000,
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
        ),
        **kw,
    )


def _seed__s3_05_extra_volumes(workspace, registry, manifest: InstanceManifest) -> None:
    workspace.ensure_app_dirs("demo")
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)


def test_settings_persist_extra_volumes_into_container(workspace, registry):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())

    updated = update_instance_settings(
        workspace,
        registry,
        "demo",
        {"extraVolumes": ["/mnt/lwa-share:/mnt/share:ro"]},
    )

    assert updated.container.extraVolumes == ["/mnt/lwa-share:/mnt/share:ro"]
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.container.extraVolumes == ["/mnt/lwa-share:/mnt/share:ro"]
    assert saved.container.composePath == "docker/compose.yaml"
    events = registry.list_events("demo", limit=5)
    assert any("extraVolumes" in e["message"] for e in events)


def test_settings_clear_extra_volumes(workspace, registry):
    m = _container_manifest()
    m.container.extraVolumes = ["/mnt/lwa-share:/mnt/share"]
    _seed__s3_05_extra_volumes(workspace, registry, m)

    updated = update_instance_settings(workspace, registry, "demo", {"extraVolumes": []})

    assert updated.container.extraVolumes == []


@pytest.mark.parametrize(
    "entry",
    [
        "relative/path:/mnt/x",
        "/mnt/lwa-share",
        "/mnt/lwa-share:mnt/x",
        "/mnt/lwa-share:/mnt/x:bogus",
    ],
)
def test_settings_reject_malformed_volume(workspace, registry, entry):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())

    with pytest.raises(ValueError):
        update_instance_settings(workspace, registry, "demo", {"extraVolumes": [entry]})

    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.container.extraVolumes == []


def test_settings_reject_sensitive_host_mount_by_audit(workspace, registry):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())

    with pytest.raises(ValueError, match="安全审计"):
        update_instance_settings(workspace, registry, "demo", {"extraVolumes": ["/etc:/mnt/etc"]})


def test_settings_reject_extra_volumes_for_static_instance(workspace, registry):
    m = InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        version="1",
        servingMode="shared-static",
        static=StaticConfig(routeMode="port"),
    )
    _seed__s3_05_extra_volumes(workspace, registry, m)

    with pytest.raises(ValueError, match="容器实例"):
        update_instance_settings(
            workspace, registry, "demo", {"extraVolumes": ["/mnt/lwa-share:/mnt/share"]}
        )


def test_settings_reject_non_string_list(workspace, registry):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())

    with pytest.raises(ValueError, match="字符串列表"):
        update_instance_settings(workspace, registry, "demo", {"extraVolumes": "/srv:/mnt"})


def _cli_env(monkeypatch, workspace, config):
    def open_env():
        reg = Registry(workspace.db_path)
        reg.open()
        return workspace, config, reg

    monkeypatch.setattr("local_webpage_access.cli.configure.open_workspace_registry", open_env)


def test_configure_cli_extra_volume_repeatable_and_clear(workspace, registry, config, monkeypatch):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())
    _cli_env(monkeypatch, workspace, config)
    runner = CliRunner()

    result = runner.invoke(
        app,
        [
            "configure",
            "demo",
            "--extra-volume",
            "/mnt/lwa-a:/mnt/a:ro",
            "--extra-volume",
            "/mnt/lwa-b:/mnt/b",
        ],
    )
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.container.extraVolumes == ["/mnt/lwa-a:/mnt/a:ro", "/mnt/lwa-b:/mnt/b"]
    assert "lwa restart" in result.output

    result = runner.invoke(app, ["configure", "demo", "--clear-extra-volumes"])
    assert result.exit_code == 0, result.output
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.container.extraVolumes == []


def test_configure_cli_rejects_conflicting_flags(workspace, registry, config, monkeypatch):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())
    _cli_env(monkeypatch, workspace, config)

    result = CliRunner().invoke(
        app,
        [
            "configure",
            "demo",
            "--extra-volume",
            "/mnt/lwa-a:/mnt/a",
            "--clear-extra-volumes",
        ],
    )
    assert result.exit_code == 2
    assert "互斥" in result.output


def test_configure_cli_rejects_sensitive_mount(workspace, registry, config, monkeypatch):
    _seed__s3_05_extra_volumes(workspace, registry, _container_manifest())
    _cli_env(monkeypatch, workspace, config)

    result = CliRunner().invoke(
        app, ["configure", "demo", "--extra-volume", "/etc:/mnt/etc"]
    )
    assert result.exit_code == 2
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.container.extraVolumes == []


# ---- merged from test_s3_06_split.py ----

# ---------------------------------------------------------------------------
# host_container 阶段编排
# ---------------------------------------------------------------------------

_STAGES = (
    "_prepare_previous_container",
    "_render_container_artifacts",
    "_build_container_image",
    "_swap_in_new_container",
)
_POST_STAGES = (
    "_observe_new_container",
    "_commit_verifying_state",
    "_verify_container_deployment",
    "_finalize_container_deploy",
)


def _install_fakes(monkeypatch: pytest.MonkeyPatch, calls: list[str], *, fail_at: str | None,
                   exc: BaseException | None = None) -> object:
    manifest = SimpleNamespace(
        runtime=SimpleNamespace(value="docker-compose"), container=SimpleNamespace(containerId=None)
    )
    ctx = SimpleNamespace(tag="ctx", outcome_settled=False)
    sentinel_result = object()

    class _FakeRuntime:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        @staticmethod
        def ensure_available() -> None:
            calls.append("ensure_available")

    monkeypatch.setattr(hosting, "DockerRuntime", _FakeRuntime)
    monkeypatch.setattr(hosting, "_load_manifest", lambda *_a, **_k: manifest)
    monkeypatch.setattr(hosting, "_record_stage", lambda *_a, **_k: calls.append("record_stage"))
    monkeypatch.setattr(
        "local_webpage_access.container_identity.ensure_non_root_identity_ready",
        lambda *_a, **_k: calls.append("non_root_check"),
    )

    def begin(*_a: Any, **_k: Any) -> object:
        calls.append("_begin_container_deploy")
        return ctx

    monkeypatch.setattr(hosting, "_begin_container_deploy", begin)

    def make_stage(name: str):
        def stage(got_ctx: object, *rest: Any) -> Any:
            assert got_ctx is ctx, f"{name} 必须收到同一份共享状态"
            calls.append(name)
            if name == fail_at and exc is not None:
                raise exc
            if name == "_verify_container_deployment":
                return {"overall_status": "passed"}
            if name == "_finalize_container_deploy":
                return sentinel_result
            return None

        return stage

    for name in (*_STAGES, *_POST_STAGES):
        monkeypatch.setattr(hosting, name, make_stage(name))
    for name in ("_handle_container_deploy_cancelled", "_handle_container_deploy_failed"):
        monkeypatch.setattr(
            hosting, name, lambda got_ctx, e, _n=name: (calls.append(_n), calls.append(type(e).__name__))
        )
    return sentinel_result


def test_host_container_runs_stages_in_order_and_returns_finalized_manifest(monkeypatch) -> None:
    calls: list[str] = []
    result = _install_fakes(monkeypatch, calls, fail_at=None)
    out = hosting.host_container(object(), object(), object(), "demo")  # type: ignore[arg-type]
    assert out is result
    stage_calls = [c for c in calls if c.startswith("_") and c != "_begin_container_deploy"]
    assert stage_calls == [*_STAGES, *_POST_STAGES]
    # 非 root 预检先于任何阶段（先于数据救出/停机/生成器覆写）
    assert calls.index("non_root_check") < calls.index(_STAGES[0])
    assert calls.index("ensure_available") < calls.index("_begin_container_deploy")


@pytest.mark.parametrize("fail_stage", (*_STAGES, *_POST_STAGES))
def test_stage_failure_dispatches_failed_handler_then_reraises(monkeypatch, fail_stage) -> None:
    calls: list[str] = []
    boom = HostingError("boom", instance_id="demo")
    _install_fakes(monkeypatch, calls, fail_at=fail_stage, exc=boom)
    with pytest.raises(HostingError) as info:
        hosting.host_container(object(), object(), object(), "demo")  # type: ignore[arg-type]
    assert info.value is boom  # 收尾后原异常原样抛出
    assert "_handle_container_deploy_failed" in calls
    assert "_handle_container_deploy_cancelled" not in calls
    # 失败后不再进入后续阶段
    all_stages = (*_STAGES, *_POST_STAGES)
    later = all_stages[all_stages.index(fail_stage) + 1 :]
    assert not any(c in calls for c in later)


def test_build_cancelled_dispatches_cancelled_handler_only(monkeypatch) -> None:
    calls: list[str] = []
    cancelled = hosting.BuildCancelled("cancelled by user")
    _install_fakes(monkeypatch, calls, fail_at="_build_container_image", exc=cancelled)
    with pytest.raises(hosting.BuildCancelled):
        hosting.host_container(object(), object(), object(), "demo")  # type: ignore[arg-type]
    assert "_handle_container_deploy_cancelled" in calls
    assert "_handle_container_deploy_failed" not in calls


def test_non_container_instance_rejected_before_any_side_effect(monkeypatch) -> None:
    calls: list[str] = []
    _install_fakes(monkeypatch, calls, fail_at=None)
    monkeypatch.setattr(
        hosting,
        "_load_manifest",
        lambda *_a, **_k: SimpleNamespace(
            runtime=SimpleNamespace(value="static"), container=None
        ),
    )
    with pytest.raises(HostingError):
        hosting.host_container(object(), object(), object(), "demo")  # type: ignore[arg-type]
    assert calls == []  # 未检查 Docker、未登记 build、未动任何阶段


def test_container_deploy_state_defaults_match_pre_split_flags() -> None:
    """拆分前的局部标志初值：全部 False，host_port 在分配前为 0。"""
    fields = hosting._ContainerDeploy.__dataclass_fields__
    for name in ("fresh_port", "old_stopped", "stop_aborted", "up_completed"):
        assert fields[name].default is False
    assert fields["host_port"].default == 0


def test_host_container_stays_a_thin_orchestrator() -> None:
    """防回退：主函数只做编排，阶段细节在各自函数里（拆分前约 440 行）。"""
    lines = inspect.getsource(hosting.host_container).splitlines()
    assert len(lines) <= 110, f"host_container 又膨胀到 {len(lines)} 行"
    for name in (*_STAGES, *_POST_STAGES):
        assert callable(getattr(hosting, name))


# ---------------------------------------------------------------------------
# manager_api 历史类路由子模块
# ---------------------------------------------------------------------------

_HISTORY_PATHS = {
    ("/api/instances/{instance_id}/timeline", "GET"),
    ("/api/instances/{instance_id}/versions", "GET"),
    ("/api/instances/{instance_id}/rollback", "POST"),
}


def _routes() -> dict[tuple[str, str], Any]:
    from local_webpage_access.manager_api import _register_routes

    app = FastAPI()
    _register_routes(app)
    out: dict[tuple[str, str], Any] = {}
    for route in app.routes:
        for method in getattr(route, "methods", None) or ():
            out[(route.path, method)] = route
    return out


def test_history_routes_are_registered_from_submodule() -> None:
    routes = _routes()
    for key in _HISTORY_PATHS:
        assert key in routes, f"缺少路由 {key}"
        assert routes[key].endpoint.__module__ == "local_webpage_access.manager_history_routes"


def test_other_instance_routes_still_defined_in_manager_api() -> None:
    routes = _routes()
    for key in (
        ("/api/instances/{instance_id}", "GET"),
        ("/api/instances/{instance_id}/start", "POST"),
        ("/api/instances/{instance_id}/logs", "GET"),
    ):
        assert routes[key].endpoint.__module__ == "local_webpage_access.manager_api"


def test_history_routes_require_token_like_other_api_routes() -> None:
    from local_webpage_access.manager_api import require_token

    routes = _routes()
    for key in _HISTORY_PATHS:
        deps = [d.call for d in routes[key].dependant.dependencies]
        assert require_token in deps, f"{key} 未挂 token 鉴权"


def test_history_module_import_order_is_cycle_free() -> None:
    """子模块可被独立先行导入（它反向依赖 manager_api，manager_api 只惰性导入它）。"""
    import importlib
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import local_webpage_access.manager_history_routes as m; "
            "assert callable(m.register_history_routes)",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert importlib.import_module("local_webpage_access.manager_api")


# ---- merged from test_s3_audit_fixes.py ----

# ---- BUG-798：孤儿片段巡检 ------------------------------------------------------


def test_patrol_with_orphan_fragment_records_event_without_fk_crash(
    workspace, registry
) -> None:
    """孤儿片段（实例未登记）不触发外键异常；事件落 NULL 实例且按签名去重。"""
    config = Config(staticGateway="builtin")
    ghost = workspace.static_sites / "ghost.conf"
    ghost.parent.mkdir(parents=True, exist_ok=True)
    ghost.write_text("# ghost\n", encoding="utf-8")

    # 旧代码在第一次调用即抛 FOREIGN KEY constraint failed
    run_consistency_patrol(workspace, config, registry)
    run_consistency_patrol(workspace, config, registry)  # 同组漂移去重

    events = [
        e
        for e in registry.list_events(None, limit=50)
        if e["event_type"] == CONSISTENCY_EVENT_TYPE
    ]
    assert len(events) == 1
    assert events[0]["instance_id"] is None  # 未登记实例 → 全局事件
    assert "ghost.conf" in events[0]["message"]


# ---- 共用夹具 -------------------------------------------------------------------


@pytest.fixture()
def seeded(workspace, registry):
    """登记容器实例（manifest imageId 用生产格式：带 sha256: 前缀）。"""
    workspace.ensure_app_dirs("demo")
    manifest = make_container_manifest("demo", status=Status.RUNNING)
    manifest.container.imageId = "sha256:img-10"
    manifest.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(manifest)
    return manifest


def _mk_build__s3_audit_fixes(registry, image_id: str, *, status: str = "success") -> int:
    bid = registry.add_build("demo", status="running")
    registry.finish_build(bid, status=status)
    registry.record_build_artifacts(
        bid, image_ref=f"lwa-demo-app:b{bid}", image_id=image_id,
        source_hash=None, config_snapshot=None,
    )
    return bid


# ---- BUG-800：GC 上一可用版本保护 + 镜像 ID 归一化 --------------------------------


def test_gc_protects_previous_good_at_retention_one(workspace, registry, seeded,
                                                    monkeypatch) -> None:
    """imageRetention=1 时上一可用版本仍受保护；in_use 带前缀不影响判定。"""
    config = Config(staticGateway="builtin", imageRetention=1)
    b9 = _mk_build__s3_audit_fixes(registry, "img-9")  # 旧：上一可用版本
    b10 = _mk_build__s3_audit_fixes(registry, "img-10")  # 新：当前构建（在用）
    rm_calls: list[str] = []
    monkeypatch.setattr(versions, "_image_rm", lambda ref: rm_calls.append(ref))
    monkeypatch.setattr(versions, "image_exists", lambda ref: False)

    # 生产格式：_gc_after_deploy 传入 manifest.container.imageId（带 sha256: 前缀）
    result = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="sha256:img-10"
    )

    assert result["removed"] == []
    assert result["kept"] == [b10, b9]
    assert rm_calls == []


def test_gc_previous_good_skips_in_use_image(workspace, registry, seeded,
                                              monkeypatch) -> None:
    """in-use 是旁支镜像（不在构建行）时，上一可用=最新成功构建，仍受保护。"""
    config = Config(staticGateway="builtin", imageRetention=1)
    b10 = _mk_build__s3_audit_fixes(registry, "img-10")
    rm_calls: list[str] = []
    monkeypatch.setattr(versions, "_image_rm", lambda ref: rm_calls.append(ref))
    monkeypatch.setattr(versions, "image_exists", lambda ref: False)

    result = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="sha256:img-side"
    )

    assert result["removed"] == []
    assert result["kept"] == [b10]
    assert rm_calls == []


# ---- BUG-802：GC 后清空产物列 ----------------------------------------------------


def test_gc_clears_artifact_columns_for_removed_rows(workspace, registry, seeded,
                                                      monkeypatch) -> None:
    """镜像确认不在后置空产物列：旧行不再参与 GC 重试与版本列表；rm 失败时保留重试。"""
    config = Config(staticGateway="builtin", imageRetention=2)
    b1 = _mk_build__s3_audit_fixes(registry, "img-1")
    b2 = _mk_build__s3_audit_fixes(registry, "img-2")
    _mk_build__s3_audit_fixes(registry, "img-3")  # 最新构建，在用
    rm_calls: list[str] = []
    monkeypatch.setattr(versions, "_image_rm", lambda ref: rm_calls.append(ref))
    # 第一轮：rm 后镜像仍在（模拟 image rm 失败）→ 行保留，下轮重试
    monkeypatch.setattr(versions, "image_inspect_status", lambda ref: "present")

    first = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-3"
    )
    assert first["removed"] == [b1]
    rows = {r["id"]: r for r in registry.list_builds("demo")}
    assert rows[b1]["image_ref"] == f"lwa-demo-app:b{b1}"  # 未清空，等待重试

    # 第二轮：镜像已不在 → 置空产物列
    monkeypatch.setattr(versions, "image_inspect_status", lambda ref: "missing")
    second = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-3"
    )
    assert second["removed"] == [b1]
    assert rm_calls == [f"lwa-demo-app:b{b1}", f"lwa-demo-app:b{b1}"]  # 重试过一次
    rows = {r["id"]: r for r in registry.list_builds("demo")}
    assert rows[b1]["image_ref"] is None
    assert rows[b1]["image_id"] is None
    assert rows[b1]["config_snapshot"] is None
    assert rows[b2]["image_ref"] == f"lwa-demo-app:b{b2}"  # 保留行不动（上一可用）

    # 第三轮：已清行不再参与 GC
    third = versions.gc_build_artifacts(
        workspace, config, registry, "demo", in_use_image_id="img-3"
    )
    assert third["removed"] == []
    assert rm_calls == [f"lwa-demo-app:b{b1}", f"lwa-demo-app:b{b1}"]


# ---- BUG-801：版本面板 inUse 归一化 ----------------------------------------------


def test_versions_payload_inuse_normalizes_sha256_prefix(workspace, registry, seeded,
                                                          monkeypatch) -> None:
    """containers 行（带前缀）vs builds 行（去前缀）比较须归一化，「在用」正确显示。"""
    from local_webpage_access.manager_history_routes import versions_payload

    monkeypatch.setattr(
        "local_webpage_access.versions.list_versions",
        lambda reg, iid: [
            {"id": 3, "imageId": "img-10", "imagePresent": True, "status": "success"},
            {"id": 2, "imageId": "img-9", "imagePresent": True, "status": "success"},
        ],
    )
    monkeypatch.setattr(
        "local_webpage_access.versions.retained_disk_usage_bytes",
        lambda reg, iid: (2, 4096),
    )

    payload = versions_payload(workspace, None, registry, "demo")

    assert payload["versions"][0]["inUse"] is True
    assert payload["versions"][1]["inUse"] is False


# ---- merged from test_s3_review_fixes.py ----

COMPOSE_CURRENT__s3_review_fixes = s301.COMPOSE_CURRENT
deployed__s3_review_fixes = s301.deployed
rt__s3_review_fixes = s301.rt


def _mark_current_build_successful(workspace: Workspace, registry: Registry, b2: int) -> None:
    """把 deployed 夹具里的失败构建 b2 改为成功，并登记为当前在用镜像 img-current。"""
    registry.finish_build(b2, status="success")
    snap = workspace.app_docker("demo") / "builds" / str(b2)
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "compose.yaml").write_text(COMPOSE_CURRENT__s3_review_fixes, encoding="utf-8")
    (snap / "Dockerfile").write_text("FROM x\n", encoding="utf-8")
    (snap / ".env").write_text("A=1\n", encoding="utf-8")
    registry.record_build_artifacts(
        b2,
        image_ref=f"lwa-demo-app:b{b2}",
        image_id="img-current",
        source_hash="hash-current",
        config_snapshot=str(snap),
    )


# ---- 1. 默认回滚不得选中当前在用版本 -----------------------------------------------


def test_select_rollback_target_excludes_in_use_image(workspace, registry, deployed__s3_review_fixes):
    _mark_current_build_successful(workspace, registry, deployed__s3_review_fixes["b2"])
    from unittest.mock import patch

    with patch("local_webpage_access.versions.image_exists", lambda ref: True):
        newest = rollback.select_rollback_target(workspace, registry, "demo")
        assert newest["id"] == deployed__s3_review_fixes["b2"]

        previous = rollback.select_rollback_target(
            workspace, registry, "demo", exclude_image_id="img-current"
        )
        assert previous["id"] == deployed__s3_review_fixes["b1"]

        normalized = rollback.select_rollback_target(
            workspace, registry, "demo", exclude_image_id="sha256:img-current"
        )
        assert normalized["id"] == deployed__s3_review_fixes["b1"]


def test_default_rollback_targets_previous_not_current(
    workspace, registry, config, deployed__s3_review_fixes, rt__s3_review_fixes, monkeypatch
):
    runtime, order, tags = rt__s3_review_fixes
    _mark_current_build_successful(workspace, registry, deployed__s3_review_fixes["b2"])
    monkeypatch.setattr(
        hosting,
        "_evaluate_container_verification",
        lambda *a, **k: {
            "overall_status": "passed",
            "liveness_passed": True,
            "mandatory_all_passed": True,
            "optional_warnings": [],
            "probe_notes": [],
            "observed_capabilities": [],
        },
    )

    manifest = rollback.rollback_instance(workspace, config, registry, "demo")

    assert manifest.container.imageId == "img-old"
    assert (f"lwa-demo-app:b{deployed__s3_review_fixes['b1']}", "lwa-demo-app:latest") in tags
    assert (f"lwa-demo-app:b{deployed__s3_review_fixes['b2']}", "lwa-demo-app:latest") not in tags


def test_default_rollback_without_previous_version_is_refused(
    workspace, registry, config, deployed__s3_review_fixes, rt__s3_review_fixes, monkeypatch
):
    # 只有当前在用版本可用（b1 镜像已被清理）：默认回滚必须拒绝，而不是原地重部署
    _mark_current_build_successful(workspace, registry, deployed__s3_review_fixes["b2"])
    monkeypatch.setattr(
        "local_webpage_access.versions.image_exists",
        lambda ref: ref != f"lwa-demo-app:b{deployed__s3_review_fixes['b1']}",
    )
    from local_webpage_access.errors import HostingError

    with pytest.raises(HostingError, match="没有可回滚的留档版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")


# ---- 2. 镜像占用统计不因单个缺失镜像归零 ----------------------------------------


def test_image_disk_usage_counts_present_images_when_one_is_missing(monkeypatch):
    stdout = json.dumps([{"Size": 100}, {"Size": 50}])

    def fake_docker(args, *, timeout=60):
        return subprocess.CompletedProcess(
            args=["docker", *args],
            returncode=1,  # 有一个引用不存在时 docker 以非零退出，但 stdout 仍有存在镜像
            stdout=stdout,
            stderr="Error: No such image: gone:b1",
        )

    monkeypatch.setattr(versions, "_docker", fake_docker)
    assert versions.image_disk_usage_bytes(["a:b1", "b:b2", "gone:b1"]) == 150


def test_image_disk_usage_zero_when_nothing_parses(monkeypatch):
    monkeypatch.setattr(
        versions,
        "_docker",
        lambda args, *, timeout=60: subprocess.CompletedProcess(args, 1, stdout="", stderr="x"),
    )
    assert versions.image_disk_usage_bytes(["gone:b1"]) == 0


# ---- 3. 时间线在 manifest 损坏时仍可输出 -------------------------------------------


def test_logs_timeline_survives_corrupt_manifest(workspace_root: Path, monkeypatch):
    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    config = Config(staticGateway="builtin", portPool={"start": 21000, "end": 21050})
    reg = Registry(ws.db_path)
    reg.open()
    ws.ensure_app_dirs("demo")
    m = InstanceManifest(
        id="demo",
        name="demo",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        version="1",
        servingMode="shared-static",
        static=StaticConfig(routeMode="port"),
    )
    m.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(m)
    reg.add_event("demo", "start", "事件仍可见", source="cli")
    ws.app_manifest_path("demo").write_text("{broken", encoding="utf-8")

    def open_env():
        return ws, config, reg

    monkeypatch.setattr("local_webpage_access.cli.lifecycle.open_workspace_registry", open_env)
    result = CliRunner().invoke(cli_app, ["logs", "demo", "--timeline"])
    assert result.exit_code == 0, result.output
    assert "manifest 读取失败" in result.output
    assert "[cli] start" in result.output


# ---- 4. 生成物 mtime 判定覆盖 .env / Dockerfile -------------------------------------


def test_manual_env_edit_is_detected_even_when_compose_is_older(workspace, registry):
    workspace.ensure_app_dirs("demo")
    m = make_container_manifest("demo", status=Status.RUNNING)
    m.container.hostPort = 21001
    compose = workspace.app_compose_path("demo")
    dockerfile = workspace.app_dockerfile_path("demo")
    env = workspace.app_env_path("demo")
    compose.parent.mkdir(parents=True, exist_ok=True)
    compose.write_text("services: {}\n", encoding="utf-8")
    dockerfile.write_text("FROM x\n", encoding="utf-8")
    env.write_text("A=1\n", encoding="utf-8")
    m.deploymentFingerprints = {
        "configHash": _compute_config_fingerprint(compose, dockerfile, env)
    }
    m.save(workspace.app_manifest_path("demo"))
    registry.upsert_from_manifest(m)

    base = compose.stat().st_mtime
    os.utime(compose, (base - 300, base - 300))
    os.utime(dockerfile, (base - 300, base - 300))
    os.utime(workspace.app_manifest_path("demo"), (base - 120, base - 120))
    env.write_text("A=2\n", encoding="utf-8")  # 只手改 .env
    os.utime(env, (base, base))

    drifts = collect_drifts(workspace, Config(staticGateway="builtin"), registry)
    assert any(d.family == "artifacts" for d in drifts)


# ---- merged from test_bug1023_1024_migration_shell.py ----

@pytest.mark.parametrize("platform", ["macos", "linux"])
@pytest.mark.parametrize("gateway,manager", [
    ("builtin", False), ("builtin", True), ("caddy", False), ("caddy", True),
])
def test_migration_and_rollback_keep_config_disabled_units_off(
    tmp_path, monkeypatch, platform, gateway, manager
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setattr(asm, "detect_platform", lambda: platform)
    monkeypatch.setattr(asm, "systemd_available", lambda: True)
    monkeypatch.setattr(asm, "_migrate_detached_for_supervision", lambda *a, **k: True)
    monkeypatch.setattr(asm, "_prepare_daemon_for_supervision", lambda *a, **k: None)
    monkeypatch.setattr(
        "local_webpage_access.static_gateway.StaticGateway._sync_main_config",
        lambda *a, **k: None,
    )
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.maybe_start_gateway", lambda *a, **k: None
    )
    old, new = tmp_path / "old", tmp_path / "new"
    ws = Workspace(old)
    ws.ensure_workspace_dirs()
    asm.install(
        ws, Config(staticGateway="caddy", managerEnabled=True),
        with_caddy=True, enable=False, linger=False,
    )
    backend = asm.select_backend()
    # 模拟历史 UNKNOWN 单元；repair 必须保留、重写，配置关闭时保持停用。
    for name in ("manager", "gateway"):
        path = backend.unit_path(name)
        if platform == "macos":
            raw = plistlib.loads(path.read_bytes())
            del raw["WorkingDirectory"]
            path.write_bytes(plistlib.dumps(raw))
        else:
            path.write_text("\n".join(
                line for line in path.read_text().splitlines()
                if not line.startswith("WorkingDirectory=")
            ) + "\n", encoding="utf-8")

    record = []
    runner = _fake_runner(record)
    monkeypatch.setattr(asm, "repair", functools.partial(asm.repair, runner=runner))
    monkeypatch.setattr(asm, "enable", functools.partial(asm.enable, runner=runner))
    config = Config(staticGateway=gateway, managerEnabled=manager)
    snapshot = wm.MigrateSnapshot(
        autostart_installed=["daemon", "manager", "gateway"], workspace_root=str(old)
    )
    expected = {"daemon"}
    if manager:
        expected.add("manager")
    if gateway == "caddy":
        expected.add("gateway")
    for source, destination in ((old, new), (new, old)):
        source.rename(destination)
        ws = Workspace(destination)
        actions = wm.regenerate_after_move(ws, config, snapshot=snapshot, moved_from=source)
        assert "autostart_repair" in actions
        for name in asm.ALL_SERVICES:
            assert backend.is_enabled(name, runner) is (name in expected)
        # repair 已启用目标服务；先停用才能证明 restore 真正恢复了它们，
        # 避免 restore 变成空操作时测试仍然通过。
        for name in expected:
            _outcomes, ok = backend.disable(name, runner)
            assert ok
        record.clear()
        assert wm.restore_instances(ws, config, None, snapshot) == []
        for name in asm.ALL_SERVICES:
            assert asm.unit_points_to_workspace(backend, name, destination)
            assert backend.is_enabled(name, runner) is (name in expected)
            assert backend.is_loaded(name, runner) is (name in expected)
        for name in set(asm.ALL_SERVICES) - expected:
            assert not any(
                any(name in part for part in cmd) and "enable" in cmd
                for cmd in record
            )


@pytest.mark.parametrize("platform", ["macos", "linux"])
@pytest.mark.parametrize("restore_daemon", [False, True])
def test_restore_leaves_foreign_and_non_snapshot_units_untouched(
    tmp_path, monkeypatch, platform, restore_daemon
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "user-config"))
    monkeypatch.setattr(asm, "detect_platform", lambda: platform)
    monkeypatch.setattr(asm, "systemd_available", lambda: True)
    monkeypatch.setattr(asm, "_migrate_detached_for_supervision", lambda *a, **k: True)
    monkeypatch.setattr(
        "local_webpage_access.gateway_service.maybe_start_gateway", lambda *a, **k: None
    )
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    backend = asm.select_backend()
    for name in asm.ALL_SERVICES:
        root = tmp_path / "other-workspace" if name == "gateway" else ws.root
        backend.write_unit(name, backend.render(name, python_exe="/py", workspace_root=root))
    original_gateway = backend.unit_path("gateway").read_bytes()
    record = []
    runner = _fake_runner(record)
    for name in ("daemon", "manager"):
        backend.disable(name, runner)
    record.clear()
    monkeypatch.setattr(asm, "enable", functools.partial(asm.enable, runner=runner))
    snapshot = wm.MigrateSnapshot(
        autostart_installed=["gateway", "daemon"] if restore_daemon else ["gateway"]
    )
    wm.restore_instances(ws, Config(staticGateway="caddy", managerEnabled=True), None, snapshot)
    assert backend.unit_path("gateway").read_bytes() == original_gateway
    assert not any(any(name in part for part in cmd) for cmd in record
                   for name in ("manager", "gateway"))
    assert backend.is_enabled("manager", runner) is False
    assert backend.is_enabled("daemon", runner) is restore_daemon


_BACKTICK_PREFIXES = [
    '''echo "`printf "'"`"''',
    '''echo `printf '"'`''',
    '''echo "$(printf '%s' "`printf "'"`")"''',
    '''echo "`printf '%s' "$(printf "'")"`"''',
    r'''echo "\`"''',
    '''echo '`literal && pnpm run nested`' ''',
    '''echo "`printf '%s' 'a && b'`"''',
    r'''echo "`printf '%s' \`printf x\``"''',
]


@pytest.mark.parametrize("prefix", _BACKTICK_PREFIXES)
def test_backtick_quotes_preserve_top_level_build_segments(tmp_path, monkeypatch, prefix) -> None:
    command = prefix + " && pnpm run build"
    assert _split_shell_and_segments(command) == [prefix + " ", " pnpm run build"]
    monkeypatch.setattr(
        "local_webpage_access.hosting.shutil.which",
        lambda name, path=None: "/fake/corepack" if name == "corepack" else None,
    )
    assert _resolve_host_build_command(command, tmp_path, pinned=("pnpm", "8.15.9")) == (
        prefix + " && corepack pnpm@8.15.9 run build"
    )


@pytest.mark.skipif(os.name == "nt", reason="需要 POSIX sh 执行反引号语法")
@pytest.mark.parametrize("prefix", _BACKTICK_PREFIXES)
def test_backtick_build_executes_pinned_pm_instead_of_global_pm(tmp_path, prefix) -> None:
    for name, body in (
        ("corepack", 'echo "PINNED $*"; test "$1" = pnpm@8.15.9'),
        ("pnpm", 'echo WRONG_GLOBAL_PM >&2; exit 42'),
        ("yarn", "exit 0"),
    ):
        tool = tmp_path / name
        tool.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
        tool.chmod(0o755)
    command = prefix + " && pnpm run build"
    resolved = _resolve_host_build_command(
        command, tmp_path, pinned=("pnpm", "8.15.9"), path=str(tmp_path)
    )
    assert not _frontend_needs_pm_shims(
        tmp_path, "corepack pnpm@8.15.9 install", resolved, path=str(tmp_path)
    )
    result = subprocess.run(
        ["/bin/sh", "-c", resolved], capture_output=True, text=True,
        env={**os.environ, "PATH": str(tmp_path)}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "PINNED pnpm@8.15.9 run build" in result.stdout
    assert "WRONG_GLOBAL_PM" not in result.stderr


# ---- merged from test_liveness_rollback_residuals.py ----

class _BrokenRuntime:
    def __init__(self, *args, **kwargs) -> None:
        pass

    def is_running(self, instance_id: str) -> bool:
        raise RuntimeError("docker 不可用")


def test_liveness_rollback_returns_and_records_residuals(monkeypatch) -> None:
    monkeypatch.setattr(hosting, "DockerRuntime", _BrokenRuntime)
    monkeypatch.setattr(hosting, "_container_probe_context", lambda *a, **k: {})

    manifest = MagicMock()
    registry = MagicMock()
    residuals = hosting._liveness_failed_rollback(
        MagicMock(), MagicMock(), registry, "demo", manifest, 18000, False, "探针失败"
    )

    assert any("停止容器" in item and "docker 不可用" in item for item in residuals)
    assert manifest.status == Status.FAILED
    assert "回滚残留" in manifest.lastError
    event_types = [c.args[1] for c in registry.add_event.call_args_list]
    assert "rollback_failed" in event_types


def test_liveness_rollback_clean_run_has_no_residuals(monkeypatch) -> None:
    class _IdleRuntime:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def is_running(self, instance_id: str) -> bool:
            return False

    monkeypatch.setattr(hosting, "DockerRuntime", _IdleRuntime)
    monkeypatch.setattr(hosting, "_container_probe_context", lambda *a, **k: {})

    manifest = MagicMock()
    registry = MagicMock()
    residuals = hosting._liveness_failed_rollback(
        MagicMock(), MagicMock(), registry, "demo", manifest, 18000, False, "探针失败"
    )

    assert residuals == []
    event_types = [c.args[1] for c in registry.add_event.call_args_list]
    assert "rollback_failed" not in event_types


# ---- merged from test_s3_01_docker_versions_integration.py ----

# Docker 开关仅约束下方四个真实环境用例，避免跳过本模块的回滚单测。
def _run(args: list[str], *, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_body(port: int) -> bytes:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as resp:
        return resp.read()


def _wait_serving(port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if _http_body(port):
                return
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    raise AssertionError(f"端口 {port} 未在时限内开始服务")


def _write_project(root: Path, content: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "index.html").write_text(content, encoding="utf-8")
    (root / "Dockerfile").write_text(
        textwrap.dedent(
            """\
            FROM python:3.13-slim
            WORKDIR /app
            COPY index.html .
            CMD ["python", "-m", "http.server", "8000"]
            """
        ),
        encoding="utf-8",
    )


@pytest.fixture()
def stack(tmp_path: Path):
    """真实 compose 项目（v1 内容）+ 挂到 LWA 临时工作区的 docker/ 目录。"""
    from local_webpage_access.paths import Workspace

    project = f"lwa-s31-{uuid.uuid4().hex[:8]}"
    ctx = tmp_path / "ctx"
    _write_project(ctx, "<html>version-one</html>")
    port = _free_port()
    ws_root = tmp_path / "ws"
    ws = Workspace(ws_root)
    ws.ensure_workspace_dirs()
    ws.ensure_app_dirs("demo")
    docker_dir = ws.app_docker("demo")
    (docker_dir / "compose.yaml").write_text(
        textwrap.dedent(
            f"""\
            name: {project}
            services:
              app:
                build:
                  context: {ctx}
                ports:
                  - "{port}:8000"
            """
        ),
        encoding="utf-8",
    )
    (docker_dir / "Dockerfile").write_text("FROM python:3.13-slim\n", encoding="utf-8")
    (docker_dir / ".env").write_text("A=1\n", encoding="utf-8")
    yield {"project": project, "ctx": ctx, "port": port, "ws": ws}
    _run(["docker", "compose", "-f", str(docker_dir / "compose.yaml"), "down",
          "--remove-orphans"], timeout=120)
    _run(["docker", "image", "rm", "-f", f"{project}-app:latest",
          f"{project}-app:prev"], timeout=120)


def _compose(stack: dict, *args: str, timeout: int = 600) -> subprocess.CompletedProcess:
    compose = stack["ws"].app_docker("demo") / "compose.yaml"
    return _run(["docker", "compose", "-f", str(compose), *args], timeout=timeout)


@requires_docker_opt_in
def test_tag_resolve_exists_and_disk_usage(stack: dict) -> None:
    from local_webpage_access import versions

    assert _compose(stack, "build").returncode == 0
    repo = f"{stack['project']}-app"
    image_id = versions.resolve_repo_image_id(repo)
    assert image_id, "构建后应能解析 <repo>:latest 的镜像 ID"

    versions.tag_build_image(image_id, f"{repo}:b1")
    assert versions.image_exists(f"{repo}:b1") is True
    assert versions.image_exists(f"{repo}:b9") is False
    assert versions.image_disk_usage_bytes([f"{repo}:b1"]) > 0


@requires_docker_opt_in
def test_snapshot_roundtrip_real_files(stack: dict) -> None:
    from local_webpage_access import versions

    ws = stack["ws"]
    snap = versions.snapshot_config(ws, "demo", 1)
    assert snap is not None and (snap / "compose.yaml").is_file()

    (ws.app_docker("demo") / "compose.yaml").write_text("# tampered\n", encoding="utf-8")
    assert versions.restore_config_snapshot(ws, "demo", 1) is True
    assert "name:" in (ws.app_docker("demo") / "compose.yaml").read_text(encoding="utf-8")


@requires_docker_opt_in
def test_gc_removes_real_tag_but_keeps_in_use(stack: dict) -> None:
    from local_webpage_access import versions
    from local_webpage_access.models import DesiredState, Kind, ResourceProfile, Runtime
    from local_webpage_access.models import ServingMode, Status
    from local_webpage_access.models import InstanceManifest, ContainerConfig
    from local_webpage_access.registry import Registry

    ws = stack["ws"]
    repo = f"{stack['project']}-app"
    assert _compose(stack, "build").returncode == 0
    image_v1 = versions.resolve_repo_image_id(repo)
    # 造一个真实存在的「新版本」镜像（v1 + 一层 ENV），与 v1 不同 image_id
    derived = subprocess.run(
        ["docker", "build", "-q", "-t", f"{repo}:derived", "-"],
        input=f"FROM {repo}:latest\nENV LWA_GC_DERIVED=1\n",
        capture_output=True, text=True, timeout=300, check=False,
    )
    assert derived.returncode == 0, derived.stderr
    image_v2 = versions.resolve_repo_image_id(f"{repo}:derived")
    assert image_v2 and image_v2 != image_v1

    reg = Registry(ws.root / "registry" / "local-web.db")
    reg.open()
    stale = []
    try:
        manifest = InstanceManifest(
            id="demo", name="Demo", version="1", kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE, servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.SMALL,
            container=ContainerConfig(
                projectName=stack["project"], serviceName="app", internalPort=8000,
                composePath=str(ws.app_compose_path("demo")),
                dockerfilePath=str(ws.app_dockerfile_path("demo")),
            ),
            desiredState=DesiredState.RUNNING, status=Status.RUNNING,
        )
        reg.upsert_from_manifest(manifest)
        # 最旧的一行是不同于在用镜像的上一可用版本，必须保护其真实标签。
        prev = reg.add_build("demo", status="running")
        reg.finish_build(prev, status="success")
        reg.record_build_artifacts(
            prev, image_ref=f"{repo}:bprev", image_id=image_v1,
            source_hash="h-prev", config_snapshot=None,
        )
        versions.tag_build_image(image_v1, f"{repo}:bprev")
        stale_ids = []
        for i in range(4):  # retention=3：清理最旧的重复镜像构建，保留上一可用版本。
            bid = reg.add_build("demo", status="running")
            reg.finish_build(bid, status="success")
            reg.record_build_artifacts(
                bid, image_ref=f"{repo}:old{i}", image_id=image_v2,
                source_hash=f"h{i}", config_snapshot=None,
            )
            versions.tag_build_image(image_v2, f"{repo}:old{i}")
            stale.append(f"{repo}:old{i}")
            stale_ids.append(bid)

        result = versions.gc_build_artifacts(ws, _config(), reg, "demo",
                                             in_use_image_id=image_v2)
        assert result["removed"] == [stale_ids[0]]
        assert prev in result["kept"]
        assert versions.image_exists(f"{repo}:bprev") is True
        assert versions.image_exists(stale[0]) is False
        assert versions.image_exists(stale[-1]) is True
        # 在用镜像本身（latest 与 derived 指向的 image_v2）不受影响
        assert versions.image_exists(f"{repo}:latest") is True
        assert versions.image_exists(f"{repo}:derived") is True
    finally:
        reg.close()
        _run(["docker", "image", "rm", f"{repo}:bprev", f"{repo}:derived", *stale])


def _config():
    from local_webpage_access.config import Config, PortPool

    return Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050),
                  imageRetention=3)


@requires_docker_opt_in
def test_rollback_mechanism_restores_old_content(stack: dict) -> None:
    """回滚机制全链：v1 服务 → 快照 → v2 构建 → down → 恢复快照 →
    v1 镜像打回 :latest → up → 旧内容恢复。"""
    from local_webpage_access import versions

    ws = stack["ws"]
    repo = f"{stack['project']}-app"

    assert _compose(stack, "build").returncode == 0
    assert _compose(stack, "up", "-d").returncode == 0
    _wait_serving(stack["port"])
    assert b"version-one" in _http_body(stack["port"])
    image_v1 = versions.resolve_repo_image_id(repo)

    # S3-01 留档：v1 快照 + b1 标签
    assert versions.snapshot_config(ws, "demo", 1) is not None
    versions.tag_build_image(image_v1, f"{repo}:b1")

    # v2 上线
    _write_project(stack["ctx"], "<html>version-two</html>")
    assert _compose(stack, "build").returncode == 0
    assert _compose(stack, "up", "-d").returncode == 0
    _wait_serving(stack["port"])
    assert b"version-two" in _http_body(stack["port"])

    # 回滚：停 → 恢复快照 → b1 打回 latest → up
    assert _compose(stack, "down").returncode == 0
    assert versions.restore_config_snapshot(ws, "demo", 1) is True
    versions.tag_build_image(f"{repo}:b1", f"{repo}:latest")
    assert _compose(stack, "up", "-d").returncode == 0
    _wait_serving(stack["port"])
    body = _http_body(stack["port"])
    assert b"version-one" in body
    assert b"version-two" not in body


@requires_docker_opt_in
def test_real_docker_rollback_compensation_up_failure_marks_failed(
    stack: dict, monkeypatch
) -> None:
    """真实目标 up/retag/down 后补偿 up 失败，不得登记原版本已恢复运行。"""
    from local_webpage_access import versions
    from local_webpage_access.models import ContainerConfig, DesiredState, InstanceManifest
    from local_webpage_access.models import Kind, ResourceProfile, Runtime, ServingMode, Status
    from local_webpage_access.registry import Registry

    ws = stack["ws"]
    repo = f"{stack['project']}-app"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.SMALL,
            container=ContainerConfig(
                projectName=stack["project"],
                serviceName="app",
                internalPort=8000,
                hostPort=stack["port"],
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
            ),
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)

        assert _compose(stack, "build").returncode == 0
        assert _compose(stack, "up", "-d").returncode == 0
        _wait_serving(stack["port"])
        assert b"version-one" in _http_body(stack["port"])
        image_v1 = versions.resolve_repo_image_id(repo)
        build_v1 = reg.add_build("demo", status="running")
        reg.finish_build(build_v1, status="success")
        snapshot = versions.snapshot_config(ws, "demo", build_v1)
        versions.tag_build_image(image_v1, f"{repo}:b{build_v1}")
        reg.record_build_artifacts(
            build_v1,
            image_ref=f"{repo}:b{build_v1}",
            image_id=image_v1,
            source_hash="v1",
            config_snapshot=str(snapshot) if snapshot else None,
        )

        _write_project(stack["ctx"], "<html>version-two</html>")
        assert _compose(stack, "build").returncode == 0
        assert _compose(stack, "up", "-d").returncode == 0
        _wait_serving(stack["port"])
        assert b"version-two" in _http_body(stack["port"])
        image_v2 = versions.resolve_repo_image_id(repo)
        assert image_v2 and image_v2 != image_v1
        manifest.container.imageId = image_v2
        manifest.container.containerId = rollback.DockerRuntime(ws, reg).container_id("demo")
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        build_v2 = reg.add_build("demo", status="running")
        reg.finish_build(build_v2, status="failed", error_summary="v2 verification failed")

        real_up = rollback.DockerRuntime.up
        up_calls = {"count": 0}

        def fail_compensation_up(self, *args, **kwargs):
            up_calls["count"] += 1
            if up_calls["count"] == 2:
                raise DockerError("injected compensation up failure", instance_id="demo")
            return real_up(self, *args, **kwargs)

        monkeypatch.setattr(rollback.DockerRuntime, "up", fail_compensation_up)
        monkeypatch.setattr(
            hosting,
            "_evaluate_container_verification",
            lambda *args, **kwargs: _verify("failed"),
        )
        with pytest.raises(HostingError, match="未能恢复原版本"):
            rollback.rollback_instance(ws, _config(), reg, "demo", to_build_id=build_v1, yes=True)

        assert up_calls["count"] == 2
        saved = InstanceManifest.load(ws.app_manifest_path("demo"))
        assert saved.status == Status.FAILED
        assert saved.container is not None and saved.container.containerId is None
        assert reg.get_instance("demo")["status"] == Status.FAILED.value
        assert not (reg.get_container("demo") or {}).get("container_id")
        assert rollback.DockerRuntime(ws, reg).is_running("demo") is False
    finally:
        reg.close()
        _run(["docker", "image", "rm", "-f", f"{repo}:b1"], timeout=120)


# ---- W02/H7 补偿启动前核实镜像身份、生成物与路由时序 -------------------------


def _h7_instrument(monkeypatch, order, outcomes):
    """把 verify 与 route 同步追加到共享顺序表，便于断言调用时序。"""

    def _verify_recorded(*a, **k):
        order.append("verify")
        return outcomes.pop(0)

    def _route_recorded(*a, **k):
        order.append("route")

    monkeypatch.setattr(hosting, "_evaluate_container_verification", _verify_recorded)
    monkeypatch.setattr(rollback, "_sync_visibility_routes_after_rollback", _route_recorded)


def test_h7_compensation_tag_restore_failure_does_not_start(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed")])
    calls = {"n": 0}

    def _tag_restore_fails(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            tags.append((src, dst))
            return
        raise DockerError("补偿打标签失败", instance_id="demo", action="tag")

    monkeypatch.setattr(rebuild_txn, "tag_image", _tag_restore_fails)
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "原镜像打回 latest 失败" in str(excinfo.value)
    # 目标 up 之后标签恢复失败：补偿仅 down，不得再次 up，也不得同步补偿路由
    assert order == ["stop", "up", "route", "verify", "down"]
    assert tags == [("lwa-demo-app:b1", "lwa-demo-app:latest")]
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None and saved.container.containerId is None
    events = registry._fetchall(
        "SELECT event_type FROM events WHERE instance_id = ? ORDER BY id", ("demo",)
    )
    assert any(row["event_type"] == "rollback_failed" for row in events)


def test_h7_compensation_missing_image_does_not_start(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed")])
    # 目标镜像仍存在以通过选目标；补偿阶段原镜像查询为缺失
    monkeypatch.setattr(
        versions, "image_exists", lambda ref: ref == "lwa-demo-app:b1"
    )
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "原镜像不存在" in str(excinfo.value)
    assert order == ["stop", "up", "route", "verify", "down"]
    assert len(tags) == 2  # 目标打回 + 补偿打回尝试；标签指向不符/缺失阻断启动
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None and saved.container.containerId is None


def test_h7_compensation_observed_wrong_image_isolates_without_routes(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    # 目标启动/健康通过前失败；补偿启动后观测到的实际容器镜像与原件不符
    runtime.image_id.return_value = "img-wrong"
    _h7_instrument(monkeypatch, order, [_verify("failed")])
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "观测到的镜像与原镜像不一致" in str(excinfo.value)
    # 目标 stop/up/route/verify → 补偿 down/up → 镜像不符再次 down 隔离；无补偿路由
    assert order == ["stop", "up", "route", "verify", "down", "up", "down"]
    assert order.count("route") == 1
    assert order.count("verify") == 1
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None and saved.container.containerId is None


def test_h7_compensation_health_failure_keeps_routes_unavailable(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed"), _verify("failed")])
    with pytest.raises(HostingError) as excinfo:
        rollback.rollback_instance(workspace, config, registry, "demo")
    assert "验证未通过" in str(excinfo.value)
    # 健康复验未通过：补偿启动之后不得恢复路由；验证失败后再次停下并核实隔离
    assert order == ["stop", "up", "route", "verify", "down", "up", "verify", "down"]
    assert order.count("route") == 1
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.FAILED
    assert saved.container is not None and saved.container.containerId is None
    assert tags[-1] == ("img-current", "lwa-demo-app:latest")


def test_h7_compensation_success_verifies_image_before_routes(
    workspace, registry, config, deployed, rt, monkeypatch
) -> None:
    runtime, order, tags = rt
    runtime.image_id.return_value = "img-current"
    _h7_instrument(monkeypatch, order, [_verify("failed"), _verify("passed")])
    with pytest.raises(HostingError, match="已恢复原版本"):
        rollback.rollback_instance(workspace, config, registry, "demo")
    # 补偿 up 之后先 verify 健康/镜像，通过后才同步路由
    assert order == ["stop", "up", "route", "verify", "down", "up", "verify", "route"]
    assert tags == [
        ("lwa-demo-app:b1", "lwa-demo-app:latest"),
        ("img-current", "lwa-demo-app:latest"),
    ]
    saved = InstanceManifest.load(workspace.app_manifest_path("demo"))
    assert saved.status == Status.RUNNING
    assert saved.container is not None and saved.container.containerId == "old-container"
