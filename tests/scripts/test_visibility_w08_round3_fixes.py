"""W08 第三轮审计：状态安全、孤儿残留、脱敏、地址推荐与重复探测回归。"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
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
from local_webpage_access.visibility_apply import _write_state
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import compile_route_plan, write_route_manifest
from local_webpage_access.visibility_status import (
    collect_visibility_snapshot,
    instance_visibility_snapshot,
    visibility_doctor_checks,
)
from local_webpage_access.visibility_store import (
    create_operation,
    ensure_instance_identity,
    reserve_resource,
    retire_instance_identity,
    set_instance_policy,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _workspace(tmp_path: Path) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    return ws


def _seed(reg: Registry, ws: Workspace, iid: str = "demo", port: int = 21001) -> None:
    m = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=port, enabled=True),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    m.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(m)
    ensure_instance_identity(reg, iid, default_private=["lan"])


@pytest.fixture()
def env(tmp_path: Path):
    ws = _workspace(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity(reg: Registry, iid: str = "demo") -> str:
    return str(
        reg._fetchone(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
        )["identity"]
    )


def _publish(reg: Registry, iid: str, identity: str, port: int = 42000) -> None:
    reserve_resource(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id=iid,
        instance_identity=identity,
        purpose="public",
        reason="test",
    )
    set_instance_policy(
        reg,
        iid,
        InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _public_plan(identity: str, port: int = 42000, *, aliases: tuple[str, ...] = ()) -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": f"public:demo:{port}",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": port,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": aliases,
            }
        ],
    )


def _private_plan(identity: str) -> object:
    return compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
            }
        ],
    )


# ---- 1 ----------------------------------------------------------------------


def test_round3_revoking_public_and_private_not_effective_or_recommended(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    plan = _public_plan(identity)
    write_route_manifest(ws, plan)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'public'"
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "effective"
    assert entry["status"] == "retracted_pending"
    assert entry["possiblyPublic"] is True
    assert all(not u["kind"].startswith("public") for u in entry["recommendedUrls"])

    # 私网 revoking：不得出现在 authorized.private 或推荐地址
    ws2 = _workspace(ws.root.parent / "ws-private")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed(reg2, ws2)
        ident2 = _identity(reg2)
        plan2 = _private_plan(ident2)
        write_route_manifest(ws2, plan2)
        with reg2.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'lan'"
            )
        snap2 = collect_visibility_snapshot(
            ws2,
            config=load_config(ws2),
            registry=reg2,
            runtime_loader=lambda: {"digest": plan2.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        e2 = snap2["instances"]["demo"]
        assert e2["authorized"]["private"] == []
        assert all(u["kind"] == "loopback" for u in e2["recommendedUrls"])
    finally:
        reg2.close()


# ---- 2 ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "scenario",
    ["apply_unknown", "runtime_mismatch", "listener_missing"],
)
def test_round3_no_public_grant_anomalies_never_not_published(env, scenario) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)
    if scenario == "apply_unknown":
        _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    def loader():
        return {"digest": "wrong" if scenario == "runtime_mismatch" else plan.digest()}

    def listener(_p):
        return scenario != "listener_missing"
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True


def test_round3_revoked_with_apply_unknown_is_unknown(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap = collect_visibility_snapshot(
        ws, config=config, registry=reg, runtime_loader=lambda: {"digest": "x"}
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True


# ---- 3 ----------------------------------------------------------------------


def test_round3_deleted_instance_and_recreated_orphan_routes_stay_visible(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    plan = _public_plan(identity)
    write_route_manifest(ws, plan)
    reg.delete_instance("demo")
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert snap["routePlan"]["routeCount"] == 1
    assert "demo" in snap["instances"]
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["possiblyPublic"] is True
    assert any(r["port"] == 42000 for r in snap["reservations"])

    # 同名重建：旧身份路由与旧保留不得从快照消失
    ws2 = _workspace(ws.root.parent / "ws-recreate")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed(reg2, ws2)
        old_identity = _identity(reg2)
        _publish(reg2, "demo", old_identity, 42100)
        plan2 = _public_plan(old_identity, 42100)
        write_route_manifest(ws2, plan2)
        retire_instance_identity(reg2, "demo", state="deleted")
        # 模拟同名重建：identity 行被新身份替换
        with reg2.txn() as tx:
            tx.execute("DELETE FROM visibility_identities WHERE instance_id = 'demo'")
        new_identity = ensure_instance_identity(reg2, "demo", default_private=["lan"])["identity"]
        assert new_identity != old_identity
        snap2 = collect_visibility_snapshot(
            ws2,
            config=load_config(ws2),
            registry=reg2,
            runtime_loader=lambda: {"digest": plan2.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        assert snap2["orphanRoutes"], snap2
        assert snap2["orphanReservations"], snap2
        orphans = [e for e in snap2["instances"].values() if e.get("orphan")]
        assert orphans and all(e["possiblyPublic"] for e in orphans)
    finally:
        reg2.close()


# ---- 4 ----------------------------------------------------------------------


def test_round3_manager_and_agent_share_probes(env, monkeypatch) -> None:
    import local_webpage_access.manager_visibility_routes as mgr_routes
    import local_webpage_access.visibility_agent as agent_mod
    import local_webpage_access.visibility_status as status_mod

    ws, reg, config = env
    sentinel = {"runtime_loader": object(), "listener_checker": object(), "host_ports": {"demo": 21001}, "host_port_checker": object(), "gateway_running": True}
    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *a, **k: sentinel)
    captured: list[dict] = []

    def fake_collect(*args, **kwargs):
        captured.append(kwargs)
        return {"instances": {}, "notes": []}

    monkeypatch.setattr(status_mod, "collect_visibility_snapshot", fake_collect)

    agent_mod.redacted_visibility_snapshot(ws, config, reg)
    assert captured[-1]["runtime_loader"] is sentinel["runtime_loader"]
    assert captured[-1]["listener_checker"] is sentinel["listener_checker"]
    assert captured[-1]["host_ports"] == {"demo": 21001}

    assert callable(mgr_routes.register_visibility_routes)
    assert "build_visibility_probes" in open(mgr_routes.__file__, encoding="utf-8").read()


# ---- 5 ----------------------------------------------------------------------


def test_round3_load_runtime_config_bypasses_env_proxy(env, monkeypatch) -> None:
    from local_webpage_access.visibility_apply import _load_runtime_config

    ws, reg, config = env
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b'{"apps": {}}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")

    class Gateway:
        def _admin_base_url(self):
            return f"http://127.0.0.1:{port}"

    try:
        data = _load_runtime_config(Gateway())
        assert data == {"apps": {}}
        assert hits == ["/config/"]
    finally:
        server.shutdown()
        server.server_close()


# ---- 6 ----------------------------------------------------------------------


def test_round3_snapshot_redacts_tokens_and_workspace_paths(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    plan = _public_plan(identity)
    write_route_manifest(ws, plan)
    secret = "Bearer abcdefghijklmnop123456"
    env_path = str(ws.root / ".env")
    _write_state(
        ws,
        {
            "status": "rolled_back",
            "stage": "rolled_back",
            "error": f"{secret} path={env_path}",
            "block_reuse": False,
        },
    )
    create_operation(
        reg,
        operation_id="op-secret",
        kind="visibility.set",
        payload={"requested": {"public": {"mode": "loopback"}}},
        instance_id="demo",
        instance_identity=identity,
        stage="failed",
        status="failed",
    )
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_operations SET error_json = ? WHERE operation_id = 'op-secret'",
            (json.dumps({"message": f"{secret} {env_path}"}),),
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: (_ for _ in ()).throw(RuntimeError(f"boom {secret} {env_path}")),
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    text = json.dumps(snap, ensure_ascii=False)
    assert secret not in text
    assert env_path not in text
    assert str(ws.root) not in text
    inst_snap = instance_visibility_snapshot(
        reg, "demo", manifest_plan=plan, workspace=ws, config=config
    )
    assert secret not in json.dumps(inst_snap, ensure_ascii=False)
    report = visibility_doctor_checks(ws, config=config, registry=reg, runtime_loader=lambda: {"digest": plan.digest()}, listener_checker=lambda _p: True)
    assert secret not in json.dumps(report, ensure_ascii=False)
    assert env_path not in json.dumps(report, ensure_ascii=False)


# ---- 7 ----------------------------------------------------------------------


def test_round3_doctor_listener_result_normalization(env, monkeypatch) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)

    def doctor_with(checker):
        monkeypatch.setattr(
            "local_webpage_access.visibility_status.build_visibility_probes",
            lambda *a, **k: {
                "runtime_loader": lambda: {"digest": plan.digest()},
                "listener_checker": checker,
                "host_ports": {"demo": 21001},
                "host_port_checker": None,
                "gateway_running": True,
                "docker_checker": None,
                "wsl_checker": None,
            },
        )
        report = visibility_doctor_checks(ws, config=config, registry=reg)
        return {c["name"]: c for c in report["checks"]}["listeners"]["status"]

    assert doctor_with(lambda _p: False) == "fail"
    assert doctor_with(lambda _p: None) == "unknown"
    assert doctor_with(lambda _p: []) == "ok"
    assert doctor_with(lambda _p: ["192.168.1.10:8443"]) == "fail"
    assert doctor_with(lambda _p: 123) == "unknown"
    # 直接传入非可调用核验结果也必须按同样语义处理
    for direct, expected in ((False, "fail"), ([], "ok"), (["192.168.1.10:8443"], "fail")):
        report = visibility_doctor_checks(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=direct,
        )
        checks = {c["name"]: c for c in report["checks"]}
        assert checks["listeners"]["status"] == expected, (direct, checks["listeners"])


# ---- 8 ----------------------------------------------------------------------


def test_round3_private_url_only_when_runtime_and_listener_verified(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    plan = _private_plan(identity)
    write_route_manifest(ws, plan)

    # runtime mismatch → 不推荐私网地址
    snap_bad = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": "wrong"},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert all(
        not u["kind"].startswith("private") for u in snap_bad["instances"]["demo"]["recommendedUrls"]
    )

    # listener missing → 不推荐私网地址
    snap_missing = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: False,
        gateway_running=True,
    )
    assert all(
        not u["kind"].startswith("private")
        for u in snap_missing["instances"]["demo"]["recommendedUrls"]
    )

    # 两者核实 → 推荐私网地址
    snap_ok = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    kinds = [u["kind"] for u in snap_ok["instances"]["demo"]["recommendedUrls"]]
    assert "private-lan" in kinds


# ---- 9 ----------------------------------------------------------------------


def test_round3_public_alias_recommended_url_includes_alias_path(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    plan = _public_plan(identity, aliases=("demo",))
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "effective", entry["reason"]
    pub = [u for u in entry["recommendedUrls"] if u["kind"] == "public-loopback"]
    assert pub and pub[0]["url"] == "http://127.0.0.1:42000/demo/"
    assert "根路径 / 返回 404" in pub[0]["note"]


# ---- 11 ---------------------------------------------------------------------


def test_round3_doctor_reservations_normal_active_vs_orphan(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity)
    plan = _public_plan(identity)
    write_route_manifest(ws, plan)
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
    )
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["reservations"]["status"] == "ok"

    # 授权撤销但保留未释放 → 异常保留 warn
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    report2 = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
    )
    checks2 = {c["name"]: c for c in report2["checks"]}
    assert checks2["reservations"]["status"] == "warn"


# ---- 12 ---------------------------------------------------------------------


def test_round3_runtime_and_listener_probed_once_for_multiple_instances(env) -> None:
    ws, reg, config = env
    _seed(reg, ws, "other", port=21002)
    i1 = _identity(reg, "demo")
    i2 = _identity(reg, "other")
    _publish(reg, "demo", i1, 42000)
    _publish(reg, "other", i2, 42001)
    # 直接用两条公开路由构造计划
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:42000",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": i1,
                "aliases": (),
            },
            {
                "entry_id": "public:other:42001",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42001,
                "protocol": "http",
                "upstream_port": 21002,
                "instance_id": "other",
                "instance_identity": i2,
                "aliases": (),
            },
        ],
    )
    write_route_manifest(ws, plan)
    counts = {"runtime": 0, "listener": 0}

    def loader():
        counts["runtime"] += 1
        return {"digest": plan.digest()}

    def listener(_plan):
        counts["listener"] += 1
        return True

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        gateway_running=True,
    )
    assert counts == {"runtime": 1, "listener": 1}
    assert snap["instances"]["demo"]["status"] == "effective"
    assert snap["instances"]["other"]["status"] == "effective"
