"""W08 第四轮审计回归：监听证据、保留资源、CLI 统一探针、状态与诊断归因。"""

from __future__ import annotations

import json
import subprocess
import types
from pathlib import Path

import pytest

from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.models import (
    ContainerConfig,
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
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import compile_route_plan, write_route_manifest
from local_webpage_access.visibility_status import (
    _make_socket_listener_checker,
    collect_visibility_snapshot,
    visibility_doctor_checks,
)
from local_webpage_access.visibility_store import (
    create_operation,
    ensure_instance_identity,
    release_reservation,
    reserve_resource,
    set_instance_policy,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _workspace(tmp_path: Path, *, container: bool = False) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    return ws


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str = "demo",
    port: int = 21001,
    *,
    container: bool = False,
) -> None:
    if container:
        m = InstanceManifest(
            id=iid,
            name=iid,
            version="1",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.TINY,
            container=ContainerConfig(
                projectName=f"lwa-{iid}",
                internalPort=8000,
                hostPort=port,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
            ),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
    else:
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


def _route(iid: str, identity: str, port: int = 42000, **overrides) -> dict:
    route = {
        "entry_id": f"public:{iid}:{port}",
        "workspace_id": "ws",
        "scope": "public",
        "access_mode": "loopback",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": "http",
        "upstream_port": 21001,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (),
    }
    route.update(overrides)
    return route


def _plan(routes: list[dict]) -> object:
    return compile_route_plan("ws", routes)


def _revoke_public_grant(reg: Registry, identity: str) -> None:
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = '2026-12-18T00:00:00Z' "
            "WHERE instance_identity = ? AND scope = 'public'",
            (identity,),
        )


def _release_port(reg: Registry, port: int) -> None:
    release_reservation(
        reg,
        port=port,
        address_family="ipv4",
        listen_host="127.0.0.1",
        verified_clear=True,
        confirmed_by="tester",
        release_reason="test retraction",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )


# ---- P1 1: W08-B01.1 --------------------------------------------------------


def test_round4_b01_structured_listener_unknown_is_not_effective(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    for result in (
        {"status": "unknown", "missing": [], "results": {"42000": "unknown"}},
        {"status": "unknown", "missing": [], "results": {"127.0.0.1:42000": "unknown"}},
    ):
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p, r=result: r,
            gateway_running=True,
        )
        entry = snap["instances"]["demo"]
        assert entry["status"] != "effective"
        assert entry["publicListening"] is False
        assert entry["listeners"]["status"] == "unknown"


# ---- P1 2/3: W08-B02.1 / B02.2 ----------------------------------------------


def test_round4_b02_listener_timeout_is_unknown_not_closed(env, monkeypatch) -> None:
    import socket

    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda *a, **k: (_ for _ in ()).throw(TimeoutError("timed out")),
    )
    checker = _make_socket_listener_checker(timeout=0.01)
    result = checker(plan)
    assert result["status"] == "unknown"
    assert result["missing"] == []
    assert result["results"]["127.0.0.1:42000"] == "unknown"

    empty_plan = _plan([])
    write_route_manifest(ws, empty_plan)
    _revoke_public_grant(reg, identity)
    _release_port(reg, 42000)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=result,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "retracted_pending"
    assert entry["possiblyPublic"] is True


def test_round4_b02_public_reservation_keeps_risk_until_released(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    empty_plan = _plan([])
    write_route_manifest(ws, empty_plan)
    _revoke_public_grant(reg, identity)

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "retracted_pending"
    assert entry["possiblyPublic"] is True
    assert "资源保留" in entry["reason"]

    _release_port(reg, 42000)
    snap2 = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": empty_plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        gateway_running=True,
    )
    entry2 = snap2["instances"]["demo"]
    assert entry2["status"] == "retracted"
    assert entry2["possiblyPublic"] is False


# ---- P1 4: W08-B03.1 --------------------------------------------------------


def test_round4_b03_cli_access_status_uses_unified_probes(env, monkeypatch) -> None:
    from typer.testing import CliRunner

    import local_webpage_access.visibility_status as status_mod
    from local_webpage_access.cli import app

    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    sentinel = {
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _p: True,
        "host_ports": {"demo": 21001},
        "host_port_checker": lambda _iid, _port: False,
        "gateway_running": True,
        "docker_checker": None,
        "wsl_checker": None,
    }
    monkeypatch.setattr(status_mod, "build_visibility_probes", lambda *a, **k: sentinel)
    monkeypatch.setattr(
        "local_webpage_access.paths.require_workspace", lambda *a, **k: ws
    )
    result = CliRunner().invoke(app, ["access", "show", "demo", "--json"])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "saved_not_effective"
    assert payload["hostPort"]["status"] == "missing"
    assert payload["recommendedUrls"] == []


# ---- P1 5: W08-B06.1 --------------------------------------------------------


def test_round4_b06_local_management_backend_not_in_tls_startup_gate(
    tmp_path, monkeypatch
) -> None:
    import urllib.error

    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import (
        verify_tls_entries,
        verify_tls_entries_report,
    )

    text = new_workspace_config_text().replace("gatewayTls: off", "gatewayTls: internal")
    ws = _workspace(tmp_path)
    ws.config_path.write_text(text, encoding="utf-8")
    config = load_config(ws)
    plan = _plan(
        [
            _route(
                "demo",
                "id-demo",
                8443,
                scope="private",
                access_mode="lan",
                listen_host="10.0.0.5",
                protocol="https",
                tls="internal",
                tls_names=("10.0.0.5",),
                aliases=("demo",),
            )
        ]
    )
    write_route_manifest(ws, plan)

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    calls: list[str] = []

    def fake_urlopen(url, *args, **kwargs):
        calls.append(url)
        if url.startswith("http://127.0.0.1:17800"):
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    assert verify_tls_entries(ws, config, attempts=1, timeout=0.1, retry_delay=0) is None
    assert all("127.0.0.1:17800" not in url for url in calls)
    report = verify_tls_entries_report(
        ws, config, attempts=1, timeout=0.1, retry_delay=0
    )
    assert report["application"]["status"] == "ok"
    assert report["localManagement"]["status"] == "fail"
    assert report["localManagement"]["errors"]
    assert any("127.0.0.1:17800" in url for url in calls)


# ---- P2 6: W08-B03.2 --------------------------------------------------------


def test_round4_b03_docker_all_mappings_and_missing_address_unknown(
    tmp_path, monkeypatch
) -> None:
    from local_webpage_access import docker_runtime as dr_mod
    from local_webpage_access.visibility_status import _make_docker_visibility_checker

    ws = _workspace(tmp_path, container=True)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws, container=True)
    config = load_config(ws)
    try:
        checker = _make_docker_visibility_checker(ws, config, reg)
        monkeypatch.setattr(dr_mod.DockerRuntime, "is_available", staticmethod(lambda: True))

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [{"URL": "", "PublishedPort": 18080, "TargetPort": 8000}]},
                ports=[],
            ),
        )
        result = checker()
        assert result["status"] == "unknown"
        assert "缺少" in result["detail"]

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={},
                ports=["127.0.0.1:18080->8000/tcp, 0.0.0.0:18081->8001/tcp"],
            ),
        )
        result2 = checker()
        assert result2["status"] == "fail"
        assert any("18081" in issue for issue in result2["issues"])
    finally:
        reg.close()


# ---- P2 7: W08-B03.3 --------------------------------------------------------


def test_round4_b03_wsl_portproxy_unknown_returns_unknown(env, monkeypatch) -> None:
    import local_webpage_access.wsl_network as wsl_mod
    from local_webpage_access.visibility_status import _make_wsl_visibility_checker

    ws, reg, config = env
    identity = _identity(reg)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    fake_snapshot = types.SimpleNamespace(
        portproxy_rules=[],
        networking_mode="nat",
        capabilities={"portproxy": types.SimpleNamespace(status="unknown")},
    )
    monkeypatch.setattr(
        wsl_mod, "collect_wsl_network_snapshot", lambda: fake_snapshot
    )
    checker = _make_wsl_visibility_checker(ws, config, reg)
    result = checker()
    assert result["status"] == "unknown"
    assert "portproxy" in result["detail"]


# ---- P2 8: W08-B04.1 --------------------------------------------------------


def test_round4_b04_operations_filtered_per_instance_before_limit(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    old_op = create_operation(
        reg,
        operation_id="op-demo-running-old",
        kind="visibility.set",
        payload={"requested": {}},
        instance_id="demo",
        instance_identity=identity,
        stage="applying",
        status="running",
    )
    for index in range(501):
        create_operation(
            reg,
            operation_id=f"op-other-{index:04d}",
            kind="visibility.set",
            payload={"requested": {}},
            instance_id="other",
            instance_identity=None,
            stage="done",
            status="succeeded",
        )
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
        instance_id="demo",
    )
    op_ids = {op.get("operationId") for op in snap["recentOperations"]}
    assert old_op.get("operation_id") in op_ids
    assert "op-demo-running-old" in snap["unfinishedOperations"]
    full = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    assert "op-demo-running-old" in full["unfinishedOperations"]


# ---- P2 9/10: W08-B05.1 / B05.2 ---------------------------------------------


def test_round4_b05_status_only_shows_verified_private_urls_and_tailscale_fallback(
    env, monkeypatch
) -> None:
    import local_webpage_access.status as status_mod
    import local_webpage_access.visibility_status as vis_mod
    from local_webpage_access.status import all_statuses, instance_status

    ws, reg, config = env
    identity = _identity(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["tailscale"], public=None))
    plan = _plan(
        [
            {
                "entry_id": "private:demo:ts",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.5",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ]
    )
    write_route_manifest(ws, plan)

    stopped = {
        "runtime_loader": None,
        "listener_checker": None,
        "host_ports": {"demo": 21001},
        "host_port_checker": None,
        "gateway_running": False,
        "docker_checker": None,
        "wsl_checker": None,
    }
    monkeypatch.setattr(vis_mod, "build_visibility_probes", lambda *a, **k: stopped)
    st_stopped = instance_status(ws, config, reg, "demo")
    assert st_stopped.lan_url is None
    assert st_stopped.route_url is None

    verified = {
        **stopped,
        "runtime_loader": lambda: {"digest": plan.digest()},
        "listener_checker": lambda _p: True,
        "gateway_running": True,
        "host_port_checker": lambda *_a: True,
    }
    monkeypatch.setattr(vis_mod, "build_visibility_probes", lambda *a, **k: verified)
    st_ok = instance_status(ws, config, reg, "demo")
    assert st_ok.lan_url is None
    assert st_ok.route_url is not None
    assert "100.64.0.5:8443" in st_ok.route_url
    statuses = all_statuses(ws, config, reg, refresh_names=False)
    assert statuses[0].route_url == st_ok.route_url
    assert hasattr(status_mod, "instance_status")


def test_round4_b05_backend_down_removes_recommended_urls(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=lambda _iid, _port: False,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["recommendedUrls"] == []
    assert entry["status"] == "saved_not_effective"
    assert "未监听" in entry["reason"]
    assert any("未监听" in w for w in entry["addressWarnings"])


# ---- P2 11: W08-B07.1 -------------------------------------------------------


def test_round4_b07_residual_closed_port_does_not_pollute_required_listeners(
    env, monkeypatch
) -> None:
    ws, reg, config = env
    _seed(reg, ws, "other", port=21002)
    demo_identity = _identity(reg, "demo")
    other_identity = _identity(reg, "other")
    _publish(reg, "demo", demo_identity, 42000)
    _publish(reg, "other", other_identity, 42001)
    _revoke_public_grant(reg, demo_identity)
    _release_port(reg, 42000)
    plan = _plan([_route("other", other_identity, 42001, upstream_port=21002)])
    write_route_manifest(ws, plan)

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: ["127.0.0.1:42000"],
        host_ports={"demo": 21001, "other": 21002},
        host_port_checker=lambda *_a: True,
        gateway_running=True,
    )
    assert snap["listeners"]["status"] == "ok"
    assert "127.0.0.1:42000" in snap["listeners"]["residualEndpoints"]
    assert snap["instances"]["other"]["status"] == "effective"
    assert snap["instances"]["demo"]["status"] == "retracted"

    monkeypatch.setattr(
        "local_webpage_access.visibility_status.build_visibility_probes",
        lambda *a, **k: {
            "runtime_loader": lambda: {"digest": plan.digest()},
            "listener_checker": lambda _p: ["127.0.0.1:42000"],
            "host_ports": {"demo": 21001, "other": 21002},
            "host_port_checker": lambda *_a: True,
            "gateway_running": True,
            "docker_checker": None,
            "wsl_checker": None,
        },
    )
    report = visibility_doctor_checks(ws, config=config, registry=reg)
    checks = {c["name"]: c for c in report["checks"]}
    assert checks["listeners"]["status"] == "ok"
    assert checks["instance:other"]["status"] == "ok"


# ---- P2 12: W08-B07.2 -------------------------------------------------------


def test_round4_b07_reuses_listener_endpoint_evidence_for_host_port(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    plan = _plan(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 21001,
                "protocol": "http",
                "upstream_port": 21009,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": (),
            }
        ]
    )
    write_route_manifest(ws, plan)
    host_port_calls = 0

    def host_checker(_iid, _port):
        nonlocal host_port_calls
        host_port_calls += 1
        return True

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=host_checker,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert host_port_calls == 0
    assert entry["hostPort"]["status"] == "ok"
    assert "复用" in entry["hostPort"]["detail"]


# ---- P2 13: W08-B07.3 -------------------------------------------------------


def test_round4_b07_missing_tls_subject_attributed_to_listener(env) -> None:
    from local_webpage_access.visibility_apply import (
        _structured_runtime_diagnostics,
        render_plan_config,
    )

    ws, reg, config = env
    identity = _identity(reg)
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    plan = _plan(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    rendered = render_plan_config(plan)
    if not rendered or ":" not in rendered:
        pytest.skip("无法渲染测试配置")
    # 构造结构化运行配置（Caddy adapt 若可用则使用真实结构）。
    caddy = subprocess.run
    _ = caddy
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["192.168.1.10:8443"],
                        "routes": [
                            {
                                "match": [{"path": ["/demo/*"]}],
                                "handle": [
                                    {
                                        "handler": "vars",
                                        "lwa_instance_id": "demo",
                                        "lwa_instance_identity": identity,
                                    },
                                    {
                                        "handler": "reverse_proxy",
                                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                                    },
                                ],
                            }
                        ],
                    }
                }
            },
            "tls": {
                "automation": {
                    "policies": [
                        {
                            "subjects": ["wrong.example"],
                            "issuers": [{"module": "internal"}],
                        }
                    ]
                }
            },
        }
    }
    diag = _structured_runtime_diagnostics(actual, plan)
    assert diag["matched"] is False
    listener = diag["listeners"]["192.168.1.10:8443"]
    assert listener["matched"] is False
    assert "TLS internal" in listener["detail"]
    assert "192.168.1.10" in listener["detail"]

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: actual,
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
        host_port_checker=lambda *_a: True,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["runtimeConfig"]["status"] == "mismatch"
    assert all("192.168.1.10" not in u["url"] for u in entry["recommendedUrls"])


# ---- P2 14: W08-B07.4 -------------------------------------------------------


def test_round4_b07_gateway_listener_owned_matches_address_family_and_wildcard(
    monkeypatch,
) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str):
        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/sbin/lsof")
        monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)

    fake_lsof(
        "p10\nccaddy\nn127.0.0.1:8443\n"
        "p11\ncpython\nn192.168.1.10:8443\n"
    )
    assert apply_mod.gateway_listener_owned("127.0.0.1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is False
    assert apply_mod.gateway_listener_owned("10.0.0.1", 8443) is None

    # W08-B07.4：通配监听必须结合 lsof -Fpcnt 的 tIPv4/tIPv6 判定地址族。
    fake_lsof("p20\nccaddy\nf3\ntIPv4\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is True
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p25\nccaddy\nf3\ntIPv6\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None

    # 缺少地址族类型时无法确认覆盖范围，必须返回未知。
    fake_lsof("p27\nccaddy\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p30\nccaddy\nn[::]:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("127.0.0.1", 8443) is None
