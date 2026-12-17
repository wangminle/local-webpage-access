"""W08：只读状态快照、地址消费者与诊断测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.models import (
    DesiredState,
    InstanceManifest,
    Kind,
    ResourceProfile,
    Runtime,
    ServingMode,
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_agent import redacted_visibility_snapshot
from local_webpage_access.visibility_apply import _write_state
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import (
    compile_route_plan,
    compile_workspace_plan,
    write_route_manifest,
)
from local_webpage_access.visibility_status import (
    collect_visibility_snapshot,
    format_visibility_snapshot_text,
    instance_visibility_snapshot,
    visibility_doctor_checks,
)
from local_webpage_access.visibility_store import (
    create_operation,
    ensure_instance_identity,
    get_instance_state,
    release_reservation,
    reserve_resource,
    set_instance_policy,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _seed(reg: Registry, iid: str = "demo", port: int = 21001) -> None:
    manifest = InstanceManifest(
        id=iid,
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env(tmp_path: Path):
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg)
    yield ws, reg, load_config(ws)
    reg.close()


def _public_route_plan(identity: str, audit: str = "audit") -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": f"public:demo:{audit}",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ],
    )


def _publish_saved(reg: Registry, identity: str) -> None:
    reserve_resource(
        reg,
        port=42000,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id="demo",
        instance_identity=identity,
        purpose="public",
        reason="test active",
    )
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 42000,
        },
    )


def test_snapshot_distinguishes_effective_saved_unknown_retracted(env) -> None:
    ws, reg, config = env
    state = reg._fetchone("SELECT identity FROM visibility_identities WHERE instance_id='demo'")
    identity = state["identity"]
    _publish_saved(reg, identity)
    plan = _public_route_plan(identity)
    write_route_manifest(ws, plan)

    # 无运行配置/监听核实：未知，不能凭本机 200 判定已生效
    snap = collect_visibility_snapshot(ws, config=config, registry=reg, host_ports={"demo": 21001})
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["authorized"]["public"]["mode"] == "loopback"
    assert all(u["kind"] == "loopback" for u in entry["recommendedUrls"])
    assert snap["readOnly"] is True
    # 只读：snapshot 不修改配置
    before = ws.config_path.read_bytes()
    collect_visibility_snapshot(ws, config=config, registry=reg)
    assert ws.config_path.read_bytes() == before

    # 运行配置匹配 + 监听核实通过 → 已生效；回环地址不标为互联网链接
    snap_ok = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: True,
        host_ports={"demo": 21001},
    )
    entry_ok = snap_ok["instances"]["demo"]
    assert entry_ok["status"] == "effective"
    kinds = {u["kind"]: u for u in entry_ok["recommendedUrls"]}
    assert "public-loopback" in kinds
    assert kinds["public-loopback"]["internet"] is False
    assert "互联网链接" in kinds["public-loopback"]["note"]

    # 运行配置不匹配 → 已保存但未生效，可能仍公开
    snap_bad = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda p: True,
    )
    entry_bad = snap_bad["instances"]["demo"]
    assert entry_bad["status"] == "saved_not_effective"
    assert entry_bad["possiblyPublic"] is True
    assert "不匹配" in entry_bad["reason"]

    # 重载失败保存状态：运行核实不通过时显示未生效
    _write_state(
        ws,
        {
            "status": "rolled_back",
            "stage": "rolled_back",
            "error": "simulated reload failure",
            "applied_digest": "old",
            "block_reuse": False,
        },
    )
    snap_failed = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: False,
    )
    assert snap_failed["instances"]["demo"]["status"] == "saved_not_effective"
    assert snap_failed["applyState"]["status"] == "rolled_back"

    # 状态未知时阻止复用
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap_unknown = collect_visibility_snapshot(ws, config=config, registry=reg)
    assert snap_unknown["instances"]["demo"]["status"] == "unknown"
    assert snap_unknown["instances"]["demo"]["possiblyPublic"] is True
    assert snap_unknown["applyState"]["blockReuse"] is True

    # 授权已撤回但路由清单残留旧公网路由 → 撤回未完成/可能仍公开
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(private=["lan"], public=None),
    )
    snap_retracted = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda p: True,
        host_ports={"demo": 21001},
    )
    entry_r = snap_retracted["instances"]["demo"]
    assert entry_r["status"] == "retracted_pending"
    assert entry_r["possiblyPublic"] is True
    assert entry_r["recommendedUrls"] == [
        {"kind": "loopback", "url": "http://127.0.0.1:21001/", "authorized": True, "internet": False}
    ]
    assert entry_r["addressWarnings"]
    text = format_visibility_snapshot_text(snap_retracted)
    assert "撤回未完成" in text
    assert "可能仍未清理" in text
    assert "42000" not in "\n".join(
        u["url"] for u in entry_r["recommendedUrls"]
    )
    # 保留记录仍在
    assert any(r["port"] == 42000 for r in snap_retracted["reservations"])


def test_legacy_snapshot_does_not_auto_migrate_and_doctor_is_unknown(tmp_path: Path) -> None:
    from local_webpage_access.config import example_config_text

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    # 旧模型 Registry.open 不再自动建表/迁移；测试显式迁移以构造快照读取场景。
    reg.open(migrate_schema=True)
    try:
        _seed(reg)
        snap = collect_visibility_snapshot(ws, config=config, registry=reg)
        assert snap["model"] == "legacy"
        assert snap["instances"]["demo"]["managed"] is False
        assert any("不自动迁移" in note for note in snap["notes"])
        assert "0.0.0.0" in ws.config_path.read_text(encoding="utf-8")
    finally:
        reg.close()


def test_doctor_reports_unknown_without_tooling_and_never_modifies_network(env) -> None:
    ws, reg, config = env
    before = ws.config_path.read_bytes()
    report = visibility_doctor_checks(ws, config=config, registry=reg)
    assert report["readOnly"] is True
    by_name = {c["name"]: c for c in report["checks"]}
    assert by_name["external_reachability"]["status"] == "unknown"
    assert "不探测上层代理" in by_name["external_reachability"]["detail"]
    assert "不修改系统网络" in by_name["external_reachability"]["hint"]
    assert by_name["route_apply"]["status"] == "unknown"
    assert by_name["route_plan"]["status"] == "unknown"
    assert ws.config_path.read_bytes() == before
    assert report["overall"] in ("unknown", "warn")

    # 运行配置不匹配报告为 fail，并提示网络排障；不宣称外部可达
    state = reg._fetchone("SELECT identity FROM visibility_identities WHERE instance_id='demo'")
    plan = _public_route_plan(state["identity"])
    write_route_manifest(ws, plan)
    report2 = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda p: ["127.0.0.1:42000"],
        docker_checker=lambda: "docker unavailable",
        wsl_checker=lambda: "wsl unavailable",
    )
    by2 = {c["name"]: c for c in report2["checks"]}
    assert by2["runtime_config"]["status"] == "fail"
    assert by2["listeners"]["status"] == "fail"
    assert by2["docker_publish"]["status"] == "unknown"
    assert by2["external_reachability"]["status"] == "unknown"
    assert report2["overall"] == "fail"


@pytest.fixture()
def withdrawn_demo(env):
    ws, reg, config = env
    identity = get_instance_state(reg, "demo")["identity"]
    _publish_saved(reg, identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
    release_reservation(
        reg,
        port=42000,
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="test",
        release_reason="withdrawn",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "removed",
        },
    )
    return ws, reg, config, identity


def _two_app_plan(ws, reg, *, shared=False):
    _seed(reg, "other", 21002)
    plan = compile_workspace_plan(
        "ws",
        apps=[
            {
                "instance_id": iid,
                "instance_identity": get_instance_state(reg, iid)["identity"],
                "host_port": 21001 + i,
                "local_static": {"root": str(ws.app_public(iid))},
                "alias": iid,
                "private_routes": [
                    {
                        "scope": "lan",
                        "listenHost": "192.168.5.11",
                        "listenPort": 18443 if shared else 18443 + i,
                        "allowed_sources": ["192.168.5.0/24"],
                    }
                ],
            }
            for i, iid in enumerate(("demo", "other"))
        ],
    )
    write_route_manifest(ws, plan)
    return plan


@pytest.mark.parametrize("failed", ["192.168.5.11:18443", "127.0.0.1:21001"])
@pytest.mark.parametrize("failure", ["missing", "unknown", "foreign"])
def test_unrelated_listener_failure_stays_out_of_other_instance(
    withdrawn_demo, monkeypatch, failed, failure
):
    ws, reg, cfg, _ = withdrawn_demo
    plan = _two_app_plan(ws, reg)

    def check(verification):
        endpoints = {f"{r.listen_host}:{r.listen_port}": "ok" for r in verification.routes}
        endpoints[failed] = failure
        endpoints["127.0.0.1:42000"] = "missing"
        return {"results": endpoints}

    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": check,
        "gateway_running": True,
        "host_ports": {"demo": 21001, "other": 21002},
    }
    monkeypatch.setattr(
        "local_webpage_access.visibility_status.build_visibility_probes",
        lambda *_a, **_kw: probes,
    )
    snap = redacted_visibility_snapshot(ws, cfg, reg)
    report = visibility_doctor_checks(ws, cfg, reg)
    checks = {c["name"]: c["status"] for c in report["checks"]}
    assert checks["listeners"] == ("unknown" if failure == "unknown" else "fail")
    assert checks["instance:other"] == "ok"
    direct = instance_visibility_snapshot(
        reg,
        "other",
        manifest_plan=plan,
        runtime_loader=probes["runtime_loader"],
        listener_checker=check,
        gateway_running=True,
    )
    for entry in (snap["instances"]["other"], direct):
        assert entry["status"] == "not_published"
        assert entry["possiblyPublic"] is False
        assert entry["runtimeConfig"]["status"] == "matched"


def test_shared_listener_failure_is_visible_to_both_owners(env):
    ws, reg, cfg = env
    plan = _two_app_plan(ws, reg, shared=True)
    snap = collect_visibility_snapshot(
        ws,
        cfg,
        reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _: ["192.168.5.11:18443"],
        gateway_running=True,
    )
    for iid in ("demo", "other"):
        assert snap["instances"][iid]["status"] == "unknown"
        assert snap["instances"][iid]["possiblyPublic"] is True


@pytest.mark.parametrize("incomplete", ["pending", "running"])
def test_unfinished_history_beyond_500_preserved_in_both_snapshots(withdrawn_demo, incomplete):
    ws, reg, cfg, identity = withdrawn_demo
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)
    with reg.txn():
        for index in range(502):
            create_operation(
                reg,
                operation_id=f"op-{index}",
                kind="visibility.set",
                payload={},
                instance_id="demo",
                instance_identity=identity,
                status="succeeded" if index else incomplete,
            )
    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _: ["127.0.0.1:42000"],
        "gateway_running": True,
    }
    snapshot = collect_visibility_snapshot(ws, cfg, reg, instance_id="demo", **probes)
    direct = instance_visibility_snapshot(reg, "demo", manifest_plan=plan, **probes)
    for entry in (snapshot["instances"]["demo"], direct):
        assert entry["unfinishedOperations"] == ["op-0"]
        assert entry["status"] == "retracted_pending"
        assert entry["possiblyPublic"] is True


def test_unavailable_unfinished_history_does_not_confirm_cleanup(withdrawn_demo, monkeypatch):
    ws, reg, cfg, _ = withdrawn_demo
    plan = compile_route_plan("ws", [])
    write_route_manifest(ws, plan)

    def unavailable(*args, **kwargs):
        raise RuntimeError("无法核实未完成操作")

    monkeypatch.setattr(
        "local_webpage_access.visibility_status.list_unfinished_operations", unavailable
    )
    probes = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _: ["127.0.0.1:42000"],
        "gateway_running": True,
    }
    snapshot = collect_visibility_snapshot(ws, cfg, reg, **probes)
    direct = instance_visibility_snapshot(reg, "demo", manifest_plan=plan, **probes)
    for entry in (snapshot["instances"]["demo"], direct):
        assert entry["status"] == "retracted_pending"
        assert entry["possiblyPublic"] is True
