"""W08 第二轮验收 P2 回归：实例故障隔离、Docker 混合映射、lsof 地址族与失效本机链接。"""

from __future__ import annotations

import types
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
from local_webpage_access.visibility_apply import (
    _withdrawn_listeners_still_open,
    runtime_config_diagnostics,
)
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import compile_route_plan, write_route_manifest
from local_webpage_access.visibility_status import (
    _make_docker_visibility_checker,
    _scope_runtime_evidence_to_routes,
    collect_visibility_snapshot,
)
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    release_reservation,
    reserve_resource,
    set_instance_policy,
)


@pytest.fixture(autouse=True)
def host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host"))


def _seed(reg: Registry, ws: Workspace, iid: str, port: int) -> str:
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
    return str(
        reg._fetchone(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
        )["identity"]
    )


def _private_route(
    iid: str,
    identity: str,
    port: int,
    *,
    protocol: str = "http",
    host: str = "192.168.1.10",
) -> dict:
    route = {
        "entry_id": f"private:{iid}:lan",
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": host,
        "listen_port": port,
        "protocol": protocol,
        "upstream_port": 21001,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (iid,),
    }
    if protocol == "https":
        route.update({"tls": "internal", "tls_names": (host,)})
    return route


def _server(host: str, port: int, iid: str, identity: str) -> dict:
    return {
        "listen": [f"{host}:{port}"],
        "routes": [
            {
                "match": [{"path": [f"/{iid}"]}],
                "handle": [{"handler": "static_response", "status_code": 308}],
            },
            {
                "match": [{"path": [f"/{iid}/*"]}],
                "handle": [
                    {
                        "handler": "vars",
                        "lwa_instance_id": iid,
                        "lwa_instance_identity": identity,
                    },
                    {
                        "handler": "reverse_proxy",
                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                    },
                ],
            },
        ],
    }


def test_w08_b07_history_retracted_port_does_not_pollute_other_instance(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        demo_id = _seed(reg, ws, "demo", 21001)
        other_id = _seed(reg, ws, "other", 21002)
        # demo 曾发布公网 42000，随后撤回授权并释放端口，且端口已关闭。
        reserve_resource(
            reg,
            port=42000,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            instance_identity=demo_id,
            purpose="public",
            reason="test",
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
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoked', updated_at = '2026-12-18T00:00:00Z' "
                "WHERE instance_identity = ? AND scope = 'public'",
                (demo_id,),
            )
        release_reservation(
            reg,
            port=42000,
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
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
        set_instance_policy(reg, "other", InstanceVisibilityPolicy(private=["lan"], public=None))
        plan = compile_route_plan(
            "ws",
            [
                _private_route("demo", demo_id, 18080),
                _private_route("other", other_id, 18081),
            ],
        )
        write_route_manifest(ws, plan)
        actual = {
            "apps": {
                "http": {
                    "servers": {
                        "srv0": _server("192.168.1.10", 18080, "demo", demo_id),
                        "srv1": _server("192.168.1.10", 18081, "other", other_id),
                    }
                }
            }
        }
        listener_result = {
            "192.168.1.10:18080": "ok",
            "192.168.1.10:18081": "ok",
            "127.0.0.1:42000": "missing",
        }
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: actual,
            listener_checker=lambda _plan: listener_result,
            host_ports={"demo": 21001, "other": 21002},
            host_port_checker=lambda *_a: True,
            gateway_running=True,
        )
        assert snap["instances"]["demo"]["status"] == "retracted"
        assert snap["instances"]["demo"]["possiblyPublic"] is False
        assert snap["instances"]["other"]["status"] == "not_published"
        assert snap["instances"]["other"]["possiblyPublic"] is False
        assert snap["instances"]["other"]["runtimeConfig"]["status"] == "matched"
        assert snap["listeners"]["status"] == "ok"
    finally:
        reg.close()


def test_w08_b07_single_instance_tls_fault_does_not_pollute_healthy_instance(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        a_id = _seed(reg, ws, "app-a", 21001)
        b_id = _seed(reg, ws, "app-b", 21002)
        set_instance_policy(reg, "app-a", InstanceVisibilityPolicy(private=["lan"], public=None))
        set_instance_policy(reg, "app-b", InstanceVisibilityPolicy(private=["lan"], public=None))
        plan = compile_route_plan(
            "ws",
            [
                _private_route("app-a", a_id, 18443, protocol="https"),
                _private_route("app-b", b_id, 18444, protocol="https"),
            ],
        )
        write_route_manifest(ws, plan)
        actual = {
            "apps": {
                "http": {
                    "servers": {
                        "srv0": _server("192.168.1.10", 18443, "app-a", a_id),
                        "srv1": _server("192.168.1.10", 18444, "app-b", b_id),
                    }
                },
                "tls": {
                    "automation": {
                        "policies": [
                            {
                                # 故意缺少 app-a 的 192.168.1.10，仅覆盖 app-b 监听。
                                "subjects": ["192.168.1.10"],
                                "issuers": [{"module": "internal"}],
                            }
                        ]
                    }
                },
            }
        }
        # 两个监听使用同一 listen_host 时上面的 subjects 无法区分，改用不同 IP。
        actual["apps"]["http"]["servers"]["srv0"]["listen"] = ["192.168.1.11:18443"]
        actual["apps"]["http"]["servers"]["srv1"]["listen"] = ["192.168.1.12:18444"]
        plan = compile_route_plan(
            "ws",
            [
                _private_route("app-a", a_id, 18443, protocol="https", host="192.168.1.11"),
                _private_route("app-b", b_id, 18444, protocol="https", host="192.168.1.12"),
            ],
        )
        write_route_manifest(ws, plan)
        actual["apps"]["tls"]["automation"]["policies"][0]["subjects"] = ["192.168.1.12"]
        diag = runtime_config_diagnostics(actual, plan)
        assert diag["matched"] is False
        assert diag["unattributableIssues"] == []
        assert diag["listeners"]["192.168.1.11:18443"]["matched"] is False
        assert diag["listeners"]["192.168.1.12:18444"]["matched"] is True
        snap = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: actual,
            listener_checker=lambda _plan: True,
            host_ports={"app-a": 21001, "app-b": 21002},
            host_port_checker=lambda *_a: True,
            gateway_running=True,
        )
        a = snap["instances"]["app-a"]
        b = snap["instances"]["app-b"]
        assert a["runtimeConfig"]["status"] == "mismatch"
        assert all("192.168.1.11" not in u["url"] for u in a["recommendedUrls"])
        assert b["runtimeConfig"]["status"] == "matched"
        assert b["status"] == "not_published"
        assert b["possiblyPublic"] is False
        assert any("192.168.1.12" in u["url"] for u in b["recommendedUrls"])
    finally:
        reg.close()


def test_w08_b03_docker_empty_publishers_falls_back_to_raw_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import docker_runtime as dr_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        from local_webpage_access.models import ContainerConfig

        container_manifest = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.PYTHON,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.TINY,
            container=ContainerConfig(
                projectName="lwa-demo",
                internalPort=8000,
                hostPort=21001,
                composePath="docker/compose.yaml",
                dockerfilePath="docker/Dockerfile",
            ),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        container_manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(container_manifest)
        monkeypatch.setattr(dr_mod.DockerRuntime, "is_available", staticmethod(lambda: True))
        checker = _make_docker_visibility_checker(ws, config, reg)
        mixed = "127.0.0.1:21001->80/tcp, 0.0.0.0:21002->81/tcp"
        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": mixed},
                ports=[],
            ),
        )
        result = checker()
        assert result["status"] == "fail"
        assert any("21002" in issue for issue in result["issues"])
        assert not any("21001" in issue for issue in result["issues"])

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": "80/tcp, 127.0.0.1:21001->80/tcp"},
                ports=[],
            ),
        )
        assert checker()["status"] == "ok"

        monkeypatch.setattr(
            dr_mod.DockerRuntime,
            "status",
            lambda self, iid: types.SimpleNamespace(
                raw={"Publishers": [], "Ports": "garbage"},
                ports=[],
            ),
        )
        assert checker()["status"] == "unknown"
    finally:
        reg.close()


def test_w08_b03_extract_ports_does_not_mask_legacy_ports() -> None:
    from local_webpage_access.docker_runtime import _extract_ports

    mixed = "127.0.0.1:21001->80/tcp, 0.0.0.0:21002->81/tcp"
    assert _extract_ports({"Publishers": [], "Ports": mixed}) == [mixed]
    assert _extract_ports(
        {"Publishers": [{"URL": "127.0.0.1", "PublishedPort": 21001, "TargetPort": 80}]}
    ) == ["127.0.0.1"]


def test_w08_b07_lsof_wildcard_family_and_ambiguous_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str) -> None:
        monkeypatch.setattr(apply_mod.shutil, "which", lambda _name: "/usr/sbin/lsof")
        monkeypatch.setattr(
            apply_mod.subprocess,
            "run",
            lambda *a, **k: types.SimpleNamespace(
                returncode=0, stdout=stdout, stderr=""
            ),
        )

    fake_lsof("p10\nccaddy\nf3\ntIPv4\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is True
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    fake_lsof("p11\nccaddy\nf3\ntIPv6\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("::1", 8443) is True
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None

    fake_lsof("p12\nccaddy\nf3\nn*:8443\n")
    assert apply_mod.gateway_listener_owned("192.168.1.10", 8443) is None
    assert apply_mod.gateway_listener_owned("::1", 8443) is None

    # 撤回核验：通配监听地址族不明时无法确认已关闭，保持 fail-closed。
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo:8443",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": (),
            }
        ],
    )
    monkeypatch.setattr(
        apply_mod,
        "_lsof_listeners_for_port",
        lambda _port: [{"pid": "1", "command": "caddy", "host": "*", "family": 0}],
    )
    monkeypatch.setattr(apply_mod, "listener_socket_state", lambda *_a, **_k: "closed")
    assert apply_mod._withdrawn_listeners_still_open(None, plan, plan) == []  # keep=自身
    empty_plan = compile_route_plan("ws", [])
    residual = _withdrawn_listeners_still_open(None, plan, empty_plan)
    assert len(residual) == 1 and "8443" in residual[0]


def test_w08_b05_stopped_backend_hides_localhost_url(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access import status as status_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", 21001)
        monkeypatch.setattr(
            status_mod,
            "_load_visibility_snapshot_entries",
            lambda *_a, **_k: {
                "demo": {
                    "hostPort": {"port": 21001, "status": "missing"},
                    "recommendedUrls": [],
                    "authorized": {"private": [], "public": None},
                }
            },
        )
        statuses = status_mod.all_statuses(ws, config, reg, refresh_names=False)
        data = statuses[0].to_dict()
        assert data["hostPort"] == 21001
        assert data["localhostUrl"] is None

        monkeypatch.setattr(
            status_mod,
            "_load_visibility_snapshot_entries",
            lambda *_a, **_k: {
                "demo": {
                    "hostPort": {"port": 21001, "status": "ok"},
                    "recommendedUrls": [],
                    "authorized": {"private": [], "public": None},
                }
            },
        )
        data_ok = status_mod.all_statuses(ws, config, reg, refresh_names=False)[0].to_dict()
        assert data_ok["localhostUrl"] == "http://127.0.0.1:21001/"
    finally:
        reg.close()


def test_scope_runtime_evidence_helper_isolates_other_listener() -> None:
    plan_a = compile_route_plan(
        "ws",
        [
            _private_route("app-a", "a", 18443, protocol="https", host="192.168.1.11"),
            _private_route("app-b", "b", 18444, protocol="https", host="192.168.1.12"),
        ],
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": _server("192.168.1.11", 18443, "app-a", "a"),
                    "srv1": _server("192.168.1.12", 18444, "app-b", "b"),
                }
            },
            "tls": {
                "automation": {
                    "policies": [
                        {"subjects": ["192.168.1.12"], "issuers": [{"module": "internal"}]}
                    ]
                }
            },
        }
    }
    diag = runtime_config_diagnostics(actual, plan_a)
    evidence = {"status": "mismatch", "diagnostics": diag, "actual": actual, "detail": diag["detail"]}
    scoped_b = _scope_runtime_evidence_to_routes(evidence, [plan_a.routes[1]])
    assert scoped_b["status"] == "matched"
