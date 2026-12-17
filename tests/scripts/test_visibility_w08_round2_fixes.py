"""W08-1~W08-7（第二轮审计）：状态、核验、只读诊断与运行配置回归测试。"""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path

import pytest

from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.models import (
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
from local_webpage_access.status import instance_status
from local_webpage_access.visibility_apply import (
    _check_loopback_listeners,
    _withdrawn_listeners_still_open,
    gateway_listener_owned,
    runtime_config_diagnostics,
)
from local_webpage_access.visibility_apply import (
    _norm_addr,
    _parse_listen,
    _write_state,
)
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import compile_route_plan, write_route_manifest
from local_webpage_access.visibility_status import (
    _recommended_urls,
    collect_visibility_snapshot,
    visibility_doctor_checks,
)
from local_webpage_access.visibility_store import (
    create_operation,
    ensure_instance_identity,
    reserve_resource,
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


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str = "demo",
    host_port: int = 21001,
    *,
    lan_url: str | None = None,
    route_url: str | None = None,
    desired: DesiredState = DesiredState.STOPPED,
) -> None:
    net = NetworkConfig(hostPort=host_port)
    if lan_url:
        net.lanUrl = lan_url
    if route_url:
        net.routeUrl = route_url
        net.routeMode = "name"
        net.routeHost = "demo"
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port, enabled=True),
        desiredState=desired,
        status=Status.RUNNING if desired == DesiredState.RUNNING else Status.STOPPED,
        network=net,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    reg.set_static_enabled(iid, True)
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
    row = reg._fetchone(
        "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
    )
    return str(row["identity"])


def _publish(
    reg: Registry, iid: str, identity: str, port: int, *, mode: str = "loopback"
) -> None:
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
            private=["lan"], public=PublicGrant(mode=mode, protocol="http")
        ),
        public_binding={
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": port,
        },
    )


def _plan(routes: list[dict]) -> object:
    return compile_route_plan("ws", routes)


def _public_route(
    iid: str, identity: str, port: int, *, upstream: int = 21001, protocol: str = "http"
) -> dict:
    return {
        "entry_id": f"public:{iid}:{port}",
        "workspace_id": "ws",
        "scope": "public",
        "access_mode": "loopback",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": protocol,
        "upstream_port": upstream,
        "instance_id": iid,
        "instance_identity": identity,
        "aliases": (),
    }


# ---- W08-1 ------------------------------------------------------------------


def test_w08_1_status_hides_stale_manifest_urls_and_derives_private_route(
    env, monkeypatch
) -> None:
    ws, reg, config = env
    _seed(
        reg,
        ws,
        lan_url="http://192.168.99.99:21001",
        route_url="http://192.168.99.99:8080/demo/",
    )
    st = instance_status(ws, config, reg, "demo")
    assert st.lan_url is None
    assert st.route_url is None

    identity = _identity(reg)
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None)
    )
    plan = _plan(
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "10.0.0.5",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("10.0.0.5",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    import local_webpage_access.status as status_mod

    monkeypatch.setattr(
        status_mod,
        "_load_visibility_snapshot_entries",
        lambda *_a, **_k: {
            "demo": {
                "managed": True,
                "recommendedUrls": [
                    {
                        "kind": "private-lan",
                        "url": "https://10.0.0.5:8443/demo/",
                    }
                ],
            }
        },
    )
    st2 = instance_status(ws, config, reg, "demo")
    assert st2.lan_url is not None and st2.lan_url.startswith("https://10.0.0.5:8443/")
    assert st2.route_url == st2.lan_url
    assert "192.168.99.99" not in st2.route_url


def test_w08_1_review_access_ignores_stale_urls_and_reports_retraction(env, monkeypatch) -> None:
    import local_webpage_access.access as access_mod
    from local_webpage_access.access import UrlProbe, review_access

    ws, reg, config = env
    _seed(
        reg,
        ws,
        desired=DesiredState.RUNNING,
        lan_url="http://192.168.99.99:21001",
        route_url="http://192.168.99.99:8080/demo/",
    )
    identity = _identity(reg)
    # 清单残留公开路由但授权已撤销 → 未授权残留，必须提示撤回未完成
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    probed: list[str] = []

    def fake_get(url: str, **kwargs):
        probed.append(url)
        return UrlProbe(url=url, status_code=200, content_length=10, ok=True)

    monkeypatch.setattr(access_mod, "_http_get", fake_get)
    report = review_access(ws, config, reg)
    rep = report.instances[0]
    assert rep.lan_url is None
    assert rep.route_url is None
    assert all("192.168.99.99" not in url for url in probed)
    assert any("retracted_pending" in f for f in rep.findings)


def test_w08_1_doctor_runs_visibility_checks(env) -> None:
    from local_webpage_access.doctor import run_doctor

    ws, reg, config = env
    report = run_doctor(ws, config)
    names = {c.name for c in report.checks}
    assert "visibility_model" in names
    assert "management_tls" in names
    assert "reservations" in names
    assert "instance:demo" in names


# ---- W08-2 ------------------------------------------------------------------


def test_w08_2_pending_and_revoking_public_grants_are_not_effective(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'pending' WHERE scope = 'public'"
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
    assert all(u["kind"] == "loopback" for u in entry["recommendedUrls"])
    assert entry["possiblyPublic"] is True

    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoking' WHERE scope = 'public'"
        )
    snap2 = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
    )
    entry2 = snap2["instances"]["demo"]
    assert entry2["status"] != "effective"
    assert entry2["status"] in ("retracted_pending", "residual_public", "unknown")
    assert all(u["kind"] == "loopback" for u in entry2["recommendedUrls"])


def test_w08_2_deleted_identity_and_failed_revoke_are_risky(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET state = 'deleted' WHERE instance_id = 'demo'"
        )
    plan = _plan([_public_route("demo", identity, 42000)])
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
    assert entry["status"] != "effective"
    assert entry["possiblyPublic"] is True
    assert all(u["kind"] != "public-loopback" for u in entry["recommendedUrls"])

    # 失败撤回操作：即使无活动授权也不得判为未发布
    ws2 = _workspace(env[0].root.parent / "ws2")
    reg2 = Registry(ws2.db_path)
    reg2.open()
    try:
        _seed(reg2, ws2)
        iid2 = _identity(reg2)
        create_operation(
            reg2,
            operation_id="op-fail",
            kind="visibility.set",
            payload={
                "requested": {"public": {"mode": "loopback", "protocol": "http"}},
                "public_binding": {
                    "listen_host": "127.0.0.1",
                    "listen_port": 42000,
                },
            },
            instance_id="demo",
            instance_identity=iid2,
            stage="withdraw_failed",
            status="failed",
        )
        snap2 = collect_visibility_snapshot(
            ws2, config=load_config(ws2), registry=reg2
        )
        e2 = snap2["instances"]["demo"]
        assert e2["status"] != "not_published"
        assert e2["status"] == "retract_failed"
        assert e2["possiblyPublic"] is True
    finally:
        reg2.close()


# ---- W08-3 ------------------------------------------------------------------


@pytest.mark.parametrize("verifier", [None, False, {"status": "unknown"}, "unknown"])
def test_w08_3_uncertain_listener_evidence_never_effective(env, verifier) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _plan([_public_route("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: verifier,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] != "effective"
    assert entry["publicListening"] is False


# ---- W08-5 ------------------------------------------------------------------


def test_w08_5_listen_parsing_ipv6_and_remote_range_per_branch() -> None:
    assert _parse_listen("tcp/127.0.0.1:80") == "127.0.0.1:80"
    assert _parse_listen("tcp6/[0:0:0:0:0:0:0:1]:80") == "[::1]:80"
    assert _parse_listen("tcp4/0.0.0.0:443") == "0.0.0.0:443"
    assert _norm_addr("0:0:0:0:0:0:0:1", 80) == "[::1]:80"

    plan = _plan(
        [
            {
                "entry_id": "private:demo",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv6",
                "listen_host": "::1",
                "listen_port": 8443,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("a", "b"),
                "allowed_sources": ("192.168.1.0/24",),
            }
        ]
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["tcp6/[0:0:0:0:0:0:0:1]:8443"],
                        "routes": [
                            {
                                "match": [{"remote_ip": {"ranges": ["192.168.1.0/24"]}}],
                                "handle": [
                                    {"match": [{"path": ["/a/*"]}], "handle": [
                                        {"handler": "vars", "lwa_instance_id": "demo", "lwa_instance_identity": "id-demo"},
                                        {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]},
                                    ]},
                                    {"match": [{"path": ["/a"]}], "handle": [{"handler": "static_response", "status_code": 308}]},
                                ],
                            },
                            {
                                "handle": [
                                    {"match": [{"path": ["/b/*"]}], "handle": [
                                        {"handler": "vars", "lwa_instance_id": "demo", "lwa_instance_identity": "id-demo"},
                                        {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]},
                                    ]},
                                    {"match": [{"path": ["/b"]}], "handle": [{"handler": "static_response", "status_code": 308}]},
                                ],
                            },
                        ],
                    }
                }
            }
        }
    }
    diag = runtime_config_diagnostics(actual, plan)
    assert diag["matched"] is False
    assert "来源限制" in diag["detail"]


def test_w08_5_listener_ownership_and_residual_wildcard(monkeypatch) -> None:
    import local_webpage_access.visibility_apply as apply_mod

    def fake_lsof(stdout: str):
        def fake_run(*args, **kwargs):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=stdout, stderr="")

        monkeypatch.setattr(apply_mod.shutil, "which", lambda name: "/usr/sbin/lsof")
        monkeypatch.setattr(apply_mod.subprocess, "run", fake_run)

    fake_lsof("p10\ncnginx\nn127.0.0.1:42000\n")
    assert gateway_listener_owned("127.0.0.1", 42000) is False
    fake_lsof("p11\nccaddy\nn127.0.0.1:42000\n")
    assert gateway_listener_owned("127.0.0.1", 42000) is True

    plan = _plan(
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
                "instance_identity": "id-demo",
                "aliases": (),
            }
        ]
    )

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(apply_mod.socket, "create_connection", lambda *a, **k: _Conn())
    monkeypatch.setattr(apply_mod, "gateway_listener_owned", lambda h, p: False)
    assert _check_loopback_listeners(plan) == ["127.0.0.1:42000"]

    monkeypatch.setattr(
        apply_mod,
        "_lsof_listeners_for_port",
        lambda port: [
            {"pid": "1", "command": "docker-proxy", "host": "0.0.0.0", "port": port}
        ],
    )
    residual = _withdrawn_listeners_still_open(plan, plan, _plan([]))
    assert any("docker-proxy" in item for item in residual)


# ---- W08-7 ------------------------------------------------------------------


def test_w08_7_public_recommended_url_uses_route_protocol() -> None:
    urls = _recommended_urls(
        {
            "loopbackUrl": None,
            "routes": [
                {
                    "scope": "public",
                    "listenHost": "127.0.0.1",
                    "listenPort": 42000,
                    "protocol": "https",
                    "accessMode": "public",
                }
            ],
        }
    )
    assert urls[0]["url"].startswith("https://")
    assert urls[0]["note"].endswith("实际协议 https")
    assert not urls[0]["note"].endswith("实际协议 http")


def test_w08_7_failed_apply_with_mismatched_public_route_flags_possible_public(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    # 清单中的公开路由与授权绑定端口不一致 → matching_route=False 但仍有公开路由
    plan = _plan([_public_route("demo", identity, 42001)])
    write_route_manifest(ws, plan)
    _write_state(ws, {"status": "rolled_back", "stage": "rolled_back", "error": "x"})
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        gateway_running=True,
        host_port_checker=lambda *a, **k: True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "saved_not_effective"
    assert entry["possiblyPublic"] is True


def test_w08_7_doctor_false_platform_checkers_are_fail(env) -> None:
    ws, reg, config = env
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        docker_checker=lambda: False,
        wsl_checker=lambda: False,
    )
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["docker_publish"]["status"] == "fail"
    assert checks["wsl_publish"]["status"] == "fail"


# ---- W08-6 ------------------------------------------------------------------


def test_w08_6_readonly_open_does_not_migrate_or_create_wal(tmp_path) -> None:
    ws = _workspace(tmp_path)
    ws.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ws.db_path))
    try:
        conn.execute(
            "CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (1, 'seed')")
        conn.commit()
    finally:
        conn.close()
    reg = Registry(ws.db_path)
    reg.open_readonly(immutable=True)
    try:
        version = reg._fetchone("SELECT MAX(version) AS v FROM schema_version")["v"]
    finally:
        reg.close()
    assert version == 1
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    assert not ws.db_path.with_name(ws.db_path.name + "-shm").exists()


def test_w08_6_status_cli_new_model_does_not_sync_or_refresh_names(env, monkeypatch) -> None:
    from typer.testing import CliRunner

    import local_webpage_access.cli.status as status_cli
    import local_webpage_access.importer as importer
    import local_webpage_access.status as status_mod

    ws, reg, config = env
    reg.close()
    monkeypatch.setenv("LWA_WORKSPACE", str(ws.root))
    monkeypatch.setattr(
        status_mod, "sync_status", lambda *a, **k: pytest.fail("只读 status 不得 sync_status")
    )
    monkeypatch.setattr(
        importer,
        "refresh_display_name_from_homepage",
        lambda *a, **k: pytest.fail("只读 status 不得回写 manifest 名称"),
    )
    monkeypatch.setattr(status_cli, "open_workspace_registry", lambda: pytest.fail("不得写打开"))
    from local_webpage_access.cli import app

    result = CliRunner().invoke(app, ["--workspace", str(ws.root), "status"])
    assert result.exit_code == 0, result.output
