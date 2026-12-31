"""V0.11.9 代码评审 11 项缺陷回归测试。"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from local_webpage_access.config import (
    Config,
    PortPool,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from tests.scripts._helpers import make_container_manifest, make_static_manifest


def _wait_until(predicate, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _seed_build_instance(registry: Registry, iid: str) -> None:
    from local_webpage_access.logging import now_iso

    registry.upsert_instance(
        {
            "id": iid,
            "name": iid,
            "version": "1",
            "kind": "python",
            "runtime": "docker-compose",
            "serving_mode": "container",
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
    )


def _write_verified_state(ws: Workspace, plan) -> None:
    from local_webpage_access.visibility_apply import _write_state

    _write_state(
        ws,
        {
            "status": "verified",
            "stage": "verified",
            "applied_digest": plan.digest(),
            "applied_plan": plan.to_dict(),
            "block_reuse": False,
        },
    )


# ---- 评审 1：静态启用失败须撤回网关中仍生效的候选路由 -----------------------


def test_review_static_enable_failure_withdraws_candidate_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18200, end=18250)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest_path = ws.app_manifest_path(iid)
        manifest.save(manifest_path)
        reg.upsert_from_manifest(manifest)
        before_text = manifest_path.read_text(encoding="utf-8")

        calls: list[dict | None] = []

        def _fake_sync(self, *, local_static_overrides=None, **_kw):
            calls.append(local_static_overrides)
            r = Registry(ws.db_path)
            r.open()
            try:
                plan = compile_workspace_routes_from_state(
                    ws, cfg, r, local_static_overrides=local_static_overrides
                )
            finally:
                r.close()
            write_route_manifest(ws, plan)
            _write_verified_state(ws, plan)
            if local_static_overrides:
                # 模拟候选路由已在网关生效后启用失败（首轮回滚无历史交集，
                # 本地候选路由仍留在网关）。
                raise GatewayError("simulated enable failure after apply")
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", _fake_sync)
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "health_check", lambda self, port, **kw: True)

        with pytest.raises(GatewayError, match="simulated enable failure after apply"):
            _enable_static(ws, cfg, reg, iid, manifest, ws.app_public(iid))

        # 启用失败后按恢复的权威状态重新应用并核实，撤回候选路由
        assert len(calls) == 2
        assert calls[0]
        assert calls[1] in (None, {})
        gw = StaticGateway(ws, cfg)
        assert gw.has_static_route(iid) is False
        assert manifest.static is None
        assert manifest_path.read_text(encoding="utf-8") == before_text
        assert reg.allocated_ports() == []
    finally:
        reg.close()


# ---- 评审 2：manifest.save / set_static_enabled 须纳入同一回滚事务 -----------


def test_review_static_enable_registry_failure_restores_manifest_and_releases_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18300, end=18350)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest_path = ws.app_manifest_path(iid)
        manifest.save(manifest_path)
        reg.upsert_from_manifest(manifest)
        before_text = manifest_path.read_text(encoding="utf-8")

        orig_set = reg.set_static_enabled
        failed = {"done": False}

        def _flaky_set(instance_id: str, enabled: bool) -> None:
            if enabled and not failed["done"]:
                failed["done"] = True
                raise RuntimeError("registry write boom")
            orig_set(instance_id, enabled)

        monkeypatch.setattr(reg, "set_static_enabled", _flaky_set)
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "builtin")
        enable_calls: list[tuple] = []
        monkeypatch.setattr(
            StaticGateway, "enable", lambda self, *a, **k: enable_calls.append(a)
        )

        with pytest.raises(RuntimeError, match="registry write boom"):
            _enable_static(ws, cfg, reg, iid, manifest, ws.app_public(iid))

        assert failed["done"] is True
        assert enable_calls == []
        assert manifest.static is None
        assert manifest.network.hostPort is None
        assert manifest_path.read_text(encoding="utf-8") == before_text
        assert reg.allocated_ports() == []
    finally:
        reg.close()


# ---- 评审 3：别名自动重建须携带运行状态前置条件并在锁内复核 ------------------


def test_review_rebuild_expected_desired_state_checked_after_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import lifecycle
    from local_webpage_access.errors import LifecycleError

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        m = make_static_manifest(
            "demo", status=Status.RUNNING, desiredState=DesiredState.STOPPED
        )
        m.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(m)

        with pytest.raises(LifecycleError) as info:
            lifecycle.rebuild_instance(
                ws,
                Config(),
                reg,
                "demo",
                expected_desired_state="running",
            )
        assert info.value.code == "state_conflict"
        assert info.value.context.get("expected") == "running"
        assert info.value.context.get("actual") == "stopped"

        # 运行态匹配时应继续进入后续流程（用哨兵确认检查已通过）
        m.desiredState = DesiredState.RUNNING
        m.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(m)
        sentinel = RuntimeError("passed desired state check")

        def _raise_sentinel(_manifest):
            raise sentinel

        monkeypatch.setattr(
            "local_webpage_access.reconcile_circuit.clear_circuit", _raise_sentinel
        )
        with pytest.raises(RuntimeError, match="passed desired state check"):
            lifecycle.rebuild_instance(
                ws,
                Config(),
                reg,
                "demo",
                expected_desired_state="running",
            )
    finally:
        reg.close()


# ---- 评审 4：构建队列出队切 building 并同步终态操作记录 ---------------------


@pytest.mark.parametrize("outcome", ["failed", "succeeded"])
def test_review_build_queue_operation_record_transitions_and_settles(
    registry: Registry, config, outcome: str
) -> None:
    from local_webpage_access.build_queue import BuildQueue

    blocker = f"blocker-{outcome}"
    target = f"target-{outcome}"
    _seed_build_instance(registry, blocker)
    _seed_build_instance(registry, target)
    q1 = BuildQueue(config, registry, concurrency=1)
    q2 = BuildQueue(config, registry, concurrency=1)

    entered = threading.Event()
    release = threading.Event()

    def hold(_iid: str):
        entered.set()
        release.wait(5)
        return "held"

    t1 = threading.Thread(target=q1.run, args=(blocker, hold))
    t1.start()
    try:
        assert entered.wait(3)
        seen: dict = {}

        def builder(_iid: str):
            row = registry.get_instance(target)
            seen["op"] = json.loads(row["last_operation_json"])
            if outcome == "failed":
                raise RuntimeError("build boom")
            return "ok"

        result: dict = {}

        def _run():
            try:
                result["value"] = q2.run(target, builder)
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc

        t2 = threading.Thread(target=_run)
        t2.start()
        try:
            queued_ok = _wait_until(
                lambda: json.loads(
                    registry.get_instance(target)["last_operation_json"] or "{}"
                ).get("status")
                == "queued"
            )
            assert queued_ok
        finally:
            release.set()
            t1.join(5)
            t2.join(5)

        assert seen["op"]["status"] == "building"
        assert seen["op"]["source"] == "build_queue"
        assert seen["op"].get("pid") == os.getpid()
        assert "finishedAt" not in seen["op"]

        final = json.loads(registry.get_instance(target)["last_operation_json"])
        if outcome == "failed":
            assert isinstance(result.get("error"), RuntimeError)
            assert final["status"] == "failed"
            assert final["error"] == "build boom"
            assert "pid" not in final
            assert final.get("finishedAt")
            row = registry.get_instance(target)
            assert "build boom" in (row.get("last_error") or "")
        else:
            assert result.get("value") == "ok"
            assert final["status"] == "succeeded"
            assert final.get("finishedAt")
            assert "pid" not in final
    finally:
        release.set()
        t1.join(5)


# ---- 评审 5：host_container 构建完成但持锁部署中不得误回收 -------------------


def test_review_host_container_build_success_not_recovered_while_lock_held(
    tmp_path: Path,
) -> None:
    from local_webpage_access import status as status_mod
    from local_webpage_access.lifecycle import instance_lock
    from local_webpage_access.logging import now_iso

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        m = make_container_manifest(
            "app", status=Status.RUNNING, desiredState=DesiredState.RUNNING
        )
        m.save(ws.app_manifest_path("app"))
        reg.upsert_from_manifest(m)
        build_id = reg.add_build("app", status="running")
        reg.finish_build(build_id, status="success")
        op = {
            "kind": "rebuild",
            "status": "building",
            "buildId": build_id,
            "startedAt": now_iso(),
            "source": "host_container",
        }
        reg.update_last_operation("app", op)

        with instance_lock(ws, "app"):
            assert status_mod._detect_interrupted_operation_reason(ws, reg, "app", op) is None
            assert status_mod._recover_stale_last_operation(ws, reg, "app") is False
            raw = json.loads(reg.get_instance("app")["last_operation_json"])
            assert raw["status"] == "building"
            assert "finishedAt" not in raw

        # 锁释放后才视为真正中断并回收
        assert status_mod._detect_interrupted_operation_reason(ws, reg, "app", op) is not None
        assert status_mod._recover_stale_last_operation(ws, reg, "app") is True
        recovered = json.loads(reg.get_instance("app")["last_operation_json"])
        assert recovered["status"] == "failed"
        assert recovered.get("finishedAt")
        assert "构建已结束" in recovered["error"]
    finally:
        reg.close()


# ---- 评审 6：孤儿操作回收须条件更新，不得覆盖新的完成结果 ------------------


def test_review_recover_stale_last_operation_cas_preserves_new_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import status as status_mod
    from local_webpage_access.logging import now_iso

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        m = make_container_manifest(
            "app", status=Status.RUNNING, desiredState=DesiredState.RUNNING
        )
        m.save(ws.app_manifest_path("app"))
        reg.upsert_from_manifest(m)
        build_id = reg.add_build("app", status="running")
        reg.finish_build(build_id, status="success")
        reg.update_last_operation(
            "app",
            {
                "kind": "rebuild",
                "status": "building",
                "buildId": build_id,
                "startedAt": now_iso(),
                "source": "host_container",
            },
        )

        real_detect = status_mod._detect_interrupted_operation_reason

        def _racing_detect(*args, **kwargs):
            # 探测期间并发操作已完成并写入新的成功记录
            reg.update_last_operation(
                "app",
                {
                    "kind": "rebuild",
                    "status": "succeeded",
                    "startedAt": now_iso(),
                    "finishedAt": now_iso(),
                    "source": "host_container",
                },
            )
            return real_detect(*args, **kwargs)

        monkeypatch.setattr(
            status_mod, "_detect_interrupted_operation_reason", _racing_detect
        )
        assert status_mod._recover_stale_last_operation(ws, reg, "app") is False
        raw = json.loads(reg.get_instance("app")["last_operation_json"])
        assert raw["status"] == "succeeded"
        assert not any(
            e["event_type"] == "operation_recover" for e in reg.list_events("app")
        )
    finally:
        reg.close()


# ---- 评审 7：restart 部署/验证失败须记 failed 并保留失败原因 -----------------


@pytest.mark.parametrize(
    ("manifest_overrides", "expected_error"),
    [
        (
            {"status": Status.FAILED, "lastError": "必选探针失败：HTTP 未就绪"},
            "必选探针失败：HTTP 未就绪",
        ),
        (
            {
                "status": Status.RUNNING,
                "verificationSummary": {
                    "overallStatus": "failed",
                    "error": "verify probe timeout",
                },
            },
            "verify probe timeout",
        ),
    ],
)
def test_review_restart_failed_probe_records_failed_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    manifest_overrides: dict,
    expected_error: str,
) -> None:
    from local_webpage_access import lifecycle

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        seed = make_static_manifest(
            "demo", status=Status.RUNNING, desiredState=DesiredState.RUNNING
        )
        seed.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(seed)

        def _fake_restart(workspace, config, registry, instance_id, **_kw):
            params = {
                "desiredState": DesiredState.RUNNING,
                **manifest_overrides,
            }
            result = make_static_manifest(instance_id, **params)
            result.save(workspace.app_manifest_path(instance_id))
            return result

        monkeypatch.setattr(lifecycle, "_restart_instance_locked", _fake_restart)
        result = lifecycle.restart_instance(ws, Config(), reg, "demo")
        assert result.lastOperation is not None
        assert result.lastOperation["status"] == "failed"
        assert result.lastOperation.get("finishedAt")
        assert expected_error in result.lastOperation["error"]
        row = reg.get_instance("demo")
        assert json.loads(row["last_operation_json"])["status"] == "failed"
        assert expected_error in (row.get("last_error") or "")

        # 成功路径仍记 succeeded
        success_ws = Workspace(tmp_path / "ok")
        success_ws.ensure_workspace_dirs()
        success_reg = Registry(success_ws.db_path)
        success_reg.open()
        try:
            seed.save(success_ws.app_manifest_path("demo"))
            success_reg.upsert_from_manifest(seed)

            def _fake_ok(workspace, config, registry, instance_id, **_kw):
                res = make_static_manifest(
                    instance_id,
                    status=Status.RUNNING,
                    desiredState=DesiredState.RUNNING,
                )
                res.save(workspace.app_manifest_path(instance_id))
                return res

            monkeypatch.setattr(lifecycle, "_restart_instance_locked", _fake_ok)
            ok_result = lifecycle.restart_instance(success_ws, Config(), success_reg, "demo")
            assert ok_result.lastOperation["status"] == "succeeded"
        finally:
            success_reg.close()
    finally:
        reg.close()


# ---- 评审 9：has_static_route 以 apply state 核实结果为准 --------------------


def test_review_has_static_route_trusts_only_verified_apply_state(tmp_path: Path) -> None:
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state, state_path
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )
    from tests.scripts.test_audit_fixes_v0116_bugs import _seed_vis_workspace

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
    finally:
        reg.close()
    gw = StaticGateway(ws, cfg)

    # 仅 visibility-routes.json 存在、无已核实 apply state：不认可
    write_route_manifest(ws, plan)
    state_path(ws).unlink(missing_ok=True)
    assert gw.has_static_route("demo", 18010) is False

    _write_verified_state(ws, plan)
    assert gw.has_static_route("demo", 18010) is True
    assert gw.has_static_route("demo") is True

    for mutation in (
        {"status": "failed"},
        {"block_reuse": True},
        {"applied_digest": "deadbeef"},
        {"applied_plan": {"workspace_id": "ws", "routes": [{}]}},
    ):
        _write_verified_state(ws, plan)
        state = json.loads(state_path(ws).read_text(encoding="utf-8"))
        state.update(mutation)
        _write_state(ws, state)
        assert gw.has_static_route("demo", 18010) is False, mutation

    state_path(ws).unlink(missing_ok=True)
    assert gw.has_static_route("demo", 18010) is False


# ---- 评审 10：_sync_alias_port 清单读取/校验异常须降级重编译 -----------------


def test_review_sync_alias_port_degrades_on_malformed_route_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.lifecycle import _sync_alias_port
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    manifest = make_static_manifest(
        "st",
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(root="public", gateway="caddy", hostPort=18011, enabled=True),
        network=NetworkConfig(hostPort=18011),
    )
    manifest.save(ws.app_manifest_path("st"))
    bad_manifest = ws.root / "static-gateway" / "visibility-routes.json"
    bad_manifest.parent.mkdir(parents=True, exist_ok=True)
    bad_manifest.write_text('{"routes": [{}]}', encoding="utf-8")

    reload_calls = {"n": 0}
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticGateway, "has_static_route", lambda self, iid, port=None: False)
    monkeypatch.setattr(
        StaticGateway,
        "reload_all",
        lambda self: reload_calls.__setitem__("n", reload_calls["n"] + 1),
    )
    assert _sync_alias_port(ws, cfg, "st", manifest) is True
    assert reload_calls["n"] == 1


# ---- 评审 11：sync_workspace_routes 的 VisibilityPolicyError 转 GatewayError --


def test_review_adapter_sync_converts_policy_error_to_gateway_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.visibility_apply import GatewayApplyError
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RoutePlan
    from tests.scripts.test_audit_fixes_v0116_bugs import _seed_vis_workspace

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws")
    reg.close()

    monkeypatch.setattr(
        adapter_mod,
        "compile_workspace_routes_from_state",
        lambda *_a, **_k: RoutePlan(workspace_id="ws", routes=()),
    )

    def _boom_apply(self, route_plan, **_kw):
        raise GatewayApplyError(
            "核实失败",
            stage="probe",
            detail="route probe timeout",
            rolled_back=True,
            diagnostics={"attempt": 2},
        )

    monkeypatch.setattr(StaticVisibilityGateway, "_apply_with_probes", _boom_apply)
    adapter = StaticVisibilityGateway(ws, cfg)
    with pytest.raises(GatewayError) as info:
        adapter.sync_workspace_routes()
    exc = info.value
    assert exc.message == "核实失败"
    assert exc.context["stage"] == "probe"
    assert exc.context["detail"] == "route probe timeout"
    assert exc.context["rolled_back"] is True
    assert exc.context["diagnostics"] == {"attempt": 2}
    assert isinstance(exc.__cause__, GatewayApplyError)


# ---- 加固回归：安全回滚态识别、撤回失败保端口、未应用清单不误跳、token 收口 ----


def test_review_rolled_back_state_recognizes_live_route_and_keeps_port_if_withdraw_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """安全回滚态（status=rolled_back, block_reuse=False）下 applied_plan 仍在网关运行；
    若撤回候选路由失败，不得释放新分配端口。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18400, end=18450)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)

        def _fake_sync_rolled_back_then_fail(self, *, local_static_overrides=None, **_kw):
            if local_static_overrides:
                r = Registry(ws.db_path)
                r.open()
                try:
                    plan = compile_workspace_routes_from_state(
                        ws, cfg, r, local_static_overrides=local_static_overrides
                    )
                finally:
                    r.close()
                write_route_manifest(ws, plan)
                _write_state(
                    ws,
                    {
                        "status": "rolled_back",
                        "stage": "rolled_back",
                        "applied_digest": plan.digest(),
                        "applied_plan": plan.to_dict(),
                        "block_reuse": False,
                    },
                )
                raise GatewayError("initial reload failed, rolled back keeping candidate local")
            # 模拟恢复实例状态后的二次撤回同样失败
            raise GatewayError("withdraw reload also failed")

        monkeypatch.setattr(
            StaticVisibilityGateway, "sync_workspace_routes", _fake_sync_rolled_back_then_fail
        )
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")

        with pytest.raises(GatewayError, match="initial reload failed"):
            _enable_static(ws, cfg, reg, iid, manifest, ws.app_public(iid))

        gw = StaticGateway(ws, cfg)
        # rolled_back 态下该候选路由仍在 Caddy 中运行，has_static_route 须诚实返回 True
        assert gw.has_static_route(iid) is True
        # 撤回失败时绝不释放新分配的端口，避免端口登记丢失
        assert len(reg.allocated_ports()) == 1
    finally:
        reg.close()


def test_review_sync_alias_port_ignores_unapplied_route_manifest_and_degrades_on_bad_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_sync_alias_port 不应轻信仅被 refresh 改写但未应用的 visibility-routes.json，
    且在 visibility-gateway-state.json 损坏时能降级重编译。"""
    from local_webpage_access.lifecycle import _sync_alias_port
    from local_webpage_access.models import ContainerConfig, NetworkConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import state_path
    from local_webpage_access.visibility_routes import (
        RouteEntry,
        RoutePlan,
        write_route_manifest,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    manifest = make_container_manifest(
        "app",
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        container=ContainerConfig(
            projectName="lwa-app",
            composePath="docker/compose.yaml",
            dockerfilePath="docker/Dockerfile",
            image="lwa-app:latest",
            containerName="lwa-app",
            internalPort=8000,
            hostPort=18020,
            routeMode="name",
            routeHost="my-app",
        ),
        network=NetworkConfig(hostPort=18020, routeMode="name", routeHost="my-app"),
    )
    manifest.save(ws.app_manifest_path("app"))

    # 期望清单 visibility-routes.json 已有匹配代理路由，但 apply state 缺失（未应用）
    expected_plan = RoutePlan(
        workspace_id="ws",
        routes=(
            RouteEntry(
                entry_id="local-app-alias",
                workspace_id="ws",
                scope="local",
                access_mode="alias",
                address_family="ipv4",
                protocol="http",
                listen_host="127.0.0.1",
                listen_port=8080,
                instance_id="app",
                serve="proxy",
                upstream_port=18020,
                aliases=("my-app",),
            ),
        ),
    )
    write_route_manifest(ws, expected_plan)
    state_path(ws).unlink(missing_ok=True)

    reload_calls = {"n": 0}
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(
        StaticGateway,
        "reload_all",
        lambda self: reload_calls.__setitem__("n", reload_calls["n"] + 1),
    )

    assert _sync_alias_port(ws, cfg, "app", manifest) is True
    assert reload_calls["n"] == 1

    # apply state 结构损坏时同样降级触发 reload_all 而不抛异常
    state_path(ws).parent.mkdir(parents=True, exist_ok=True)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_plan": {"routes": [{}]}}),
        encoding="utf-8",
    )
    assert _sync_alias_port(ws, cfg, "app", manifest) is True
    assert reload_calls["n"] == 2

    # 只有当 apply state 已核实且含匹配路由时，才跳过多余 reload
    _write_verified_state(ws, expected_plan)
    assert _sync_alias_port(ws, cfg, "app", manifest) is False
    assert reload_calls["n"] == 2


def test_review_build_queue_stale_queued_recovered_via_build_tasks_token(
    tmp_path: Path,
) -> None:
    """即使 lastOperation 带着常驻进程存活 PID 且停在 queued，只要 build_tasks 表中
    对应 build_token 已终态，状态回收也能按 token 核对并立即收口。"""
    from local_webpage_access import status as status_mod
    from local_webpage_access.build_queue import CrossProcessBuildGate, _gate_db_path
    from local_webpage_access.logging import now_iso

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        m = make_container_manifest(
            "app", status=Status.RUNNING, desiredState=DesiredState.RUNNING
        )
        m.save(ws.app_manifest_path("app"))
        reg.upsert_from_manifest(m)

        token = "tok-stale-001"
        gate = CrossProcessBuildGate(_gate_db_path(reg), concurrency=1)
        try:
            gate.upsert_build_task(
                instance_id="app",
                build_token=token,
                status="failed",
                owner_pid=os.getpid(),
                owner_identity="self",
                replace_generation=True,
            )
        finally:
            gate.close()

        op = {
            "kind": "build",
            "status": "queued",
            "buildId": token,
            "startedAt": now_iso(),
            "source": "build_queue",
            "pid": os.getpid(),  # 模拟常驻 manager 存活 PID
        }
        reg.update_last_operation("app", op)

        reason = status_mod._detect_interrupted_operation_reason(ws, reg, "app", op)
        assert reason is not None
        assert "已结束" in reason
        assert status_mod._recover_stale_last_operation(ws, reg, "app") is True
        settled = json.loads(reg.get_instance("app")["last_operation_json"])
        assert settled["status"] == "failed"
        assert settled.get("finishedAt")
        assert "pid" not in settled
    finally:
        reg.close()


# ---- 复核残余 1（P1 / BUG-1672）：并发同步不得重新应用已撤回的候选路由 ------


def test_review_concurrent_sync_cannot_reapply_withdrawn_candidate_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双线程交错：后台 sync 在静态预写期间编译出旧计划并暂停；随后静态回滚撤回
    候选路由并释放端口；恢复后台 sync 时锁内 reload_plan 须拒绝过期计划并按最新
    权威状态生效，绝不把已撤回的候选路由重新写进 Caddyfile。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        RoutePlan,
        compile_workspace_routes_from_state,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18500, end=18550)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest_path = ws.app_manifest_path(iid)
        manifest.save(manifest_path)
        reg.upsert_from_manifest(manifest)
        before_text = manifest_path.read_text(encoding="utf-8")

        # 1. 静态实例预写启用状态
        manifest.static = StaticConfig(
            root="public", gateway="caddy", hostPort=18500, enabled=True
        )
        manifest.network = NetworkConfig(hostPort=18500)
        manifest.save(manifest_path)

        # 用内存仿真 Caddy 运行态与写盘，走真实 apply_route_plan 锁与 reload_plan 校验
        gw = StaticGateway(ws, cfg)
        runtime_state: dict = {"config": {"apps": {"http": {"servers": {}}}}}

        def _fake_apply(
            gateway_obj,
            plan: RoutePlan,
            *,
            reload_plan=None,
            target_probes=None,
            probe_runner=None,
            **kw,
        ):
            def _reloader():
                # 从已落盘主配置推演运行态（空计划对应空 servers，否则标含监听）
                main_text = gateway_obj.main_config_path().read_text(encoding="utf-8")
                if plan.routes:
                    runtime_state["config"] = {
                        "apps": {
                            "http": {
                                "servers": {
                                    "srv0": {
                                        "listen": [
                                            f"{r.listen_host}:{r.listen_port}"
                                            for r in plan.routes
                                        ],
                                        "routes": [
                                            {
                                                "handle": [
                                                    {
                                                        "handler": "file_server",
                                                        "root": r.root,
                                                    }
                                                ]
                                            }
                                            for r in plan.routes
                                        ],
                                    }
                                }
                            }
                        }
                    }
                else:
                    runtime_state["config"] = {"apps": {"http": {"servers": {}}}}
                assert main_text is not None

            return apply_mod.apply_route_plan(
                gateway_obj,
                plan,
                reload_plan=reload_plan,
                validator=lambda _p, _b: (True, ""),
                reloader=_reloader,
                runtime_config_loader=lambda: runtime_state["config"],
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )

        monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
        monkeypatch.setattr(
            apply_mod,
            "runtime_config_matches",
            lambda _actual, _plan: (True, ""),
        )
        monkeypatch.setattr(
            apply_mod,
            "_withdrawn_listeners_still_open",
            lambda *_a, **_k: [],
        )
        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)

        bg_compiled = threading.Event()
        resume_bg = threading.Event()
        orig_compile = compile_workspace_routes_from_state
        compile_calls = {"bg_paused": False}

        def _gated_compile(*args, **kwargs):
            plan = orig_compile(*args, **kwargs)
            if (
                threading.current_thread().name == "bg-sync"
                and not compile_calls["bg_paused"]
            ):
                compile_calls["bg_paused"] = True
                assert any(r.instance_id == iid for r in plan.routes)
                bg_compiled.set()
                assert resume_bg.wait(5)
            return plan

        monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state", _gated_compile)

        bg_result: dict = {}

        def _bg_worker():
            try:
                bg_result["res"] = StaticVisibilityGateway(ws, cfg).sync_workspace_routes()
            except Exception as exc:  # noqa: BLE001
                bg_result["err"] = exc

        t = threading.Thread(target=_bg_worker, name="bg-sync")
        t.start()
        try:
            # 2. 后台线程已编译出包含 demo 的旧计划并暂停
            assert bg_compiled.wait(3)
            # 3. 静态启用失败并完成回滚：恢复 manifest、撤回路由
            manifest_path.write_text(before_text, encoding="utf-8")
            StaticVisibilityGateway(ws, cfg).sync_workspace_routes()
            assert gw.has_static_route(iid) is False
        finally:
            # 4. 恢复后台同步
            resume_bg.set()
            t.join(5)

        # 无论后台线程重试为最新空计划还是因 stale_plan 被拒绝，旧候选路由都绝不得复活
        assert bg_result.get("err") is None
        assert gw.has_static_route(iid) is False
        assert reg.allocated_ports() == []
        main_caddyfile = gw.main_config_path()
        if main_caddyfile.is_file():
            assert str(ws.app_public(iid)) not in main_caddyfile.read_text(encoding="utf-8")
    finally:
        reg.close()


# ---- 复核残余 2（P1 / BUG-1673）：预写后 registry 失败与恢复失败解耦撤回 -----


def test_review_registry_failure_after_manifest_prewrite_withdraws_route_and_decouples_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """场景 A：manifest 预写后、set_static_enabled 失败前并发 reload 已加载路由，
    失败回滚须撤回该候选路由并释放新端口；
    场景 B：enable 失败且 registry 恢复失败，只要磁盘 manifest 已恢复仍须撤回路由，
    但因 registry 未恢复不得释放新端口。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
        write_route_manifest,
    )

    def _setup(sub: str, port_start: int):
        ws = Workspace(tmp_path / sub)
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        cfg = load_config(ws).model_copy(
            update={"portPool": PortPool(start=port_start, end=port_start + 30)}
        )
        reg = Registry(ws.db_path)
        reg.open()
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        return ws, cfg, reg, iid, manifest

    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")

    # 场景 A：set_static_enabled 失败前插入并发工作区 reload 加载了候选路由
    ws_a, cfg_a, reg_a, iid_a, m_a = _setup("case_a", 18600)
    try:
        def _fake_sync_a(self, *, local_static_overrides=None, **_kw):
            r = Registry(ws_a.db_path)
            r.open()
            try:
                plan = compile_workspace_routes_from_state(
                    ws_a, cfg_a, r, local_static_overrides=local_static_overrides
                )
            finally:
                r.close()
            write_route_manifest(ws_a, plan)
            _write_verified_state(ws_a, plan)
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", _fake_sync_a)

        def _set_with_concurrent_reload(instance_id: str, enabled: bool) -> None:
            if enabled:
                # 模拟其他实例此时触发了工作区 reload，将预写的 manifest 编入网关
                StaticVisibilityGateway(ws_a, cfg_a).sync_workspace_routes()
                assert StaticGateway(ws_a, cfg_a).has_static_route(iid_a) is True
                raise RuntimeError("set_static_enabled boom")

        monkeypatch.setattr(reg_a, "set_static_enabled", _set_with_concurrent_reload)
        with pytest.raises(RuntimeError, match="set_static_enabled boom"):
            _enable_static(ws_a, cfg_a, reg_a, iid_a, m_a, ws_a.app_public(iid_a))

        assert m_a.static is None
        assert StaticGateway(ws_a, cfg_a).has_static_route(iid_a) is False
        assert reg_a.allocated_ports() == []
    finally:
        reg_a.close()

    # 场景 B：enable 失败且 registry 恢复失败 → 仍撤回生效路由，但保留端口不误释放
    ws_b, cfg_b, reg_b, iid_b, m_b = _setup("case_b", 18650)
    try:
        def _fake_sync_b(self, *, local_static_overrides=None, **_kw):
            r = Registry(ws_b.db_path)
            r.open()
            try:
                plan = compile_workspace_routes_from_state(
                    ws_b, cfg_b, r, local_static_overrides=local_static_overrides
                )
            finally:
                r.close()
            write_route_manifest(ws_b, plan)
            _write_verified_state(ws_b, plan)
            if local_static_overrides:
                raise GatewayError("enable boom after apply")
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", _fake_sync_b)
        orig_set_b = reg_b.set_static_enabled

        def _fail_restore(instance_id: str, enabled: bool) -> None:
            if not enabled:
                raise RuntimeError("registry restore boom")
            orig_set_b(instance_id, enabled)

        monkeypatch.setattr(reg_b, "set_static_enabled", _fail_restore)
        with pytest.raises(GatewayError, match="enable boom after apply"):
            _enable_static(ws_b, cfg_b, reg_b, iid_b, m_b, ws_b.app_public(iid_b))

        assert m_b.static is None
        # 磁盘 manifest 已恢复，必须撤回生效路由
        assert StaticGateway(ws_b, cfg_b).has_static_route(iid_b) is False
        # 但 registry 恢复失败，不能误释放端口
        assert len(reg_b.allocated_ports()) == 1
    finally:
        reg_b.close()


# ---- 复核残余 3（P2 / BUG-1673）：后端探测失败不得泄漏新分配端口 -------------


def test_review_backend_detection_failure_does_not_leak_allocated_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full/严格模式缺少 Caddy 时 detect_backend() 抛错，不得在 registry 留下新端口。"""
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.hosting import _enable_static
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18700, end=18750)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)

        def _strict_fail(self):
            raise GatewayError("Full/严格模式禁止降级 builtin")

        monkeypatch.setattr(StaticGateway, "detect_backend", _strict_fail)
        with pytest.raises(GatewayError, match="Full/严格模式禁止降级 builtin"):
            _enable_static(ws, cfg, reg, iid, manifest, ws.app_public(iid))

        assert reg.allocated_ports() == []
    finally:
        reg.close()


# ---- 复核残余 4（P2 / BUG-1675）：构建终态与状态轮询竞态 ---------------------


@pytest.mark.parametrize("outcome", ["failed", "succeeded"])
def test_review_build_queue_terminal_race_with_status_poll_preserves_outcome(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """在 _persist_task 写入终态瞬间插入状态轮询（含持锁与无锁），不得抢先将
    操作记录改写为孤儿失败或丢失真实错误与 last_error。"""
    from local_webpage_access import status as status_mod
    from local_webpage_access.build_queue import BuildQueue
    from local_webpage_access.lifecycle import instance_lock

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    cfg = Config()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        blocker = f"blocker-{outcome}"
        target = f"target-{outcome}"
        _seed_build_instance(reg, blocker)
        _seed_build_instance(reg, target)
        q1 = BuildQueue(cfg, reg, concurrency=1)
        q2 = BuildQueue(cfg, reg, concurrency=1)

        entered = threading.Event()
        release = threading.Event()

        def hold(_iid: str):
            entered.set()
            release.wait(5)
            return "held"

        orig_persist = q2._persist_task
        polled: list[bool] = []

        def _racing_persist(task, *, status: str, **kw):
            res = orig_persist(task, status=status, **kw)
            if task.instance_id == target and status in ("failed", "success"):
                # 落盘任务终态瞬间立刻触发状态回收轮询
                polled.append(status_mod._recover_stale_last_operation(ws, reg, target))
            return res

        monkeypatch.setattr(q2, "_persist_task", _racing_persist)

        t1 = threading.Thread(target=q1.run, args=(blocker, hold))
        t1.start()
        try:
            assert entered.wait(3)

            def builder(_iid: str):
                if outcome == "failed":
                    raise RuntimeError("host build exited with code 7")
                return "ok"

            box: dict = {}

            def _run_target():
                try:
                    # 模拟真实生命周期持锁场景（failed）；succeeded 故意测无锁也须不误判
                    if outcome == "failed":
                        with instance_lock(ws, target):
                            box["val"] = q2.run(target, builder)
                    else:
                        box["val"] = q2.run(target, builder)
                except Exception as exc:  # noqa: BLE001
                    box["err"] = exc

            t2 = threading.Thread(target=_run_target)
            t2.start()
            try:
                assert _wait_until(
                    lambda: json.loads(
                        reg.get_instance(target)["last_operation_json"] or "{}"
                    ).get("status")
                    == "queued"
                )
            finally:
                release.set()
                t1.join(5)
                t2.join(5)
        finally:
            release.set()
            t1.join(5)

        assert polled == [False]
        row = reg.get_instance(target)
        final = json.loads(row["last_operation_json"])
        if outcome == "failed":
            assert isinstance(box.get("err"), RuntimeError)
            assert final["status"] == "failed"
            assert "exit" in final["error"] and "7" in final["error"]
            assert "未收尾" not in final["error"]
            assert row.get("last_error") and "7" in row["last_error"]
        else:
            assert box.get("val") == "ok"
            assert final["status"] == "succeeded"
            assert final.get("finishedAt")
    finally:
        reg.close()


# ---- 复核残余 5（P2 / BUG-1680）：静态别名同步须核对本机路由前缀变化 ---------


def test_review_sync_alias_port_detects_local_static_alias_prefix_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无代理路由时，本机静态路由的 local_alias_prefixes 从 ('old',) 变为 ('new',)
    或被清除为 () 时，_sync_alias_port 必须识别差异并触发 reload_all。"""
    from local_webpage_access.lifecycle import _sync_alias_port
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    public_dir = ws.app_public("st")
    public_dir.mkdir(parents=True, exist_ok=True)

    def _plan_with_prefix(prefixes: tuple[str, ...]) -> RoutePlan:
        return RoutePlan(
            workspace_id="ws",
            routes=(
                RouteEntry(
                    entry_id="local:st",
                    workspace_id="ws",
                    scope="local",
                    access_mode="local",
                    address_family="ipv4",
                    listen_host="127.0.0.1",
                    listen_port=18010,
                    protocol="http",
                    instance_id="st",
                    serve="static",
                    root=str(public_dir),
                    local_alias_prefixes=prefixes,
                ),
            ),
        )

    manifest = make_static_manifest(
        "st",
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            root="public",
            gateway="caddy",
            routeMode="name",
            routeHost="new",
            hostPort=18010,
            enabled=True,
        ),
        network=NetworkConfig(hostPort=18010, routeMode="name", routeHost="new"),
    )
    manifest.save(ws.app_manifest_path("st"))

    reload_calls = {"n": 0}
    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(
        StaticGateway,
        "reload_all",
        lambda self: reload_calls.__setitem__("n", reload_calls["n"] + 1),
    )

    # 已应用前缀 ('old',) ≠ 权威前缀 ('new',) → 必须 reload
    _write_verified_state(ws, _plan_with_prefix(("old",)))
    assert _sync_alias_port(ws, cfg, "st", manifest) is True
    assert reload_calls["n"] == 1

    # 已应用前缀 ('new',) == 权威前缀 ('new',) → 无需多余 reload
    _write_verified_state(ws, _plan_with_prefix(("new",)))
    assert _sync_alias_port(ws, cfg, "st", manifest) is False
    assert reload_calls["n"] == 1

    # 清除别名后：已应用仍有 ('new',) ≠ 权威 () → 必须 reload 清理旧前缀剥离规则
    manifest.static.routeMode = "port"
    manifest.static.routeHost = None
    manifest.network.routeMode = "port"
    manifest.network.routeHost = None
    assert _sync_alias_port(ws, cfg, "st", manifest) is True
    assert reload_calls["n"] == 2


# ---- 相邻问题：CLI restart 必选探针失败不得报成功并返回 0 --------------------


def test_review_cli_restart_exits_nonzero_when_mandatory_probe_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """lwa restart 遇到必选探针失败（status=FAILED / lastOperation=failed）时，
    须报错并退出码 1，不得打印「已重启实例」并返回 0。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    failed_manifest = make_container_manifest(
        "app",
        status=Status.FAILED,
        desiredState=DesiredState.RUNNING,
        lastError="必选探针失败：GET /health 返回 503",
        lastOperation={
            "kind": "restart",
            "status": "failed",
            "error": "必选探针失败：GET /health 返回 503",
            "finishedAt": "2026-12-30T18:00:00+08:00",
            "source": "restart",
        },
    )

    monkeypatch.setattr(
        "local_webpage_access.cli.lifecycle.open_workspace_registry",
        lambda: (ws, Config(), reg),
    )
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.restart_instance",
        lambda *_a, **_k: failed_manifest,
    )

    result = CliRunner().invoke(app, ["restart", "app"])
    assert result.exit_code == 1
    assert "实例重启失败" in result.output
    assert "必选探针失败" in result.output
    assert "已重启实例" not in result.output


# ---- 汇总复核 1（P1 / BUG-1689）：所有应用入口锁内复核权威状态 ---------------


def _seed_candidate_workspace(
    base: Path, sub: str, *, port_start: int
) -> tuple[Workspace, Config, Registry, str, Path, str]:
    from local_webpage_access.models import NetworkConfig, StaticConfig

    ws = Workspace(base / sub)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=port_start, end=port_start + 30)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    iid = "demo"
    ws.app_current(iid).mkdir(parents=True, exist_ok=True)
    ws.app_public(iid).mkdir(parents=True, exist_ok=True)
    (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1.0.0",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
    )
    manifest_path = ws.app_manifest_path(iid)
    manifest.save(manifest_path)
    reg.upsert_from_manifest(manifest)
    before_text = manifest_path.read_text(encoding="utf-8")

    manifest.static = StaticConfig(
        root="public", gateway="caddy", hostPort=port_start, enabled=True
    )
    manifest.network = NetworkConfig(hostPort=port_start)
    manifest.save(manifest_path)
    return ws, cfg, reg, iid, manifest_path, before_text


def _install_inmemory_route_apply(monkeypatch: pytest.MonkeyPatch) -> None:
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access import visibility_gateway_adapter as adapter_mod

    runtime_state: dict = {"config": {"apps": {"http": {"servers": {}}}}}

    def _fake_apply(
        gateway_obj,
        plan,
        *,
        reload_plan=None,
        target_probes=None,
        probe_runner=None,
        **kw,
    ):
        def _reloader():
            if plan.routes:
                runtime_state["config"] = {
                    "apps": {
                        "http": {
                            "servers": {
                                "srv0": {
                                    "listen": [
                                        f"{r.listen_host}:{r.listen_port}"
                                        for r in plan.routes
                                    ],
                                    "routes": [
                                        {
                                            "handle": [
                                                {
                                                    "handler": "file_server",
                                                    "root": r.root,
                                                }
                                            ]
                                        }
                                        for r in plan.routes
                                    ],
                                }
                            }
                        }
                    }
                }
            else:
                runtime_state["config"] = {"apps": {"http": {"servers": {}}}}
            return True, ""

        return apply_mod.apply_route_plan(
            gateway_obj,
            plan,
            reload_plan=reload_plan,
            validator=lambda _p, _b: (True, ""),
            reloader=_reloader,
            runtime_config_loader=lambda: runtime_state["config"],
            listener_verifier=lambda _p: [],
            target_probes=(),
            probe_runner=lambda _pr: True,
        )

    monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
    monkeypatch.setattr(
        apply_mod,
        "runtime_config_matches",
        lambda _actual, _plan: (True, ""),
    )
    monkeypatch.setattr(
        apply_mod,
        "_withdrawn_listeners_still_open",
        lambda *_a, **_k: [],
    )
    monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)


def test_review_bug1689_apply_visibility_cannot_resurrect_withdrawn_candidate_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply_visibility 锁外编译出含候选路由的计划后暂停；静态失败回滚撤回该路由，
    恢复后必须在锁内重编权威计划并拒绝旧摘要，不得重新写回候选站点。"""
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
    )

    ws, cfg, reg, iid, manifest_path, before_text = _seed_candidate_workspace(
        tmp_path, "apply_visibility", port_start=18500
    )
    try:
        _install_inmemory_route_apply(monkeypatch)
        bg_compiled = threading.Event()
        resume_bg = threading.Event()
        orig_compile = compile_workspace_routes_from_state
        paused = {"done": False}

        def _gated_compile(*args, **kwargs):
            plan = orig_compile(*args, **kwargs)
            if threading.current_thread().name == "bg-visibility" and not paused["done"]:
                paused["done"] = True
                assert any(r.instance_id == iid for r in plan.routes)
                bg_compiled.set()
                assert resume_bg.wait(5)
            return plan

        monkeypatch.setattr(
            adapter_mod, "compile_workspace_routes_from_state", _gated_compile
        )
        operation_plan = {
            "operation_id": "op-bug1689-visibility",
            "instance_id": iid,
            "instance_identity": "identity-demo",
            "route_version": 2,
            "target_policy": {
                "version": 1,
                "private": [],
                "httpShareScopes": [],
            },
            "target_binding": None,
            "alias": None,
        }
        bg_result: dict = {}

        def _bg_worker():
            try:
                bg_result["res"] = StaticVisibilityGateway(
                    ws, cfg
                ).apply_visibility(operation_plan)
            except Exception as exc:  # noqa: BLE001
                bg_result["err"] = exc

        t = threading.Thread(target=_bg_worker, name="bg-visibility")
        t.start()
        try:
            assert bg_compiled.wait(3)
            manifest_path.write_text(before_text, encoding="utf-8")
            StaticVisibilityGateway(ws, cfg).sync_workspace_routes()
            gw = StaticGateway(ws, cfg)
            assert gw.has_static_route(iid) is False
        finally:
            resume_bg.set()
            t.join(5)

        assert bg_result.get("err") is None
        assert bg_result.get("res", {}).get("applied") is True
        gw = StaticGateway(ws, cfg)
        assert gw.has_static_route(iid) is False
        main_caddyfile = gw.main_config_path()
        if main_caddyfile.is_file():
            assert str(ws.app_public(iid)) not in main_caddyfile.read_text(
                encoding="utf-8"
            )
    finally:
        reg.close()


def test_review_bug1689_apply_management_route_cannot_resurrect_withdrawn_candidate_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """apply_management_route 同样须在锁内重编权威计划，不得复活已撤回候选路由。"""
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        compile_workspace_routes_from_state,
    )

    ws, cfg, reg, iid, manifest_path, before_text = _seed_candidate_workspace(
        tmp_path, "apply_management", port_start=18550
    )
    try:
        _install_inmemory_route_apply(monkeypatch)
        bg_compiled = threading.Event()
        resume_bg = threading.Event()
        orig_compile = compile_workspace_routes_from_state
        paused = {"done": False}

        def _gated_compile(*args, **kwargs):
            plan = orig_compile(*args, **kwargs)
            if threading.current_thread().name == "bg-management" and not paused["done"]:
                paused["done"] = True
                assert any(r.instance_id == iid for r in plan.routes)
                bg_compiled.set()
                assert resume_bg.wait(5)
            return plan

        monkeypatch.setattr(
            adapter_mod, "compile_workspace_routes_from_state", _gated_compile
        )
        bg_result: dict = {}

        def _bg_worker():
            try:
                bg_result["res"] = StaticVisibilityGateway(
                    ws, cfg
                ).apply_management_route()
            except Exception as exc:  # noqa: BLE001
                bg_result["err"] = exc

        t = threading.Thread(target=_bg_worker, name="bg-management")
        t.start()
        try:
            assert bg_compiled.wait(3)
            manifest_path.write_text(before_text, encoding="utf-8")
            StaticVisibilityGateway(ws, cfg).sync_workspace_routes()
            gw = StaticGateway(ws, cfg)
            assert gw.has_static_route(iid) is False
        finally:
            resume_bg.set()
            t.join(5)

        assert bg_result.get("err") is None
        result = bg_result.get("res") or {}
        assert result.get("applied") is True
        assert result.get("newEntryVerified") is True
        gw = StaticGateway(ws, cfg)
        assert gw.has_static_route(iid) is False
        main_caddyfile = gw.main_config_path()
        if main_caddyfile.is_file():
            assert str(ws.app_public(iid)) not in main_caddyfile.read_text(
                encoding="utf-8"
            )
    finally:
        reg.close()


# ---- 汇总复核 2（P1 / BUG-1690）：manifest 恢复失败后须补偿撤回候选路由 -----


@pytest.mark.parametrize("compensate_fails", [False, True])
def test_review_bug1690_manifest_restore_failure_compensates_candidate_route_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compensate_fails: bool
) -> None:
    """首次 reload 失败后交集回滚保留候选 local 路由；随后 manifest 恢复
    os.replace 失败，外层 _mark_failed 恢复磁盘状态后须补偿撤回候选路由；
    若二次撤回失败则显式标记 route_withdraw_pending + block_reuse。"""
    from local_webpage_access import hosting as hosting_mod
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.scanner import DetectionResult
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import read_apply_state

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18500, end=18550)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.ensure_app_dirs(iid)
        current = ws.app_current(iid)
        (current / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        detection = DetectionResult(
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            form="static",
            confidence="high",
        )
        manifest = build_manifest_from_detection(
            instance_id=iid,
            display_name="Demo",
            detection=detection,
            workspace=ws,
        )
        manifest_path = ws.app_manifest_path(iid)
        manifest.save(manifest_path)
        reg.upsert_from_manifest(manifest)
        before_text = manifest_path.read_text(encoding="utf-8")
        prev_static_dump = (
            manifest.static.model_dump() if manifest.static is not None else None
        )

        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(
            apply_mod, "assert_workspace_gateway_owned", lambda _g: None
        )
        monkeypatch.setattr(
            apply_mod,
            "runtime_config_matches",
            lambda _actual, _plan: (True, ""),
        )
        monkeypatch.setattr(
            apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: []
        )

        calls = {"apply": 0}

        def _fake_apply(
            gateway_obj,
            plan,
            *,
            reload_plan=None,
            target_probes=None,
            probe_runner=None,
            **kw,
        ):
            calls["apply"] += 1
            call_no = calls["apply"]
            if compensate_fails and call_no >= 2:
                raise GatewayError("compensate withdraw boom")
            reload_calls = {"n": 0}

            def _reloader():
                reload_calls["n"] += 1
                if call_no == 1 and reload_calls["n"] == 1:
                    return False, "first reload boom"
                return True, ""

            return apply_mod.apply_route_plan(
                gateway_obj,
                plan,
                reload_plan=reload_plan,
                validator=lambda _p, _b: (True, ""),
                reloader=_reloader,
                runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )

        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)

        real_replace = os.replace

        def _failing_manifest_restore(src, dst):
            if Path(dst) == manifest_path and Path(src).is_file():
                if Path(src).read_text(encoding="utf-8") == before_text:
                    raise OSError("injected manifest restore failure")
            return real_replace(src, dst)

        monkeypatch.setattr(hosting_mod.os, "replace", _failing_manifest_restore)

        with pytest.raises(Exception, match="first reload boom"):
            hosting_mod.host_static(ws, cfg, reg, iid)

        gw = StaticGateway(ws, cfg)
        disk_manifest = InstanceManifest.load(manifest_path)
        assert (
            disk_manifest.static.model_dump() if disk_manifest.static is not None else None
        ) == prev_static_dump
        assert disk_manifest.status == Status.FAILED
        state = read_apply_state(ws) or {}
        if not compensate_fails:
            assert state.get("status") == "verified"
            assert state.get("block_reuse") is False
            applied_plan = state.get("applied_plan") or {}
            routes = applied_plan.get("routes") or []
            assert all(
                str(route.get("instance_id") or "") != iid for route in routes
            )
            assert gw.has_static_route(iid) is False
            assert reg.allocated_ports() == []
            main_caddyfile = gw.main_config_path()
            if main_caddyfile.is_file():
                assert str(ws.app_public(iid)) not in main_caddyfile.read_text(
                    encoding="utf-8"
                )
        else:
            assert state.get("status") == "unknown"
            assert state.get("stage") == "route_withdraw_pending"
            assert state.get("block_reuse") is True
            assert 18500 in reg.allocated_ports()
            events = reg.list_events(iid)
            assert any(e.get("event_type") == "route_withdraw_pending" for e in events)
    finally:
        reg.close()


# ---- 汇总复核 3（P2 / BUG-1691）：构建失败收尾与跨进程取消竞态 -------------


def test_review_bug1691_build_failure_settles_against_cross_process_cancel(
    tmp_path: Path,
) -> None:
    """owner 构建失败前，另一队列（无内存任务）已把行改成 cancelling；失败终态
    须允许 cancelling -> failed 并按 token 协调，取消方读到 failed 返回
    already_done，而非超时写 cancel_failed。"""
    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    cfg = Config()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "app"
        _seed_build_instance(reg, iid)
        q_owner = BuildQueue(cfg, reg, concurrency=1)
        q_cancel = BuildQueue(cfg, reg, concurrency=1)

        started = threading.Event()

        def builder(instance_id: str):
            started.set()
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                row = q_owner._gate.get_build_task(instance_id)
                if row and row.get("status") == "cancelling":
                    break
                time.sleep(0.01)
            else:
                raise AssertionError("跨进程取消未在超时前写入 cancelling")
            raise RuntimeError("builder exploded with code 9")

        owner_box: dict = {}

        def _run_owner():
            try:
                q_owner.run(iid, builder)
            except Exception as exc:  # noqa: BLE001
                owner_box["err"] = exc

        t_owner = threading.Thread(target=_run_owner)
        t_owner.start()
        assert started.wait(3)

        cancel_box: dict = {}

        def _run_cancel():
            cancel_box["res"] = q_cancel.cancel(iid, wait_timeout=2.0)

        t_cancel = threading.Thread(target=_run_cancel)
        t_cancel.start()
        t_owner.join(5)
        t_cancel.join(5)

        assert not t_owner.is_alive()
        assert not t_cancel.is_alive()
        assert isinstance(owner_box.get("err"), RuntimeError)
        assert "exploded with code 9" in str(owner_box["err"])
        row = q_owner._gate.get_build_task(iid)
        assert row is not None
        assert row["status"] == "failed"
        res = cancel_box.get("res")
        assert res is not None
        assert res.outcome == "already_done"
        assert res.previous_status == "failed"
    finally:
        reg.close()


# ---- 独立复核 1（P1 / BUG-1693）：策略应用须复核最新磁盘授权配置 -------------


def test_review_bug1693_stale_config_rejects_preview_and_adapter_lock_check(
    tmp_path: Path,
) -> None:
    """CLI/服务读取 LAN 管理配置后，另一操作把磁盘管理范围改为 local；
    旧请求必须因预览摘要/锁内配置复核失败而被拒绝，不得重新写回 LAN 管理入口。"""
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_policy import (
        ApplicationDefaultPolicy,
        InstanceVisibilityPolicy,
        ManagementPolicy,
        VisibilityBlockedError,
        WorkspaceVisibilityPolicy,
        visibility_authorization_digest,
    )
    from local_webpage_access.visibility_routes import ShareCandidateChanged
    from local_webpage_access.visibility_service import (
        apply_policy_change,
        preview_instance_policy,
    )
    from local_webpage_access.visibility_store import ensure_instance_identity

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.ensure_app_dirs(iid)
        (ws.app_public(iid)).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18500, enabled=True),
            network=NetworkConfig(hostPort=18500),
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        ensure_instance_identity(reg, iid, default_private=["lan"])

        lan_policy = WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="lan", networks=["192.168.1.0/24"]),
            lanNetworks=["192.168.1.0/24"],
            applicationDefault=ApplicationDefaultPolicy(private=[]),
        )
        save_workspace_visibility(ws, lan_policy)
        cfg_old = load_config(ws)
        gateway = StaticVisibilityGateway(ws, cfg_old)
        target = InstanceVisibilityPolicy(private=[], httpShareScopes=[])
        preview = preview_instance_policy(
            reg, iid, target, config=cfg_old, gateway=gateway
        )
        old_digest = preview["confirmation_digest"]
        old_config_digest = visibility_authorization_digest(cfg_old)

        # 另一操作把管理范围收紧为仅本机
        save_workspace_visibility(
            ws,
            lan_policy.model_copy(
                update={"management": ManagementPolicy(scope="local")}
            ),
        )

        with pytest.raises(VisibilityBlockedError) as exc:
            apply_policy_change(
                reg,
                iid,
                target,
                gateway=gateway,
                preview_digest=old_digest,
                confirmed=True,
                config=cfg_old,
            )
        assert getattr(exc.value, "code", None) == "stale_preview"

        # 即便绕过服务层，适配器锁内编译也必须拒绝旧配置摘要
        plan = {
            "operation_id": "op-stale-config",
            "instance_id": iid,
            "instance_identity": "identity-demo",
            "route_version": 1,
            "target_policy": {
                "version": 1,
                "private": [],
                "httpShareScopes": [],
            },
            "target_binding": None,
            "alias": None,
            "expected_config_digest": old_config_digest,
        }
        adapter = StaticVisibilityGateway(ws, cfg_old)
        with pytest.raises(ShareCandidateChanged, match="重新预览"):
            adapter._compile_operation_plan(plan)
    finally:
        reg.close()


# ---- 独立复核 2（P1 / BUG-1694）：回滚交集必须纳入当前权威站点状态 ---------


def test_review_bug1694_rollback_visibility_does_not_resurrect_stopped_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import compile_workspace_routes_from_state

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifests = {}
        paths = {}
        for iid, port in (("site-a", 18500), ("site-b", 18501)):
            ws.ensure_app_dirs(iid)
            ws.app_public(iid).mkdir(parents=True, exist_ok=True)
            (ws.app_public(iid) / "index.html").write_text(
                f"<h1>{iid}</h1>", encoding="utf-8"
            )
            manifest = InstanceManifest(
                id=iid,
                name=iid,
                version="1.0.0",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(
                    root="public", gateway="caddy", hostPort=port, enabled=True
                ),
                network=NetworkConfig(hostPort=port),
                status=Status.STOPPED,
                desiredState=DesiredState.STOPPED,
            )
            path = ws.app_manifest_path(iid)
            manifest.save(path)
            reg.upsert_from_manifest(manifest)
            manifests[iid] = manifest
            paths[iid] = path

        previous = compile_workspace_routes_from_state(ws, cfg, reg)
        applied = previous
        assert any(r.instance_id == "site-a" for r in applied.routes)

        # 应用 B 期间 A 被成功停止并撤回路由
        a_manifest = InstanceManifest.load(paths["site-a"])
        a_manifest.static = None
        a_manifest.network = None
        a_manifest.save(paths["site-a"])
        current = compile_workspace_routes_from_state(ws, cfg, reg)
        assert not any(r.instance_id == "site-a" for r in current.routes)

        _write_verified_state(ws, applied)
        captured: list[tuple[object, dict]] = []

        def _fake_apply(static, plan, **kwargs):
            captured.append((plan, kwargs))
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)
        adapter = StaticVisibilityGateway(ws, cfg)
        adapter._previous = {"op": previous}
        adapter._applied = {"op": applied}
        adapter._apply_errors = {}
        result = adapter.rollback_visibility({"operation_id": "op"})
        assert result["ok"] is True and result["verified"] is True
        assert len(captured) == 1
        safe_plan, kwargs = captured[0]
        assert kwargs.get("reload_plan") is not None
        assert any(r.instance_id == "site-b" for r in safe_plan.routes)
        assert not any(r.instance_id == "site-a" for r in safe_plan.routes)
    finally:
        reg.close()


# ---- 独立复核 3（P1 / BUG-1695）：双 manifest 恢复失败后禁止受保护恢复认可候选 --


def test_review_bug1695_double_manifest_restore_failure_pending_candidate_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import hosting as hosting_mod
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.importer import build_manifest_from_detection
    from local_webpage_access.scanner import DetectionResult
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import read_apply_state
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import render_plan_config

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18500, end=18550)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.ensure_app_dirs(iid)
        current = ws.app_current(iid)
        (current / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        detection = DetectionResult(
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            form="static",
            confidence="high",
        )
        manifest = build_manifest_from_detection(
            instance_id=iid,
            display_name="Demo",
            detection=detection,
            workspace=ws,
        )
        manifest_path = ws.app_manifest_path(iid)
        manifest.save(manifest_path)
        reg.upsert_from_manifest(manifest)
        before_text = manifest_path.read_text(encoding="utf-8")

        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(
            apply_mod, "assert_workspace_gateway_owned", lambda _g: None
        )
        monkeypatch.setattr(
            apply_mod, "runtime_config_matches", lambda _actual, _plan: (True, "")
        )
        monkeypatch.setattr(
            apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: []
        )
        real_apply = apply_mod.apply_route_plan

        def _fake_apply(
            gateway_obj,
            plan,
            *,
            reload_plan=None,
            target_probes=None,
            probe_runner=None,
            **kw,
        ):
            reload_calls = {"n": 0}

            def _reloader():
                reload_calls["n"] += 1
                if reload_calls["n"] == 1:
                    return False, "first reload boom"
                return True, ""

            return real_apply(
                gateway_obj,
                plan,
                reload_plan=reload_plan,
                validator=lambda _p, _b: (True, ""),
                reloader=_reloader,
                runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )

        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)

        real_replace = os.replace

        def _failing_manifest_restore(src, dst):
            if Path(dst) == manifest_path and Path(src).is_file():
                text = Path(src).read_text(encoding="utf-8")
                if text == before_text:
                    raise OSError("inner manifest restore failure")
                try:
                    status_text = str(json.loads(text).get("status") or "")
                except Exception:  # noqa: BLE001
                    status_text = ""
                if status_text == "failed":
                    raise OSError("outer manifest save failure")
            return real_replace(src, dst)

        monkeypatch.setattr(hosting_mod.os, "replace", _failing_manifest_restore)
        with pytest.raises(Exception, match="first reload boom"):
            hosting_mod.host_static(ws, cfg, reg, iid)

        state = read_apply_state(ws) or {}
        assert state.get("block_reuse") is True
        pending = state.get("pending_route_withdrawals") or []
        assert any(
            item.get("instance_id") == iid
            and item.get("host_port") == 18500
            and "previous_static_enabled" in item
            and "previous_host_port" in item
            for item in pending
            if isinstance(item, dict)
        )
        disk_manifest = InstanceManifest.load(manifest_path)
        assert disk_manifest.static is not None
        assert disk_manifest.static.enabled is True
        assert disk_manifest.static.hostPort == 18500

        captured: dict = {}

        def _fake_recover(gateway_obj, target, **kwargs):
            captured["target"] = target
            return {
                "ok": True,
                "status": "verified",
                "digest": target.digest(),
            }

        monkeypatch.setattr(adapter_mod, "recover_blocked_plan", _fake_recover)
        result = StaticVisibilityGateway(
            ws, cfg
        ).recover_blocked_routes(confirmed_by="reviewer", reason="check pending")
        assert result["recovered"] is True
        target = captured["target"]
        assert not any(r.instance_id == iid for r in target.routes)
        assert str(ws.app_public(iid)) not in render_plan_config(target)
        # 实例状态尚未恢复，待撤回记录保持，后续编译仍不会认可候选站点
        state_after = read_apply_state(ws) or {}
        assert any(
            item.get("instance_id") == iid
            for item in (state_after.get("pending_route_withdrawals") or [])
            if isinstance(item, dict)
        )
    finally:
        reg.close()


# ---- 独立复核 4（P2 / BUG-1696）：阻断期间禁止改写待撤回端口登记 -------------


def test_review_bug1696_blocked_retry_preserves_pending_port_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import hosting as hosting_mod
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.ensure_app_dirs(iid)
        (ws.app_current(iid) / "index.html").write_text(
            "<h1>demo</h1>", encoding="utf-8"
        )
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        manifest = InstanceManifest(
            id=iid,
            name=iid,
            version="1.0.0",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18000, enabled=True),
            network=NetworkConfig(hostPort=18000),
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
        )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        reg.allocate_port(iid, 18000)
        _write_state(
            ws,
            {
                "status": "unknown",
                "stage": "route_withdraw_pending",
                "block_reuse": True,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18000,
                        "root": str(ws.app_public(iid)),
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
                "pending_instance_id": iid,
                "pending_host_port": 18000,
            },
        )
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        with pytest.raises(GatewayError, match="阻断|待撤回"):
            hosting_mod.host_static(ws, cfg, reg, iid)
        assert reg.port_owner(18000) == iid
        assert set(reg.allocated_ports()) == {18000}
        static_row = reg.get_static_site(iid)
        assert static_row is not None and static_row.get("host_port") == 18000
    finally:
        reg.close()


# ---- 独立复核 5（P2 / BUG-1697）：跨进程取消等待全程绑定原 build token ----


def test_review_bug1697_cancel_wait_never_corrupts_new_generation_or_ignores_terminal(
    tmp_path: Path,
) -> None:
    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        q = BuildQueue(Config(), reg, concurrency=1)
        gate = q._gate
        gate.upsert_build_task(
            instance_id="app",
            build_token="tok-old",
            status="building",
            owner_pid=os.getpid(),
            owner_identity="old-owner",
            replace_generation=True,
        )
        result_box: dict = {}

        def _wait_old():
            result_box["res"] = q._wait_persisted_cancel(
                "app",
                build_token="tok-old",
                previous_status="building",
                wait_timeout=0.4,
            )

        t = threading.Thread(target=_wait_old)
        t.start()
        time.sleep(0.05)
        gate.upsert_build_task(
            instance_id="app",
            build_token="tok-new",
            status="cancelling",
            owner_pid=os.getpid(),
            owner_identity="new-owner",
            replace_generation=True,
        )
        t.join(3)
        assert not t.is_alive()
        old_result = result_box.get("res")
        assert old_result is not None
        assert old_result.outcome == "already_done"
        row_new = gate.get_build_task("app")
        assert row_new is not None
        assert row_new["build_token"] == "tok-new"
        assert row_new["status"] == "cancelling"

        # 同代在等待截止前已经 failed：超时前最后复核应返回 already_done
        gate.upsert_build_task(
            instance_id="app",
            build_token="tok-same",
            status="cancelling",
            owner_pid=os.getpid(),
            owner_identity="same-owner",
            replace_generation=True,
        )
        assert gate.update_build_task(
            "app", build_token="tok-same", status="failed"
        )
        result = q._wait_persisted_cancel(
            "app",
            build_token="tok-same",
            previous_status="cancelling",
            wait_timeout=0.0,
        )
        assert result.outcome == "already_done"
        assert result.previous_status == "failed"
        row_same = gate.get_build_task("app")
        assert row_same is not None and row_same["status"] == "failed"
    finally:
        reg.close()


# ---- 独立复核 6（P2 / BUG-1698）：失败终态瞬态写失败须有界重试 --------------


def test_review_bug1698_failed_terminal_transient_sqlite_failure_retries_to_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q = BuildQueue(Config(), reg, concurrency=1)
        original_upsert = q._gate.upsert_build_task
        state = {"failed_once": False}

        def _flaky_upsert(**kwargs):
            if kwargs.get("status") == "failed" and not state["failed_once"]:
                state["failed_once"] = True
                raise sqlite3.OperationalError("database is locked")
            return original_upsert(**kwargs)

        monkeypatch.setattr(q._gate, "upsert_build_task", _flaky_upsert)

        def builder(_iid: str):
            raise RuntimeError("build exited with code 7")

        with pytest.raises(RuntimeError, match="code 7"):
            q.run("app", builder)
        assert state["failed_once"] is True
        row = q._gate.get_build_task("app")
        assert row is not None
        assert row["status"] == "failed"
        assert q._gate.active_slots() == 0
    finally:
        reg.close()


# ---- BUG-1695 加固：反代路由待撤回过滤 + 受保护恢复锁内 stale_plan 保留阻断 ---


def test_review_bug1695_pending_withdrawal_filters_proxy_and_keeps_block_reuse_on_stale(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1) 残留预写 manifest 编出的 proxy 路由（upstream_port 命中待撤回端口）须同步过滤；
    2) 受保护恢复经 reload_plan 在锁内检测到 stale_plan 时，绝不得提前清除 block_reuse。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        _write_state,
        read_apply_state,
        recover_blocked_plan,
    )
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)

    # 1) 验证 proxy 路由（upstream_port=18000, listen_port=8443）与 static 路由均命中待撤回过滤
    entry = {
        "instance_id": "demo",
        "host_port": 18000,
        "previous_static_enabled": False,
        "previous_host_port": None,
    }
    static_route = RouteEntry(
        entry_id="local:demo",
        workspace_id="ws",
        scope="local",
        access_mode="local",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=18000,
        protocol="http",
        instance_id="demo",
        serve="static",
        root=str(ws.app_public("demo")),
    )
    lan_proxy_route = RouteEntry(
        entry_id="lan:demo",
        workspace_id="ws",
        scope="lan",
        access_mode="lan",
        address_family="ipv4",
        listen_host="192.168.1.10",
        listen_port=8443,
        protocol="https",
        upstream_port=18000,
        instance_id="demo",
        serve="proxy",
        aliases=("demo",),
    )
    other_proxy_route = RouteEntry(
        entry_id="lan:other",
        workspace_id="ws",
        scope="lan",
        access_mode="lan",
        address_family="ipv4",
        listen_host="192.168.1.10",
        listen_port=8443,
        protocol="https",
        upstream_port=18001,
        instance_id="other",
        serve="proxy",
        aliases=("other",),
    )
    assert StaticVisibilityGateway._route_matches_pending_withdrawal(static_route, entry) is True
    assert StaticVisibilityGateway._route_matches_pending_withdrawal(lan_proxy_route, entry) is True
    assert StaticVisibilityGateway._route_matches_pending_withdrawal(other_proxy_route, entry) is False

    # 2) 受保护恢复触发 stale_plan 时不得提前清掉 block_reuse
    old_plan = RoutePlan(workspace_id="ws", routes=(static_route,))
    new_plan = RoutePlan(workspace_id="ws", routes=(other_proxy_route,))
    _write_state(
        ws,
        {
            "status": "unknown",
            "stage": "route_withdraw_pending",
            "block_reuse": True,
            "applied_digest": old_plan.digest(),
            "applied_plan": old_plan.to_dict(),
            "pending_route_withdrawals": [entry],
        },
    )
    monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
    gw = StaticGateway(ws, cfg)
    with pytest.raises(GatewayApplyError) as info:
        recover_blocked_plan(
            gw,
            old_plan,
            confirmed_by="admin",
            reason="manual recovery",
            reload_plan=lambda: new_plan,
            runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
        )
    assert info.value.stage == "stale_plan"
    after = read_apply_state(ws) or {}
    assert after.get("block_reuse") is True
    assert after.get("status") == "unknown"


# ---- BUG-1698 加固：终态重试耗尽跨进程取消自愈 + cancelled 瞬态重试 ----------


def test_review_bug1698_exhausted_failed_reconciles_on_cancel_and_cancelled_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1) 失败终态持久化耗尽导致 build_tasks 滞留 building，但 lastOperation 已按同
    build_token 收口为 failed 时，跨进程 cancel 须自动修复任务行并返回 already_done；
    2) BuildCancelled 终态持久化遇一次 SQLite 锁失败时，须重试成功落盘为 cancelled。"""
    import sqlite3

    from local_webpage_access.build_queue import BuildQueue, _operation_record
    from local_webpage_access.errors import BuildCancelled, LifecycleError

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 1) 模拟终态持久化耗尽：build_tasks 仍为 building，但 lastOperation 已收口 failed
        _seed_build_instance(reg, "app-exhausted")
        q_cancel = BuildQueue(Config(), reg, concurrency=1)
        token = "tok-exhausted-01"
        q_cancel._gate.upsert_build_task(
            instance_id="app-exhausted",
            build_token=token,
            status="building",
            owner_pid=os.getpid(),
            owner_identity="self",
            replace_generation=True,
        )
        from local_webpage_access.build_queue import BuildTask

        fake_task = BuildTask(instance_id="app-exhausted", build_token=token, queued_at=time.time())
        reg.update_last_operation(
            "app-exhausted",
            _operation_record(fake_task, status="failed", error="host build exit 7"),
        )
        cancel_res = q_cancel.cancel("app-exhausted", wait_timeout=0.3)
        assert cancel_res.outcome == "already_done"
        assert cancel_res.previous_status == "failed"
        repaired_row = q_cancel._gate.get_build_task("app-exhausted")
        assert repaired_row is not None
        assert repaired_row["status"] == "failed"

        # 2) BuildCancelled 终态遇一次 SQLite 瞬态锁失败，经重试最终落盘为 cancelled
        _seed_build_instance(reg, "app-cancel-retry")
        q_run = BuildQueue(Config(), reg, concurrency=1)
        orig_upsert = q_run._gate.upsert_build_task
        state = {"failed_once": False}

        def _flaky_cancel_upsert(**kwargs):
            if kwargs.get("status") == "cancelled" and not state["failed_once"]:
                state["failed_once"] = True
                raise sqlite3.OperationalError("database is locked")
            return orig_upsert(**kwargs)

        monkeypatch.setattr(q_run._gate, "upsert_build_task", _flaky_cancel_upsert)

        def _cancelled_builder(_iid: str):
            raise BuildCancelled("user cancelled")

        with pytest.raises(LifecycleError, match="已取消"):
            q_run.run("app-cancel-retry", _cancelled_builder)
        assert state["failed_once"] is True
        row = q_run._gate.get_build_task("app-cancel-retry")
        assert row is not None
        assert row["status"] == "cancelled"
    finally:
        reg.close()


# ---- BUG-1699 & BUG-1700：网络刷新过滤待撤回候选 + 锁内复核防复活已停站点 ----


def test_review_bug1699_network_refresh_filters_pending_withdrawal_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双重恢复失败并完成受保护恢复后，网络刷新 sync_visibility_model_routes
    必须统一过滤 pending_route_withdrawals，绝不重新应用失败站点。"""
    from local_webpage_access import access as access_mod
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18800, end=18850)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        # 残留预写 manifest（enabled=True）+ 受保护恢复后状态为 verified 但 pending 仍在
        m = make_static_manifest(
            iid,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18800, enabled=True),
            network=NetworkConfig(hostPort=18800),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)
        empty_plan = RoutePlan(workspace_id=reg.get_or_create_workspace_id(), routes=())
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "applied_digest": empty_plan.digest(),
                "applied_plan": empty_plan.to_dict(),
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18800,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
        applied_plans: list[RoutePlan] = []

        def _fake_apply(gw_obj, plan: RoutePlan, *, reload_plan=None, **_kw):
            if reload_plan is not None:
                latest = reload_plan()
                assert latest.digest() == plan.digest()
            applied_plans.append(plan)
            return {"ok": True, "status": "verified", "digest": plan.digest()}

        monkeypatch.setattr(apply_mod, "apply_route_plan", _fake_apply)
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [])
        reloaded, err = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert err is None
        # 过滤后与当前空已应用计划摘要一致，既不触发误重载也不包含 demo
        assert reloaded is False
        assert applied_plans == []
        assert StaticGateway(ws, cfg).has_static_route(iid) is False
    finally:
        reg.close()


def test_review_bug1700_network_refresh_cannot_resurrect_concurrently_stopped_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双线程交错：网络刷新编译完成后暂停，另一线程停止实例撤下路由；
    恢复网络刷新时锁内 reload_plan 须拒绝旧计划并按最新权威状态收敛，不复活已停站点。"""
    import contextlib

    from local_webpage_access import access as access_mod
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access import visibility_routes as routes_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        m = make_static_manifest(
            iid,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18810, enabled=True),
            network=NetworkConfig(hostPort=18810),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)

        gw = StaticGateway(ws, cfg)
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
        monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
        monkeypatch.setattr(
            apply_mod, "runtime_config_matches", lambda _a, _p: (True, "")
        )
        monkeypatch.setattr(
            apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: []
        )

        compiled_ev = threading.Event()
        resume_ev = threading.Event()
        orig_apply = apply_mod.apply_route_plan
        paused_once = {"done": False}

        def _gated_apply(gateway_obj, plan: RoutePlan, **kw):
            if not paused_once["done"]:
                paused_once["done"] = True
                assert any(r.instance_id == iid for r in plan.routes)
                compiled_ev.set()
                assert resume_ev.wait(5)
            return orig_apply(
                gateway_obj,
                plan,
                reload_plan=kw.get("reload_plan"),
                validator=lambda _p, _b: (True, ""),
                reloader=lambda: (True, ""),
                runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )

        monkeypatch.setattr(apply_mod, "apply_route_plan", _gated_apply)
        # 避免 visibility_operation_lock 阻塞同进程线程模拟：模拟锁外并发停止
        monkeypatch.setattr(
            "local_webpage_access.visibility_service.visibility_operation_lock",
            lambda _w: contextlib.nullcontext(),
        )
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [])

        out: dict = {}

        def _worker():
            r2 = Registry(ws.db_path)
            r2.open()
            try:
                out["res"] = access_mod.sync_visibility_model_routes(ws, cfg, r2)
            finally:
                r2.close()

        t = threading.Thread(target=_worker)
        t.start()
        try:
            assert compiled_ev.wait(3)
            # 另一线程将 demo 停止并落盘
            m.static.enabled = False
            m.status = Status.STOPPED
            m.desiredState = DesiredState.STOPPED
            m.save(ws.app_manifest_path(iid))
            reg.set_static_enabled(iid, False)
        finally:
            resume_ev.set()
            t.join(5)

        assert gw.has_static_route(iid) is False
        main_cfg = gw.main_config_path()
        if main_cfg.is_file():
            assert str(ws.app_public(iid)) not in main_cfg.read_text(encoding="utf-8")
        assert routes_mod.load_route_manifest(ws) is not None
    finally:
        reg.close()


# ---- BUG-1701：Caddy 冷启动重读磁盘配置并过滤待撤回候选 ----------------------


def test_review_bug1701_caddy_cold_start_uses_disk_config_and_filters_pending(
    tmp_path: Path,
) -> None:
    """持有旧 LAN 管理配置的 StaticGateway 在磁盘收紧为 local 且存在待撤回候选时，
    冷启动 _compile_visibility_plan 须重读磁盘配置并剔除待撤回候选站点。"""
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    disk_cfg = load_config(ws)
    # 模拟旧内存对象仍带有 LAN 管理范围 + gatewayTls=internal
    stale_cfg = disk_cfg.model_copy(
        update={
            "gatewayTls": "internal",
            "visibility": disk_cfg.visibility.model_copy(
                update={
                    "management": disk_cfg.visibility.management.model_copy(
                        update={"scope": "lan", "networks": ["192.168.1.0/24"]}
                    )
                }
            ),
        }
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        m = make_static_manifest(
            iid,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18820, enabled=True),
            network=NetworkConfig(hostPort=18820),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18820,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )

        gw = StaticGateway(ws, stale_cfg)
        plan = gw._compile_visibility_plan()
        assert gw.config.visibility.management.scope == "local"
        assert not any(r.scope == "management" for r in plan.routes)
        assert not any(r.instance_id == iid for r in plan.routes)
        rendered = gw._render_visibility_config(plan)
        assert str(ws.app_public(iid)) not in rendered
    finally:
        reg.close()


# ---- BUG-1702：单次 manifest 读取异常不得清除待撤回保护 ----------------------


def test_review_bug1702_transient_manifest_read_error_preserves_pending_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """注入一次 manifest 读取 OSError 导致编译暂时缺项，过滤函数严格只读不得清除
    pending_route_withdrawals，下一次正常编译仍必须过滤该候选站点。"""
    from local_webpage_access.models import InstanceManifest as IM
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.visibility_apply import _write_state, read_apply_state
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        m = make_static_manifest(
            iid,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18830, enabled=True),
            network=NetworkConfig(hostPort=18830),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18830,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )
        orig_load = IM.load
        fail_once = {"done": False}
        target_manifest_path = ws.app_manifest_path(iid)

        def _flaky_load(cls, path):
            if not fail_once["done"] and Path(path) == target_manifest_path:
                fail_once["done"] = True
                raise OSError("transient read error")
            return orig_load(path)

        monkeypatch.setattr(IM, "load", classmethod(_flaky_load))
        adapter = StaticVisibilityGateway(ws, cfg)

        # 第 1 次编译遇 OSError 跳过 demo：pending_route_withdrawals 必须完好保留
        plan1 = adapter._compile_latest_workspace()
        assert fail_once["done"] is True
        assert not any(r.instance_id == iid for r in plan1.routes)
        st = read_apply_state(ws) or {}
        assert len(st.get("pending_route_withdrawals") or []) == 1

        # 第 2 次编译读取恢复正常：demo 仍被 pending 过滤掉，不得复活
        plan2 = adapter._compile_latest_workspace()
        assert not any(r.instance_id == iid for r in plan2.routes)
    finally:
        reg.close()


# ---- BUG-1703：并发网关同步不得覆盖刚写入的阻断与待撤回记录 ------------------


def test_review_bug1703_concurrent_sync_cannot_overwrite_pending_block_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_mark_route_withdraw_pending 与 apply_route_plan 共用同一网关锁；
    先写阻断后并发同步须被 blocked 拒绝，先同步完成再写阻断须保留阻断与 pending。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.hosting import _mark_route_withdraw_pending
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        read_apply_state,
    )
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        gw = StaticGateway(ws, cfg)
        plan = RoutePlan(workspace_id=reg.get_or_create_workspace_id(), routes=())
        monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
        monkeypatch.setattr(apply_mod, "runtime_config_matches", lambda _a, _p: (True, ""))
        monkeypatch.setattr(apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: [])

        entered_reloader = threading.Event()
        release_reloader = threading.Event()
        mark_finished = threading.Event()

        def _slow_reloader():
            entered_reloader.set()
            assert release_reloader.wait(5)
            return True, ""

        def _mark_worker():
            assert entered_reloader.wait(3)
            # 此时 apply_route_plan 正持有网关锁：_mark_route_withdraw_pending 必须
            # 等到锁释放后再叠加写盘，绝不被 apply_route_plan 末尾的 verified 覆盖。
            _mark_route_withdraw_pending(
                ws,
                reg,
                "demo",
                "double manifest restore failed",
                pending_details={
                    "instance_id": "demo",
                    "host_port": 18840,
                    "previous_static_enabled": False,
                    "previous_host_port": None,
                },
            )
            mark_finished.set()

        t = threading.Thread(target=_mark_worker)
        t.start()
        try:
            def _release_soon():
                assert entered_reloader.wait(3)
                time.sleep(0.08)
                # 确认在锁释放前 mark_worker 尚未越过锁覆盖写盘
                assert not mark_finished.is_set()
                release_reloader.set()

            t_rel = threading.Thread(target=_release_soon)
            t_rel.start()
            apply_mod.apply_route_plan(
                gw,
                plan,
                validator=lambda _p, _b: (True, ""),
                reloader=_slow_reloader,
                runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )
            t_rel.join(5)
        finally:
            release_reloader.set()
            t.join(5)

        assert mark_finished.is_set()
        final_state = read_apply_state(ws) or {}
        assert final_state.get("status") == "unknown"
        assert final_state.get("block_reuse") is True
        assert len(final_state.get("pending_route_withdrawals") or []) == 1

        # 随后再次并发同步必须被 block_reuse 拒绝
        with pytest.raises(GatewayApplyError) as info:
            apply_mod.apply_route_plan(
                gw,
                plan,
                validator=lambda _p, _b: (True, ""),
                reloader=lambda: (True, ""),
                runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
                listener_verifier=lambda _p: [],
                target_probes=(),
                probe_runner=lambda _pr: True,
            )
        assert info.value.stage == "blocked"
    finally:
        reg.close()


# ---- BUG-1704：策略回滚不得删除另一实例并发刚启动的静态路由 ------------------


def test_review_bug1704_rollback_visibility_preserves_concurrently_started_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """other 增加 LAN 授权后核实失败触发回滚；期间并发刚启动的 demo 必须保留，
    仅撤销 other 新增的 LAN 路由。"""
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        for iid, port in (("other", 18851), ("demo", 18852)):
            ws.app_current(iid).mkdir(parents=True, exist_ok=True)
            ws.app_public(iid).mkdir(parents=True, exist_ok=True)
            (ws.app_public(iid) / "index.html").write_text(f"<h1>{iid}</h1>", encoding="utf-8")
            m = make_static_manifest(
                iid,
                status=Status.RUNNING,
                desiredState=DesiredState.RUNNING,
                static=StaticConfig(root="public", gateway="caddy", hostPort=port, enabled=True),
                network=NetworkConfig(hostPort=port),
            )
            m.save(ws.app_manifest_path(iid))
            reg.upsert_from_manifest(m)

        other_local = RouteEntry(
            entry_id="local:other",
            workspace_id="ws",
            scope="local",
            access_mode="local",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=18851,
            protocol="http",
            instance_id="other",
            serve="static",
            root=str(ws.app_public("other")),
        )
        other_lan = RouteEntry(
            entry_id="lan:other",
            workspace_id="ws",
            scope="private",
            access_mode="lan",
            address_family="ipv4",
            listen_host="192.168.1.10",
            listen_port=8443,
            protocol="https",
            upstream_port=18851,
            instance_id="other",
            serve="proxy",
            aliases=("other",),
        )
        demo_local = RouteEntry(
            entry_id="local:demo",
            workspace_id="ws",
            scope="local",
            access_mode="local",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=18852,
            protocol="http",
            instance_id="demo",
            serve="static",
            root=str(ws.app_public("demo")),
        )
        prev_plan = RoutePlan(workspace_id="ws", routes=(other_local,))
        applied_plan = RoutePlan(workspace_id="ws", routes=(other_local, other_lan))
        # 当前权威清单包含并发刚启动的 demo
        current_plan = RoutePlan(workspace_id="ws", routes=(other_local, demo_local))

        adapter = StaticVisibilityGateway(ws, cfg)
        adapter._previous["op-other"] = prev_plan
        adapter._applied["op-other"] = applied_plan
        monkeypatch.setattr(adapter, "_compile_latest_workspace", lambda **_kw: current_plan)
        captured: dict = {}

        def _fake_apply(_gw, safe_plan: RoutePlan, *, reload_plan=None, **_kw):
            if reload_plan is not None:
                assert reload_plan().digest() == safe_plan.digest()
            captured["plan"] = safe_plan
            return {"ok": True, "status": "verified", "digest": safe_plan.digest()}

        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)
        res = adapter.rollback_visibility({"operation_id": "op-other", "instance_id": "other"})
        assert res["ok"] is True
        ids = {(r.instance_id, r.scope) for r in captured["plan"].routes}
        assert ("other", "local") in ids
        assert ("other", "private") not in ids
        assert ("demo", "local") in ids
    finally:
        reg.close()


# ---- BUG-1705：受保护恢复不得把未应用的取证清单当作历史基线 ------------------


def test_review_bug1705_recover_blocked_routes_rejects_unapplied_manifest_baseline(
    tmp_path: Path,
) -> None:
    """首次应用与回滚均失败、applied_plan 与 applied_digest 为空时，即使磁盘存在
    取证清单 visibility-routes.json，受保护恢复也必须报 recovery_no_baseline。"""
    from local_webpage_access.visibility_apply import GatewayApplyError, _write_state
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import (
        RouteEntry,
        RoutePlan,
        write_route_manifest,
    )

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        unapplied = RoutePlan(
            workspace_id=reg.get_or_create_workspace_id(),
            routes=(
                RouteEntry(
                    entry_id="local:demo",
                    workspace_id=reg.get_or_create_workspace_id(),
                    scope="local",
                    access_mode="local",
                    address_family="ipv4",
                    listen_host="127.0.0.1",
                    listen_port=18860,
                    protocol="http",
                    instance_id="demo",
                    serve="static",
                    root=str(ws.app_public("demo")),
                ),
            ),
        )
        write_route_manifest(ws, unapplied)
        _write_state(
            ws,
            {
                "status": "unknown",
                "stage": "rollback_failed",
                "block_reuse": True,
                "applied_plan": None,
                "applied_digest": None,
            },
        )
        adapter = StaticVisibilityGateway(ws, cfg)
        assert adapter._safe_previous_plan() is None
        with pytest.raises(GatewayApplyError) as info:
            adapter.recover_blocked_routes(confirmed_by="admin", reason="retry")
        assert info.value.stage == "recovery_no_baseline"
    finally:
        reg.close()


# ---- BUG-1706：受保护恢复写备份失败不得提前解除 block_reuse ------------------


def test_review_bug1706_recover_backup_write_failure_keeps_block_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受保护恢复在写 Caddyfile.prev 失败后，block_reuse 必须保持 True，
    允许排障后再次发起受保护恢复而非报 not_blocked。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import (
        _write_state,
        read_apply_state,
        recover_blocked_plan,
    )
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    gw = StaticGateway(ws, cfg)
    gw.main_config_path().parent.mkdir(parents=True, exist_ok=True)
    gw.main_config_path().write_text("# old caddyfile\n", encoding="utf-8")
    plan = RoutePlan(workspace_id="ws", routes=())
    _write_state(
        ws,
        {
            "status": "unknown",
            "stage": "rollback_failed",
            "block_reuse": True,
            "applied_digest": plan.digest(),
            "applied_plan": plan.to_dict(),
        },
    )
    monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
    monkeypatch.setattr(apply_mod, "runtime_config_matches", lambda _a, _p: (True, ""))
    monkeypatch.setattr(apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: [])

    orig_atomic = apply_mod._atomic_write
    fail_backup = {"once": True}

    def _flaky_atomic(path: Path, text: str) -> None:
        if fail_backup["once"] and str(path).endswith(".prev"):
            fail_backup["once"] = False
            raise OSError("disk full on backup")
        orig_atomic(path, text)

    monkeypatch.setattr(apply_mod, "_atomic_write", _flaky_atomic)

    with pytest.raises(OSError, match="disk full on backup"):
        recover_blocked_plan(
            gw,
            plan,
            confirmed_by="admin",
            reason="first try",
            validator=lambda _p, _b: (True, ""),
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
            listener_verifier=lambda _p: [],
            target_probes=(),
            probe_runner=lambda _pr: True,
        )

    mid = read_apply_state(ws) or {}
    assert mid.get("block_reuse") is True
    assert mid.get("status") == "unknown"

    # 故障消除后再次发起受保护恢复应顺利成功并解除阻断
    res = recover_blocked_plan(
        gw,
        plan,
        confirmed_by="admin",
        reason="second try",
        validator=lambda _p, _b: (True, ""),
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
        listener_verifier=lambda _p: [],
        target_probes=(),
        probe_runner=lambda _pr: True,
    )
    assert res["ok"] is True
    after = read_apply_state(ws) or {}
    assert after.get("block_reuse") is False
    assert after.get("status") == "verified"
    assert after.get("recovery_confirmed_by") == "admin"


# ---- BUG-1707：旧属主退出时旧取消请求不得覆盖新一代成功操作 ------------------


def test_review_bug1707_dead_owner_cancel_never_overwrites_new_generation_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """旧构建属主已退出，在旧取消请求准备写 cancelled 前新一代任务已 success；
    旧取消请求必须检测到条件更新失败并保留新一代 succeeded 操作记录。"""
    from local_webpage_access import build_queue as bq_mod
    from local_webpage_access.build_queue import BuildQueue, BuildTask, _operation_record

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q = BuildQueue(Config(), reg, concurrency=1)
        old_token = "tok-old-dead"
        new_token = "tok-new-ok"
        q._gate.upsert_build_task(
            instance_id="app",
            build_token=old_token,
            status="building",
            owner_pid=999999,
            owner_identity="dead-owner",
            replace_generation=True,
        )
        monkeypatch.setattr(bq_mod, "_pid_alive", lambda _pid: False)
        orig_signal = q._signal_persisted_worker

        def _replace_during_signal(row):
            # 在旧取消请求进入死 owner 回收前，新一代构建已取代并成功落盘
            q._gate.upsert_build_task(
                instance_id="app",
                build_token=new_token,
                status="success",
                owner_pid=os.getpid(),
                owner_identity="new-owner",
                replace_generation=True,
            )
            new_task = BuildTask(instance_id="app", build_token=new_token, queued_at=time.time())
            reg.update_last_operation(
                "app", _operation_record(new_task, status="succeeded")
            )
            return orig_signal(row)

        monkeypatch.setattr(q, "_signal_persisted_worker", _replace_during_signal)
        res = q.cancel("app", wait_timeout=0.3)
        assert res.outcome == "already_done"
        op = json.loads(reg.get_instance("app")["last_operation_json"])
        assert op["status"] == "succeeded"
        assert op["buildId"] == new_token
        row = q._gate.get_build_task("app")
        assert row["build_token"] == new_token
        assert row["status"] == "success"
    finally:
        reg.close()


# ---- BUG-1708：跨进程取消不得误信未提交的 succeeded --------------------------


def test_review_bug1708_cross_process_cancel_never_returns_success_on_cancelling(
    tmp_path: Path,
) -> None:
    """跨进程取消已把任务推进到 cancelling 时，owner 不预写 succeeded；
    且即使存在残留的 succeeded 操作记录，只要槽位未释放或 cancelling->success 被
    状态机拒绝，取消端绝不伪报 already_done/success。"""
    from local_webpage_access.build_queue import BuildQueue, BuildTask, _operation_record

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q = BuildQueue(Config(), reg, concurrency=1)
        token = "tok-cancelling-01"
        q._gate.upsert_build_task(
            instance_id="app",
            build_token=token,
            status="cancelling",
            owner_pid=os.getpid(),
            owner_identity="self",
            replace_generation=True,
        )
        fake_task = BuildTask(instance_id="app", build_token=token, queued_at=time.time())
        reg.update_last_operation(
            "app", _operation_record(fake_task, status="succeeded")
        )
        # 1) 持有活跃构建槽时：绝不截胡自愈
        slot = q._gate.acquire("app", 0.0)
        assert slot is not None
        try:
            assert (
                q._reconcile_terminal_from_operation(
                    "app", build_token=token, previous_status="building"
                )
                is None
            )
        finally:
            q._gate.release(slot)
        # 2) 槽位释放后：cancelling -> success 被状态机拒绝，仍不得返回 already_done/success
        assert (
            q._reconcile_terminal_from_operation(
                "app", build_token=token, previous_status="building"
            )
            is None
        )
        row = q._gate.get_build_task("app")
        assert row["status"] == "cancelling"
    finally:
        reg.close()


# ---- BUG-1709：直接获槽带同 token 操作记录 + 读写双锁失败重试 + 耗尽自愈 -----


def test_review_bug1709_direct_slot_failure_retries_rw_errors_and_reconciles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1) 直接获槽（未排队）构建也写入同 token building 操作记录，失败时收口 failed；
    2) 首次写与紧接读同时报 SQLite 锁失败时，仍退避重试并成功落盘 failed；
    3) 全部 5 次终态写失败、槽位归零滞留 building 时，跨进程 cancel 须按同 token
       操作记录自愈收敛为 already_done/failed 而非超时 cancel_failed。"""
    import sqlite3

    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 场景 A：直接获槽 + 第一次写与紧接读均抛 OperationalError，第 2 次成功
        _seed_build_instance(reg, "app-rw")
        q1 = BuildQueue(Config(), reg, concurrency=1)
        orig_upsert = q1._gate.upsert_build_task
        orig_get = q1._gate.get_build_task
        rw_state = {"write_fail": True, "read_fail": True, "seen_op": None}

        def _flaky_upsert(**kwargs):
            if kwargs.get("status") == "failed" and rw_state["write_fail"]:
                rw_state["write_fail"] = False
                raise sqlite3.OperationalError("database is locked (write)")
            return orig_upsert(**kwargs)

        def _flaky_get(iid):
            if not rw_state["write_fail"] and rw_state["read_fail"]:
                rw_state["read_fail"] = False
                raise sqlite3.OperationalError("database is locked (read)")
            return orig_get(iid)

        monkeypatch.setattr(q1._gate, "upsert_build_task", _flaky_upsert)
        monkeypatch.setattr(q1._gate, "get_build_task", _flaky_get)

        def _builder_rw(_iid: str):
            rw_state["seen_op"] = json.loads(reg.get_instance("app-rw")["last_operation_json"])
            raise RuntimeError("host build exit 7")

        with pytest.raises(RuntimeError, match="exit 7"):
            q1.run("app-rw", _builder_rw)
        assert rw_state["seen_op"]["status"] == "building"
        assert rw_state["seen_op"]["source"] == "build_queue"
        assert rw_state["seen_op"]["buildId"]
        assert rw_state["write_fail"] is False and rw_state["read_fail"] is False
        row_rw = q1._gate.get_build_task("app-rw")
        assert row_rw["status"] == "failed"

        # 场景 B：直接获槽 + 全部 5 次终态写均失败，槽位归零 → 跨进程 cancel 自动自愈
        _seed_build_instance(reg, "app-all-fail")
        q2 = BuildQueue(Config(), reg, concurrency=1)
        q2_orig_upsert = q2._gate.upsert_build_task

        def _always_fail_terminal(**kwargs):
            if kwargs.get("status") == "failed":
                raise sqlite3.OperationalError("database is locked (all)")
            return q2_orig_upsert(**kwargs)

        monkeypatch.setattr(q2._gate, "upsert_build_task", _always_fail_terminal)
        with pytest.raises(RuntimeError, match="exit 7"):
            q2.run("app-all-fail", lambda _iid: (_ for _ in ()).throw(RuntimeError("exit 7")))
        assert q2._gate.active_slots() == 0
        # 恢复写能力，模拟独立取消进程调用 cancel
        monkeypatch.setattr(q2._gate, "upsert_build_task", q2_orig_upsert)
        q_remote = BuildQueue(Config(), reg, concurrency=1)
        cancel_res = q_remote.cancel("app-all-fail", wait_timeout=0.3)
        assert cancel_res.outcome == "already_done"
        assert cancel_res.previous_status == "failed"
        repaired = q_remote._gate.get_build_task("app-all-fail")
        assert repaired["status"] == "failed"
    finally:
        reg.close()


# ---- BUG-1710：受保护恢复 + 停机/已恢复后须清理待撤回标记允许正常重启 -------


def test_review_bug1710_pending_withdrawal_clears_after_recovery_and_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """双重恢复失败 → 受保护恢复(verified) → stop_instance 后须清除 pending，
    后续重新分配端口/启动不再陷入死锁；若磁盘 manifest 仍为 enabled=True，
    受保护恢复本身不会提前清除 pending。"""
    from local_webpage_access.hosting import _ensure_static_port, stop_instance
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state, read_apply_state
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws).model_copy(
        update={"portPool": PortPool(start=18900, end=18930)}
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        m = make_static_manifest(
            iid,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18900, enabled=True),
            network=NetworkConfig(hostPort=18900),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)
        reg.allocate_port(iid, 18900)
        empty_plan = RoutePlan(workspace_id=reg.get_or_create_workspace_id(), routes=())
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "applied_digest": empty_plan.digest(),
                "applied_plan": empty_plan.to_dict(),
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18900,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )
        adapter = StaticVisibilityGateway(ws, cfg)
        # 磁盘 manifest 仍是 enabled=True：受保护恢复后清理核验不得提前移除 pending
        adapter._reconcile_resolved_pending_withdrawals(empty_plan)
        assert len((read_apply_state(ws) or {}).get("pending_route_withdrawals") or []) == 1

        # 执行显式 stop_instance：磁盘落盘 enabled=False 且禁用网关 → pending 被清除
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "_sync_main_config", lambda self: None)
        stop_instance(ws, cfg, reg, iid)
        assert (read_apply_state(ws) or {}).get("pending_route_withdrawals") == []

        # 再次启动准备端口分配不再被死锁拒绝
        port, _fresh = _ensure_static_port(ws, cfg, reg, iid)
        assert port == 18900

        # 另测：磁盘已恢复为 disabled 且网关已 verified，即使未显式 stop，
        # 下一次受保护恢复核验或启动准备也能核实清理并放行
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "applied_digest": empty_plan.digest(),
                "applied_plan": empty_plan.to_dict(),
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18900,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )
        port2, _fresh2 = _ensure_static_port(ws, cfg, reg, iid)
        assert port2 == 18900
        assert (read_apply_state(ws) or {}).get("pending_route_withdrawals") == []
    finally:
        reg.close()


# ---- BUG-1711：受保护恢复期间状态文件读失败须中止写入、不丢失 pending --------


def test_review_bug1711_recover_state_read_error_aborts_without_dropping_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """受保护恢复期间向状态文件第二次读取注入 OSError，必须抛 state_unreadable
    中止写盘，绝不把 pending_route_withdrawals 清空。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        _write_state,
        read_apply_state,
        recover_blocked_plan,
    )
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    gw = StaticGateway(ws, cfg)
    plan = RoutePlan(workspace_id="ws", routes=())
    pending_item = {
        "instance_id": "demo",
        "host_port": 18910,
        "previous_static_enabled": False,
        "previous_host_port": None,
    }
    _write_state(
        ws,
        {
            "status": "unknown",
            "stage": "route_withdraw_pending",
            "block_reuse": True,
            "applied_digest": plan.digest(),
            "applied_plan": plan.to_dict(),
            "pending_route_withdrawals": [pending_item],
        },
    )
    monkeypatch.setattr(apply_mod, "assert_workspace_gateway_owned", lambda _g: None)
    monkeypatch.setattr(apply_mod, "runtime_config_matches", lambda _a, _p: (True, ""))
    monkeypatch.setattr(apply_mod, "_withdrawn_listeners_still_open", lambda *_a, **_k: [])

    orig_strict = apply_mod.read_apply_state_strict
    calls = {"n": 0}

    def _fail_second_read(workspace_arg):
        calls["n"] += 1
        if calls["n"] == 2:
            raise GatewayApplyError("读取网关应用状态文件失败", stage="state_unreadable")
        return orig_strict(workspace_arg)

    monkeypatch.setattr(apply_mod, "read_apply_state_strict", _fail_second_read)
    with pytest.raises(GatewayApplyError) as info:
        recover_blocked_plan(
            gw,
            plan,
            confirmed_by="admin",
            reason="recover test",
            validator=lambda _p, _b: (True, ""),
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"apps": {"http": {"servers": {}}}},
            listener_verifier=lambda _p: [],
            target_probes=(),
            probe_runner=lambda _pr: True,
        )
    assert info.value.stage == "state_unreadable"
    after = read_apply_state(ws) or {}
    assert after.get("block_reuse") is True
    assert len(after.get("pending_route_withdrawals") or []) == 1


# ---- BUG-1712：冷启动读网关状态异常须 fail-closed 中止，不放行待撤回站点 -----


def test_review_bug1712_cold_start_state_read_error_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存在状态文件但读取抛 OSError 时，冷启动 _compile_visibility_plan 必须抛
    GatewayError 中止，绝不把读取异常当成无待撤回记录放行失败站点。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.errors import GatewayError
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_apply import _write_state

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        iid = "demo"
        ws.app_current(iid).mkdir(parents=True, exist_ok=True)
        ws.app_public(iid).mkdir(parents=True, exist_ok=True)
        (ws.app_public(iid) / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
        m = make_static_manifest(
            iid,
            status=Status.STOPPED,
            desiredState=DesiredState.STOPPED,
            static=StaticConfig(root="public", gateway="caddy", hostPort=18920, enabled=True),
            network=NetworkConfig(hostPort=18920),
        )
        m.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(m)
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "block_reuse": False,
                "pending_route_withdrawals": [
                    {
                        "instance_id": iid,
                        "host_port": 18920,
                        "previous_static_enabled": False,
                        "previous_host_port": None,
                    }
                ],
            },
        )
        target_state_file = apply_mod.state_path(ws)
        orig_read_text = Path.read_text

        def _flaky_read_text(self: Path, *args, **kwargs):
            if self == target_state_file:
                raise OSError("transient state read failure")
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _flaky_read_text)
        gw = StaticGateway(ws, cfg)
        with pytest.raises(GatewayError, match="读取网关应用状态文件失败"):
            gw._compile_visibility_plan()
    finally:
        reg.close()


# ---- BUG-1713：冷启动 record_restart_sync 与待撤回标记串行化不覆盖阻断 -------


def test_review_bug1713_record_restart_sync_serialized_with_pending_block_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """record_restart_sync 纳入同一网关锁：并发写入 block_reuse + pending 后，
    冷启动状态回写不得覆盖阻断标记或丢失 pending_route_withdrawals。"""
    from local_webpage_access import visibility_apply as apply_mod
    from local_webpage_access.hosting import _mark_route_withdraw_pending
    from local_webpage_access.visibility_apply import (
        read_apply_state,
        record_restart_sync,
    )
    from local_webpage_access.visibility_routes import RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        plan = RoutePlan(workspace_id=reg.get_or_create_workspace_id(), routes=())
        entered_write = threading.Event()
        release_write = threading.Event()
        restart_done = threading.Event()
        orig_write = apply_mod._write_state

        def _gated_write(workspace_arg, payload):
            if payload.get("stage") == "route_withdraw_pending":
                entered_write.set()
                assert release_write.wait(5)
            return orig_write(workspace_arg, payload)

        monkeypatch.setattr(apply_mod, "_write_state", _gated_write)

        def _restart_worker():
            assert entered_write.wait(3)
            record_restart_sync(ws, plan)
            restart_done.set()

        t = threading.Thread(target=_restart_worker)
        t.start()
        try:
            def _release_soon():
                assert entered_write.wait(3)
                time.sleep(0.08)
                assert not restart_done.is_set()
                release_write.set()

            t_rel = threading.Thread(target=_release_soon)
            t_rel.start()
            _mark_route_withdraw_pending(
                ws,
                reg,
                "demo",
                "double manifest restore failed",
                pending_details={
                    "instance_id": "demo",
                    "host_port": 18930,
                    "previous_static_enabled": False,
                    "previous_host_port": None,
                },
            )
            t_rel.join(5)
        finally:
            release_write.set()
            t.join(5)

        assert restart_done.is_set()
        final_state = read_apply_state(ws) or {}
        assert final_state.get("status") == "unknown"
        assert final_state.get("block_reuse") is True
        assert len(final_state.get("pending_route_withdrawals") or []) == 1
    finally:
        reg.close()


# ---- BUG-1714：manifest 临时缺失时策略回滚绝不复活已停止站点 -----------------


def test_review_bug1714_rollback_visibility_never_resurrects_missing_manifest_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """实例 A 停止后临时移走其 manifest，实例 B 策略回滚时必须按当前权威清单过滤，
    绝不以 manifest 缺失为由把已停止的 A 补回已应用路由。"""
    from local_webpage_access import visibility_gateway_adapter as adapter_mod
    from local_webpage_access.models import NetworkConfig, StaticConfig
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        for iid, port in (("site-a", 18941), ("site-b", 18942)):
            ws.app_current(iid).mkdir(parents=True, exist_ok=True)
            ws.app_public(iid).mkdir(parents=True, exist_ok=True)
            (ws.app_public(iid) / "index.html").write_text(f"<h1>{iid}</h1>", encoding="utf-8")
            m = make_static_manifest(
                iid,
                status=Status.RUNNING,
                desiredState=DesiredState.RUNNING,
                static=StaticConfig(root="public", gateway="caddy", hostPort=port, enabled=True),
                network=NetworkConfig(hostPort=port),
            )
            m.save(ws.app_manifest_path(iid))
            reg.upsert_from_manifest(m)

        # 停止 site-a 并临时移走其 manifest 文件
        ws.app_manifest_path("site-a").unlink()
        ws_id = reg.get_or_create_workspace_id()

        a_route = RouteEntry(
            entry_id="local:site-a",
            workspace_id=ws_id,
            scope="local",
            access_mode="local",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=18941,
            protocol="http",
            instance_id="site-a",
            serve="static",
            root=str(ws.app_public("site-a")),
        )
        b_local = RouteEntry(
            entry_id="local:site-b",
            workspace_id=ws_id,
            scope="local",
            access_mode="local",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=18942,
            protocol="http",
            instance_id="site-b",
            serve="static",
            root=str(ws.app_public("site-b")),
        )
        b_lan = RouteEntry(
            entry_id="lan:site-b",
            workspace_id=ws_id,
            scope="private",
            access_mode="lan",
            address_family="ipv4",
            listen_host="192.168.1.10",
            listen_port=8443,
            protocol="https",
            upstream_port=18942,
            instance_id="site-b",
            serve="proxy",
            aliases=("site-b",),
        )
        prev_plan = RoutePlan(workspace_id=ws_id, routes=(a_route, b_local))
        applied_plan = RoutePlan(workspace_id=ws_id, routes=(a_route, b_local, b_lan))

        adapter = StaticVisibilityGateway(ws, cfg)
        adapter._previous["op-b"] = prev_plan
        adapter._applied["op-b"] = applied_plan
        captured: dict = {}

        def _fake_apply(_gw, safe_plan: RoutePlan, *, reload_plan=None, **_kw):
            if reload_plan is not None:
                assert reload_plan().digest() == safe_plan.digest()
            captured["plan"] = safe_plan
            return {"ok": True, "status": "verified", "digest": safe_plan.digest()}

        monkeypatch.setattr(adapter_mod, "apply_route_plan", _fake_apply)
        res = adapter.rollback_visibility({"operation_id": "op-b", "instance_id": "site-b"})
        assert res["ok"] is True
        ids = {(r.instance_id, r.scope) for r in captured["plan"].routes}
        assert ("site-a", "local") not in ids
        assert ("site-b", "private") not in ids
        assert ("site-b", "local") in ids
    finally:
        reg.close()


# ---- BUG-1715：旧属主取消条件更新成功后绝不误改新一代操作/错误/构建行 --------


def test_review_bug1715_dead_owner_cancel_tail_never_corrupts_new_generation(
    tmp_path: Path,
) -> None:
    """旧任务表条件更新成功后、进入 _update_instance_cancelled 前新一代已启动：
    旧取消收尾不得覆盖新一代 host_static 在途操作、不得关闭新 builds 行、不得污染 last_error。"""
    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q = BuildQueue(Config(), reg, concurrency=1)
        old_token = "tok-old-1715"
        new_token = "tok-new-1715"
        # 模拟旧任务已标 cancelled，紧接着新一代构建已入队并进入内层托管 + 新 builds 行
        q._gate.upsert_build_task(
            instance_id="app",
            build_token=new_token,
            status="building",
            owner_pid=os.getpid(),
            owner_identity="new-owner",
            replace_generation=True,
        )
        new_build_id = reg.add_build("app", status="running")
        reg.update_last_operation(
            "app",
            {
                "kind": "deploy",
                "status": "building",
                "buildId": new_build_id,
                "source": "host_container",
                "pid": os.getpid(),
            },
        )
        reg.update_last_error("app", None)

        # 旧取消请求携带 old_token 延迟执行 _update_instance_cancelled
        q._update_instance_cancelled(
            "app", "owner 已退出，任务已回收", build_token=old_token
        )

        row = reg.get_instance("app")
        op = json.loads(row["last_operation_json"])
        assert op["source"] == "host_container"
        assert op["buildId"] == new_build_id
        assert op["status"] == "building"
        assert row.get("last_error") is None
        latest_build = reg.list_builds("app", limit=1)[0]
        assert latest_build["id"] == new_build_id
        assert latest_build["status"] == "running"
    finally:
        reg.close()


# ---- BUG-1716：常驻进程旧终态缓存不得遮住跨进程新一代构建 --------------------


def test_review_bug1716_stale_memory_terminal_cache_does_not_mask_new_process_build(
    tmp_path: Path,
) -> None:
    """进程 A 本地队列缓存了旧 success 任务，另一进程在 DB 写入新一代 queued 任务；
    A 调用 cancel() 必须核对持久化代次并取消新一代，绝不返回旧 already_done。"""
    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q_a = BuildQueue(Config(), reg, concurrency=1)
        assert q_a.run("app", lambda _iid: "ok") == "ok"
        old_token = q_a._tasks["app"].build_token

        # 模拟另一进程启动新一代构建（queued 态）
        new_token = "tok-other-proc-new"
        assert new_token != old_token
        q_a._gate.upsert_build_task(
            instance_id="app",
            build_token=new_token,
            status="queued",
            owner_pid=os.getpid(),
            owner_identity="other-proc",
            replace_generation=True,
        )

        res = q_a.cancel("app", wait_timeout=0.5)
        assert res.outcome == "cancelled"
        row = q_a._gate.get_build_task("app")
        assert row is not None
        assert row["build_token"] == new_token
        assert row["status"] == "cancelled"
    finally:
        reg.close()


# ---- BUG-1717：成功终态持久化前本地 cancel 不得提前看到内存 success ----------


def test_review_bug1717_local_cancel_sees_building_until_success_persisted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """在 run() 调用 _persist_terminal_with_retry(task, 'success') 前暂停并写入跨进程
    cancelling，此时同进程 cancel() 看到内存仍为 building，绝不误报 already_done/success。"""
    from local_webpage_access.build_queue import BuildQueue
    from local_webpage_access.errors import LifecycleError

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app")
        q = BuildQueue(Config(), reg, concurrency=1)
        entered_persist = threading.Event()
        release_persist = threading.Event()
        orig_persist = q._persist_terminal_with_retry

        def _gated_persist(task, target_status: str, **kw):
            if target_status == "success":
                entered_persist.set()
                assert release_persist.wait(5)
            return orig_persist(task, target_status, **kw)

        monkeypatch.setattr(q, "_persist_terminal_with_retry", _gated_persist)
        run_box: dict = {}

        def _run_worker():
            try:
                run_box["val"] = q.run("app", lambda _iid: "ok")
            except Exception as exc:  # noqa: BLE001
                run_box["err"] = exc

        t_run = threading.Thread(target=_run_worker)
        t_run.start()
        try:
            assert entered_persist.wait(3)
            # 此时成功尚未持久化：内存中 task.status 必须仍是 building（不能提前变 success）
            assert q._tasks["app"].status == "building"
            # 跨进程写入 cancelling，再触发本地 cancel
            tok = q._tasks["app"].build_token
            assert q._gate.update_build_task("app", build_token=tok, status="cancelling") is True
            cancel_box: dict = {}

            def _local_cancel():
                cancel_box["res"] = q.cancel("app", wait_timeout=3.0)

            t_cancel = threading.Thread(target=_local_cancel)
            t_cancel.start()
            time.sleep(0.05)
            release_persist.set()
            t_run.join(5)
            t_cancel.join(5)
        finally:
            release_persist.set()
            t_run.join(5)

        assert isinstance(run_box.get("err"), LifecycleError)
        assert cancel_box["res"].outcome == "cancelled"
        assert q._gate.get_build_task("app")["status"] == "cancelled"
    finally:
        reg.close()


# ---- BUG-1718：操作终态 CAS 重试 + status.py 按任务表真实终态恢复 ------------


def test_review_bug1718_settle_operation_retries_lock_and_status_preserves_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1) _settle_operation_record 的 CAS 写入遇一次 SQLite 锁异常时须退避重试并成功
       写入 succeeded / 真实失败错误；
    2) 若 build_tasks 已为 success 但 lastOperation 滞留 building 且槽位释放，
       status._recover_stale_last_operation 须同步恢复为 succeeded 而非 failed。"""
    import sqlite3

    from local_webpage_access import status as status_mod
    from local_webpage_access.build_queue import BuildQueue, BuildTask, _operation_record

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 1) 失败路径遇一次 SQLite 锁异常仍重试写入真实 exit 7 错误与 last_error
        _seed_build_instance(reg, "app-fail")
        q1 = BuildQueue(Config(), reg, concurrency=1)
        orig_cas = reg.cas_update_last_operation
        fail_once = {"done": False}

        def _flaky_cas(*args, **kwargs):
            if not fail_once["done"]:
                fail_once["done"] = True
                raise sqlite3.OperationalError("database is locked (cas)")
            return orig_cas(*args, **kwargs)

        monkeypatch.setattr(reg, "cas_update_last_operation", _flaky_cas)
        with pytest.raises(RuntimeError, match="exit 7"):
            q1.run("app-fail", lambda _iid: (_ for _ in ()).throw(RuntimeError("host build exit 7")))
        assert fail_once["done"] is True
        row_fail = reg.get_instance("app-fail")
        op_fail = json.loads(row_fail["last_operation_json"])
        assert op_fail["status"] == "failed"
        assert "exit 7" in op_fail["error"]
        assert "exit 7" in (row_fail.get("last_error") or "")

        # 2) build_tasks 已 success、槽位释放但 lastOperation 滞留 building → 恢复为 succeeded
        _seed_build_instance(reg, "app-ok")
        q2 = BuildQueue(Config(), reg, concurrency=1)
        tok = "tok-ok-1718"
        q2._gate.upsert_build_task(
            instance_id="app-ok",
            build_token=tok,
            status="success",
            owner_pid=os.getpid(),
            owner_identity="self",
            replace_generation=True,
        )
        t_obj = BuildTask(instance_id="app-ok", build_token=tok, queued_at=time.time())
        reg.update_last_operation("app-ok", _operation_record(t_obj, status="building"))

        assert status_mod._recover_stale_last_operation(ws, reg, "app-ok") is True
        op_ok = json.loads(reg.get_instance("app-ok")["last_operation_json"])
        assert op_ok["status"] == "succeeded"
        assert op_ok.get("finishedAt")
        assert "error" not in op_ok
    finally:
        reg.close()


# ---- BUG-1719：内层托管接管 lastOperation 后耗尽任务终态重试仍可跨进程自愈 ---


def test_review_bug1719_inner_hosting_takeover_reconciles_via_terminal_sidecar(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """内层托管（如 host_static）覆写 lastOperation（source='host_static', 无 buildId）
    并失败，且 5 次 build_tasks 终态写入全部遇 SQLite 锁失败；槽位归零后独立取消
    进程调用 cancel() 须借助同代终态侧写账本自动修复任务行并返回 already_done/failed。"""
    import sqlite3

    from local_webpage_access.build_queue import BuildQueue

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed_build_instance(reg, "app-inner")
        q_owner = BuildQueue(Config(), reg, concurrency=1)
        orig_upsert = q_owner._gate.upsert_build_task

        def _always_fail_failed(**kwargs):
            if kwargs.get("status") == "failed":
                raise sqlite3.OperationalError("database is locked (5x)")
            return orig_upsert(**kwargs)

        monkeypatch.setattr(q_owner._gate, "upsert_build_task", _always_fail_failed)

        def _inner_hosting_builder(iid: str):
            # 模拟 host_static 接管 lastOperation 并以无 buildId 的 hosting/failed 结束
            reg.update_last_operation(
                iid,
                {
                    "kind": "deploy",
                    "status": "failed",
                    "finishedAt": "2026-12-31T08:00:00+08:00",
                    "error": "未找到入口 HTML 文件",
                    "source": "host_static",
                },
            )
            raise RuntimeError("未找到入口 HTML 文件")

        with pytest.raises(RuntimeError, match="未找到入口 HTML"):
            q_owner.run("app-inner", _inner_hosting_builder)

        assert q_owner._gate.active_slots() == 0
        # 任务表仍滞留 building，且 lastOperation 已被 host_static 接管
        assert q_owner._gate.get_build_task("app-inner")["status"] == "building"
        assert json.loads(reg.get_instance("app-inner")["last_operation_json"])["source"] == "host_static"

        # 恢复 SQLite 写能力后，独立取消进程调用 cancel 须立即自愈返回 already_done/failed
        monkeypatch.setattr(q_owner._gate, "upsert_build_task", orig_upsert)
        q_remote = BuildQueue(Config(), reg, concurrency=1)
        cancel_res = q_remote.cancel("app-inner", wait_timeout=0.3)
        assert cancel_res.outcome == "already_done"
        assert cancel_res.previous_status == "failed"
        assert q_remote._gate.get_build_task("app-inner")["status"] == "failed"
    finally:
        reg.close()
