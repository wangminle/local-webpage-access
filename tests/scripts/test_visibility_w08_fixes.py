"""W08-B01~B07：状态真实性、残留公网安全、统一核验与性能回归测试。"""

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
from local_webpage_access.ports import build_network_entry
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_apply import _write_state
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy, PublicGrant
from local_webpage_access.visibility_routes import (
    compile_route_plan,
    write_route_manifest,
)
from local_webpage_access.visibility_status import (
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


def _seed(reg: Registry, iid: str = "demo", host_port: int = 21001) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=["lan"])


def _workspace(tmp_path: Path, *, config_text: str | None = None) -> Workspace:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(config_text or new_workspace_config_text(), encoding="utf-8")
    return ws


@pytest.fixture()
def env(tmp_path: Path):
    ws = _workspace(tmp_path)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg)
    yield ws, reg, load_config(ws)
    reg.close()


def _identity(reg: Registry, iid: str = "demo") -> str:
    row = reg._fetchone(
        "SELECT identity FROM visibility_identities WHERE instance_id = ?", (iid,)
    )
    return str(row["identity"])


def _publish(reg: Registry, iid: str, identity: str, port: int) -> None:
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


def _public_plan(entries: list[tuple[str, str, int]]) -> object:
    routes = []
    for iid, identity, port in entries:
        routes.append(
            {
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
        )
    return compile_route_plan("ws", routes)


# ---- B01 --------------------------------------------------------------------


def test_b01_missing_runtime_verification_never_effective_and_outlet_needs_evidence(tmp_path) -> None:
    text = new_workspace_config_text().replace(
        "outlet:\n    enabled: false", "outlet:\n    enabled: true"
    )
    ws = _workspace(tmp_path, config_text=text)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg)
        config = load_config(ws)
        identity = _identity(reg)
        _publish(reg, "demo", identity, 42000)
        plan = _public_plan([("demo", identity, 42000)])
        write_route_manifest(ws, plan)

        # 仅 listener 通过，缺少运行配置核实 → 不能生效
        snap = collect_visibility_snapshot(
            ws, config=config, registry=reg
        )
        entry = snap["instances"]["demo"]
        assert entry["status"] == "unknown"
        assert entry["runtimeConfig"]["verified"] is False
        assert entry["publicListening"] is False
        assert snap["outlet"]["publicListening"] is False
        assert snap["outlet"]["publicListeningStatus"] == "unknown"

        # 网关进程未运行 → 未运行，不能生效
        snap_down = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p: True,
            gateway_running=False,
        )
        assert snap_down["instances"]["demo"]["status"] == "gateway_not_running"
        assert snap_down["outlet"]["publicListening"] is False
        assert snap_down["outlet"]["publicListeningStatus"] == "not_running"

        # 有监听证据才允许 outlet.publicListening=true
        snap_ok = collect_visibility_snapshot(
            ws,
            config=config,
            registry=reg,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p: True,
            gateway_running=True,
        )
        assert snap_ok["instances"]["demo"]["status"] == "effective"
        assert snap_ok["outlet"]["publicListening"] is True
        assert snap_ok["outlet"]["publicListeningStatus"] == "listening"
    finally:
        reg.close()


# ---- B02 --------------------------------------------------------------------


def test_b02_block_reuse_without_grant_is_not_not_published(env) -> None:
    ws, reg, config = env
    _write_state(ws, {"status": "unknown", "stage": "rollback_failed", "block_reuse": True})
    snap = collect_visibility_snapshot(ws, config=config, registry=reg)
    entry = snap["instances"]["demo"]
    assert entry["status"] != "not_published"
    assert entry["possiblyPublic"] is True


def test_b02_listener_check_exception_with_grant_is_not_effective(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)

    def broken_listener(_plan):
        raise RuntimeError("socket probe denied")

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=broken_listener,
        gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "unknown"
    assert entry["possiblyPublic"] is True
    assert "socket probe denied" in entry["reason"]


def test_b02_doctor_treats_explicit_false_listener_as_fail(env) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    report = visibility_doctor_checks(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: False,
        docker_checker=lambda: "docker unavailable",
        wsl_checker=lambda: "wsl unavailable",
    )
    checks = {item["name"]: item for item in report["checks"]}
    assert checks["listeners"]["status"] == "fail"
    assert report["overall"] == "fail"


# ---- B04 --------------------------------------------------------------------


def test_b04_recent_operations_query_filter_redaction_and_error(env, monkeypatch) -> None:
    ws, reg, config = env
    identity = _identity(reg)
    create_operation(
        reg,
        operation_id="op-a",
        kind="visibility.set",
        payload={"x": 1},
        instance_id="demo",
        instance_identity=identity,
        stage="previewed",
        status="succeeded",
    )
    create_operation(
        reg,
        operation_id="op-b",
        kind="visibility.set",
        payload={"x": 2},
        instance_id="demo",
        instance_identity=identity,
        stage="failed",
        status="failed",
    )
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_operations SET error_json = ? WHERE operation_id = 'op-b'",
            ('{"message": "failed Bearer abcdefghijklmnop token=secret"}',),
        )
    snap = collect_visibility_snapshot(
        ws, config=config, registry=reg, instance_id="demo", recent_operations_limit=1
    )
    assert snap["recentOperationsStatus"]["status"] == "ok"
    assert len(snap["recentOperations"]) == 1
    assert snap["recentOperations"][0]["operationId"] == "op-b"
    error_text = str(snap["recentOperations"][0]["error"])
    assert "abcdefghijklmnop" not in error_text
    assert "secret" not in error_text

    # 其他实例过滤为空，且不落入 N+1 误判
    other = collect_visibility_snapshot(
        ws, config=config, registry=reg, instance_id="other"
    )
    assert other["recentOperations"] == []
    assert other["recentOperationsStatus"]["status"] == "ok"

    # 查询失败必须明确 unavailable，而非静默空列表
    import local_webpage_access.visibility_status as status_mod

    monkeypatch.setattr(
        status_mod,
        "list_operations",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db locked")),
    )
    failed = collect_visibility_snapshot(ws, config=config, registry=reg)
    assert failed["recentOperations"] == []
    assert failed["recentOperationsStatus"]["status"] == "unavailable"
    assert "db locked" in failed["recentOperationsError"]


# ---- B05 --------------------------------------------------------------------


def test_b05_loopback_backend_has_no_lan_direct_url_and_revoked_links_hidden(env) -> None:
    ws, reg, config = env
    assert config.instanceBindHost == "127.0.0.1"
    assert config.visibility is not None
    entry = build_network_entry(
        config, 21001, path_alias="demo", lan_ip="192.168.1.10"
    )
    assert entry["lanUrl"] is None
    assert entry["routeUrl"] == "http://192.168.1.10:8080/demo/"
    no_alias = build_network_entry(config, 21001, lan_ip="192.168.1.10")
    assert no_alias["lanUrl"] is None

    identity = _identity(reg)
    _publish(reg, "demo", identity, 42000)
    plan = _public_plan([("demo", identity, 42000)])
    write_route_manifest(ws, plan)
    # 无活动公网授权后，即使旧公开路由仍在清单，也不得推荐公开链接
    set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"], public=None))
    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=lambda: {"digest": plan.digest()},
        listener_checker=lambda _p: True,
        host_ports={"demo": 21001},
    )
    urls = snap["instances"]["demo"]["recommendedUrls"]
    assert [u["kind"] for u in urls] == ["loopback"]
    assert all("42000" not in u["url"] for u in urls)


# ---- B06 --------------------------------------------------------------------


def _tls_workspace(tmp_path: Path, *, management_scope: str = "local") -> Workspace:
    text = new_workspace_config_text()
    text = text.replace("gatewayTls: off", "gatewayTls: internal")
    if management_scope == "lan":
        text = text.replace(
            "    scope: local\n",
            "    scope: lan\n    networks:\n      - 192.168.1.0/24\n",
        )
    else:
        text = text.replace("scope: local", f"scope: {management_scope}")
    return _workspace(tmp_path, config_text=text)


def _route_plan_from_raw(routes: list[dict]) -> object:
    return compile_route_plan("ws", routes)


def test_b06_local_management_checks_local_backend_not_9443(tmp_path, monkeypatch) -> None:
    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="local")
    config = load_config(ws)
    plan = _route_plan_from_raw(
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
                "aliases": ("demo",),
            }
        ]
    )
    write_route_manifest(ws, plan)
    calls: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(url, *args, **kwargs):
        calls.append(url)
        return _Resp()

    monkeypatch.setattr(probe_mod, "urlopen_direct", fake_urlopen)
    report = verify_tls_entries_report(ws, config, attempts=1, timeout=0.1, retry_delay=0)
    assert report["management"]["status"] == "ok"
    assert report["application"]["status"] == "ok"
    assert all(":9443" not in url for url in calls)
    assert any("127.0.0.1:17800" in url for url in calls)
    assert any("https://10.0.0.5:8443/demo/" in url for url in calls)
    assert report["errors"] == []


def test_b06_management_and_app_https_separate_and_cert_name_checked(tmp_path, monkeypatch) -> None:
    import local_webpage_access.probe as probe_mod
    from local_webpage_access.gateway_service import verify_tls_entries_report

    ws = _tls_workspace(tmp_path, management_scope="lan")
    config = load_config(ws)
    plan = _route_plan_from_raw(
        [
            {
                "entry_id": "management:lan:192.168.1.10",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("192.168.1.10",),
                "hosts": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 17800,
                "source": "workspace.management",
            },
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
                "tls_names": ("wrong.example",),
                "upstream_port": 21001,
                "instance_id": "demo",
            },
        ]
    )
    write_route_manifest(ws, plan)
    calls: list[str] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        probe_mod, "urlopen_direct", lambda url, *a, **k: (calls.append(url) or _Resp())
    )
    report = verify_tls_entries_report(ws, config, attempts=1, timeout=0.1, retry_delay=0)
    assert report["management"]["status"] == "ok"
    assert any("https://192.168.1.10:9443/api/health" == url for url in calls)
    # 应用入口证书名称不覆盖地址 → 应用分组失败，不影响管理面分组结论
    assert report["application"]["status"] == "fail"
    assert any("证书名称" in e for e in report["application"]["errors"])
    assert any("证书名称" in e for e in report["errors"])


# ---- B07 --------------------------------------------------------------------


def test_b07_shared_single_probe_and_per_instance_fault_isolation(env, monkeypatch) -> None:
    ws, reg, config = env
    _seed(reg, "other", host_port=21002)
    identity = _identity(reg, "demo")
    other_identity = _identity(reg, "other")
    _publish(reg, "demo", identity, 42001)
    _publish(reg, "other", other_identity, 42002)
    plan = _public_plan(
        [
            ("demo", identity, 42001),
            ("other", other_identity, 42002),
        ]
    )
    write_route_manifest(ws, plan)

    loader_calls = 0
    listener_calls = 0
    list_op_calls = 0
    import local_webpage_access.visibility_status as status_mod

    original_list_operations = status_mod.list_operations

    def counting_list_ops(*args, **kwargs):
        nonlocal list_op_calls
        list_op_calls += 1
        return original_list_operations(*args, **kwargs)

    monkeypatch.setattr(status_mod, "list_operations", counting_list_ops)

    def loader():
        nonlocal loader_calls
        loader_calls += 1
        return {"digest": plan.digest()}

    def listener(_plan):
        nonlocal listener_calls
        listener_calls += 1
        # 仅 other 实例监听缺失；demo 仍应核实生效
        return ["127.0.0.1:42002"]

    snap = collect_visibility_snapshot(
        ws,
        config=config,
        registry=reg,
        runtime_loader=loader,
        listener_checker=listener,
        host_ports={"demo": 21001, "other": 21002},
    )
    assert loader_calls == 1
    assert listener_calls == 1
    # W08-B04.1：按实例过滤查询 + 独立未完成操作查询，不再全局一次截断 500。
    assert list_op_calls >= 1
    assert snap["instances"]["demo"]["status"] == "effective"
    assert snap["instances"]["other"]["status"] == "saved_not_effective"
    assert snap["instances"]["other"]["listeners"]["missing"] == ["127.0.0.1:42002"]