"""第五轮 W06/W07 缺陷回归：私网可见性与公网发布全链路修复验证。"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import typer
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from local_webpage_access import access as access_mod
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_gateway_adapter as adapter_mod
from local_webpage_access import visibility_publish as publish_mod
from local_webpage_access.cli import app as cli_app
from local_webpage_access.cli import access as access_cli
from local_webpage_access.config import (
    Config,
    PortPool,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.lan_network import _netmask_prefix, _prefix_network
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.manager_visibility_routes import (
    _error_response,
    visibility_error_status,
)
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
from local_webpage_access.tailscale_network import _runtime_markers
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    _default_probe,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    ManagementPolicy,
    OutletPolicy,
    VisibilityBlockedError,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_publish import (
    apply_outlet_change,
    apply_publish,
    preflight_public_checks,
    preview_outlet_change,
    preview_publish,
    preview_revoke_public,
    revoke_public_instance,
    switch_public_mode,
)
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    compile_route_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
    render_public_routes,
    validate_route_plan,
)
from local_webpage_access.visibility_service import (
    publish_public_visibility,
)
from local_webpage_access.visibility_sources import tailscale_path_evidence
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_grants,
    list_operations,
    reserved_ports,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str,
    *,
    host_port: int = 21001,
    private: list[str] | None = None,
) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid.title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(
        reg, iid, default_private=list(private) if private is not None else ["lan"]
    )


def _candidate(address: str = "192.168.1.10", prefixlen: int = 24) -> dict[str, Any]:
    network = None
    if prefixlen == 24:
        network = "192.168.1.0/24"
    return {
        "interface": "eth0",
        "address": address,
        "prefixlen": prefixlen,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _route(
    entry_id: str,
    *,
    scope: str = "private",
    alias: str | None = "demo",
    port: int = 8443,
    listen_host: str = "192.168.1.10",
    protocol: str = "https",
    tls: str = "internal",
    identity: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": scope,
        "access_mode": "lan",
        "address_family": "ipv6" if ":" in listen_host else "ipv4",
        "listen_host": listen_host,
        "listen_port": port,
        "protocol": protocol,
        "tls": tls,
        "tls_names": (listen_host,),
        "upstream_port": 21001,
        "instance_id": entry_id.split(":")[-1],
        "instance_identity": identity or f"id-{entry_id}",
        **overrides,
    }
    if alias is not None:
        entry["aliases"] = (alias,)
    return entry


class _FakeGateway:
    def __init__(self, *, listener_closed: bool = True) -> None:
        self.listener_closed = listener_closed
        self.calls: list[dict[str, Any]] = []
        self.rolled_back: list[dict[str, Any]] = []
        self.sync_calls: list[int] = []
        self.fail = False

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("injected gateway failure")
        self.calls.append(dict(plan))
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        self.rolled_back.append(dict(plan))
        return {"ok": True, "verified": True, "rolledBack": True}

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_closed

    def sync_workspace_routes(self) -> dict[str, Any]:
        self.sync_calls.append(1)
        return {"ok": True}


# ---- W06-1 ---------------------------------------------------------------


def test_w06_1_management_local_keeps_app_lan_networks_and_rejects_fake_verify(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22100, end=22120),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        private_routes = [r for r in plan.by_scope("private") if r.instance_id == "demo"]
        assert private_routes, plan.warnings
        assert private_routes[0].listen_host == "192.168.1.10"
        assert private_routes[0].allowed_sources == ("192.168.1.0/24",)

        # 目标声明了 LAN 私网但当前清单没有对应私网路由：verify 必须失败而非误报。
        local_only = compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "local:demo",
                    "workspace_id": "ws",
                    "scope": "local",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 21001,
                    "protocol": "http",
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "serve": "static",
                    "root": str(tmp_path),
                }
            ],
        )
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter._applied = {"op": local_only}
        adapter._apply_errors = {}
        monkeypatch_state = {
            "status": "verified",
            "applied_digest": local_only.digest(),
            "block_reuse": False,
        }
        orig = adapter_mod.read_apply_state
        try:
            adapter_mod.read_apply_state = lambda _ws: dict(monkeypatch_state)
            verdict = adapter.verify_visibility(
                {
                    "operation_id": "op",
                    "instance_id": "demo",
                    "target_policy": {"private": ["lan"]},
                },
                {"ok": True, "targetsVerified": True},
            )
        finally:
            adapter_mod.read_apply_state = orig
        assert verdict["ok"] is False
    finally:
        reg.close()


# ---- W06-2 ---------------------------------------------------------------


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_w06_2_multiple_https_hostless_sites_keep_all_internal_tls_subjects(
    tmp_path: Path,
) -> None:
    entries = [
        _route(
            "private:lan:a:ipv4:192.168.1.10:9443:a",
            alias="a",
            listen_host="192.168.1.10",
            allowed_sources=("192.168.1.0/24",),
        ),
        _route(
            "private:lan:b:ipv4:100.64.0.8:9443:b",
            alias="b",
            listen_host="100.64.0.8",
            allowed_sources=("100.64.0.0/10",),
        ),
    ]
    plan = compile_route_plan("ws", entries)
    text = render_plan_config(plan)
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(text, encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    actual = json.loads(adapted.stdout)
    policies = actual["apps"]["tls"]["automation"]["policies"]
    covered: set[str] = set()
    for policy in policies:
        if any(i.get("module") == "internal" for i in policy.get("issuers") or []):
            covered.update(policy.get("subjects") or [])
    assert {"192.168.1.10", "100.64.0.8"} <= covered
    ok, detail = apply_mod.runtime_config_matches(actual, plan)
    assert ok is True, detail
    # 运行配置缺少前序主体时也必须被核实拒绝。
    broken = json.loads(adapted.stdout)
    broken["apps"]["tls"]["automation"]["policies"] = [
        {
            "subjects": ["100.64.0.8"],
            "issuers": [{"module": "internal"}],
        }
    ]
    ok2, detail2 = apply_mod.runtime_config_matches(broken, plan)
    assert ok2 is False and "TLS internal" in detail2


# ---- W06-3 ---------------------------------------------------------------


def test_w06_3_new_model_sync_skips_reload_when_plan_digest_matches_and_refreshes_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = load_config(ws)
        plan = compile_workspace_routes_from_state(ws, cfg, reg)

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        called: list[int] = []
        monkeypatch.setattr(
            "local_webpage_access.static_gateway.StaticGateway", _Static
        )
        monkeypatch.setattr(
            apply_mod,
            "read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        monkeypatch.setattr(
            apply_mod,
            "apply_route_plan",
            lambda _gateway, _plan: called.append(1) or {"ok": True},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert reloaded is False and error is None and called == []

        # 摘要不一致（状态未核实）时 HTTP 新模型也应触发同步。
        monkeypatch.setattr(apply_mod, "read_apply_state", lambda _ws: {"status": "failed"})
        reloaded2, error2 = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert reloaded2 is True and error2 is None and called == [1]

        # 旧入口 sync_caddy_tls_bind 在新模型（即使 HTTP/无 LAN IP）走同一同步。
        monkeypatch.setattr(
            access_mod,
            "sync_visibility_model_routes",
            lambda *_a, **_k: (True, None),
        )
        assert access_mod.sync_caddy_tls_bind(ws, cfg, None) == (True, None)

        # 网络刷新在无 LAN IP 时也必须调用新模型同步。
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_ip", lambda _cfg: None
        )
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_resolution",
            lambda _cfg: type("R", (), {"reason": "no_lan", "probe_address": None})(),
        )
        report = access_mod.refresh_network_entries(ws, cfg, reg)
        assert report.caddy_reloaded is True
    finally:
        reg.close()


# ---- W06-4 ---------------------------------------------------------------


def test_w06_4_lan_mask_parsing_rejects_zero_and_overwide_masks() -> None:
    assert _prefix_network("192.168.1.10", 0) is None
    assert _prefix_network("192.168.1.10", 33) is None
    assert _prefix_network("192.168.1.10", 24) == "192.168.1.0/24"
    assert _netmask_prefix("0xffffff00") == 24
    assert _netmask_prefix("255.255.255.0") == 24
    assert _netmask_prefix("0x100000000") is None
    assert _netmask_prefix("0x00000000") is None
    assert _netmask_prefix("0xffff00ff") is None


# ---- W06-5 ---------------------------------------------------------------


def test_w06_5_tailscale_user_space_and_container_snapshots_fail_closed() -> None:
    markers = _runtime_markers({"TUN": False})
    assert markers["userSpace"] is True and markers["runtimePath"] == "user_space"
    base = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": None,
    }
    user_space = tailscale_path_evidence({**base, **markers}, platform="macos")
    assert user_space.allowed is False
    assert user_space.invalid_reason == "user_space_unverified"
    container_markers = _runtime_markers({"TUN": True})
    container_markers["container"] = True
    container_markers["runtimePath"] = "container"
    container = tailscale_path_evidence({**base, **container_markers}, platform="macos")
    assert container.allowed is False
    assert container.invalid_reason == "path_container"


# ---- W06-6 ---------------------------------------------------------------


def test_w06_6_private_port_is_persistent_registered_os_aware_and_respects_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22110, end=22120),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        # 模拟操作系统占用除 22113 外的所有池端口；分配器必须跳过占用端口。
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: port != 22113,
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route = [r for r in plan.by_scope("private") if r.instance_id == "demo"][0]
        assert route.listen_port == 22113
        assert reg.port_owner(22113) == "demo"
        assert 22113 in reg.allocated_ports()
        # 持久映射：再次编译（且增删邻实例）端口不漂移，即使 OS 探测此时都忙。
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: True,
        )
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route2 = [r for r in plan2.by_scope("private") if r.instance_id == "demo"][0]
        assert route2.listen_port == 22113
        # 管理员默认端口即使在池内也不得分配为私网专用端口。
        cfg_admin = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=2015, end=2025),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: False,
        )
        plan_admin = compile_workspace_routes_from_state(
            ws, cfg_admin, reg, lan_evidence=[_candidate()]
        )
        admin_route = [r for r in plan_admin.by_scope("private") if r.instance_id == "demo"][0]
        assert admin_route.listen_port != 2019
    finally:
        reg.close()


# ---- W06-7 ---------------------------------------------------------------


def test_w06_7_probes_accept_app_statuses_and_never_follow_redirect_or_proxy() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/ok")
                self.end_headers()
                return
            if self.path == "/auth":
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        auth = {"url": f"http://127.0.0.1:{port}/auth", "accept_any_status": True}
        assert _default_probe(auth) is True
        assert _default_probe({**auth, "accept_any_status": False}) is False
        assert _default_probe({**auth, "accepted_statuses": [401]}) is True
        redirect = {"url": f"http://127.0.0.1:{port}/redirect", "expected_status": 200}
        assert _default_probe(redirect) is False
        assert _default_probe({**redirect, "accepted_statuses": [302]}) is True
    finally:
        server.shutdown()
        server.server_close()


# ---- W06-8 ---------------------------------------------------------------


def test_w06_8_private_listener_alias_exclusivity_and_identity_scoped_grants(
    tmp_path: Path,
) -> None:
    no_alias_a = _route(
        "private:a",
        alias=None,
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
    )
    plan_two = compile_route_plan("ws", [no_alias_a])
    # 两条无别名私网条目共享同一监听（同 IP/端口）必须被拒绝。
    dup = _route(
        "private:c",
        alias=None,
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    dup = {**dup, "access_mode": "lan"}
    from local_webpage_access.visibility_routes import RoutePlan

    dup_route = RoutePlan.from_dict({"workspace_id": "ws", "routes": [dup]}).routes[0]
    conflict_plan = RoutePlan(
        workspace_id="ws",
        routes=plan_two.routes + (dup_route,),
    )
    with pytest.raises(RouteConflictError):
        validate_route_plan(conflict_plan)
    mixed = _route(
        "private:mixed",
        alias="mixed",
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    mixed_route = RoutePlan.from_dict({"workspace_id": "ws", "routes": [mixed]}).routes[0]
    mixed_plan = RoutePlan(
        workspace_id="ws",
        routes=plan_two.routes + (mixed_route,),
    )
    with pytest.raises(RouteConflictError):
        validate_route_plan(mixed_plan)
    alias_b = _route(
        "private:aliasb",
        alias="b",
        port=22201,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    # 多别名共享同一监听允许合并
    alias_a = _route(
        "private:aliasa",
        alias="a",
        port=22201,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    validate_route_plan(compile_route_plan("ws", [alias_a, alias_b]))

    ws = Workspace(tmp_path / "ws2")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=[])
        workspace_id = reg.get_or_create_workspace_id()
        now = "2026-12-17T00:00:00Z"
        with reg.txn() as tx:
            tx.execute(
                "INSERT INTO visibility_grants(grant_id, workspace_id, instance_id, "
                "instance_identity, scope, public_mode, protocol, address_family, "
                "listen_host, listen_port, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "grant-old",
                    workspace_id,
                    "demo",
                    "old-identity",
                    "lan",
                    None,
                    "http",
                    "ipv4",
                    None,
                    None,
                    "active",
                    now,
                    now,
                ),
            )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22210, end=22220),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert [r for r in plan.by_scope("private") if r.instance_id == "demo"] == []
    finally:
        reg.close()

    captured: list[str | None] = []
    orig_apply = access_cli._apply_lan_policy
    try:
        access_cli._apply_lan_policy = lambda value: captured.append(value)  # type: ignore[assignment]
        with pytest.raises(typer.BadParameter):
            access_cli.lan_set("2001:db8::1")
        with pytest.raises(typer.BadParameter):
            access_cli.lan_set("192.168.1.0/24")
        access_cli.lan_set("192.168.1.20")
        assert captured == ["192.168.1.20"]
    finally:
        access_cli._apply_lan_policy = orig_apply


# ---- W07-1 / W07-3 -------------------------------------------------------


def _workspace_with_outlet(tmp_path: Path) -> tuple[Workspace, Registry, Config]:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws, "demo", private=["lan"])
    cfg = load_config(ws)
    preview = preview_outlet_change(ws, reg, True, config=cfg, gateway=_FakeGateway())
    apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=preview["confirmationDigest"],
        config=cfg,
        gateway=_FakeGateway(),
    )
    return ws, reg, load_config(ws)


def test_w07_1_and_3_pure_revoke_verify_failure_stays_retryable_and_reserves(
    tmp_path: Path,
) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        gateway = _FakeGateway()
        first = preview_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43000,
            config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43000,
            preview_digest=first["confirmation_digest"], confirmed=True,
            config=cfg, gateway=gateway,
        )
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        assert 43000 in reserved_ports(reg)

        failing = _FakeGateway(listener_closed=False)
        pv = preview_revoke_public(reg, "demo", config=cfg, gateway=failing)
        with pytest.raises(VisibilityBlockedError, match="未能核实关闭"):
            revoke_public_instance(
                reg, "demo",
                preview_digest=pv["confirmation_digest"], confirmed=True,
                config=cfg, gateway=failing,
            )
        state = get_instance_state(reg, "demo")
        assert state["public_mode"] == "loopback"
        grants = [g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"]
        assert grants and grants[0]["status"] == "revoking"
        assert 43000 in reserved_ports(reg)
        reservation = reg._fetchone(
            "SELECT reason, purpose FROM visibility_reservations WHERE port = ?", (43000,)
        )
        assert reservation is not None
        assert "retract" in str(reservation["reason"])
        # 操作状态不得误报 rolled_back
        ops = list_operations(reg, instance_id="demo")
        assert ops
        assert any(
            op["stage"] == "retract_verify_failed" and op["status"] != "rolled_back"
            for op in ops
        )

        # 重试撤回：旧监听核实关闭后清理授权与 public_mode
        ok = _FakeGateway(listener_closed=True)
        retry_pv = preview_revoke_public(reg, "demo", config=cfg, gateway=ok)
        revoke_public_instance(
            reg, "demo",
            preview_digest=retry_pv["confirmation_digest"], confirmed=True,
            config=cfg, gateway=ok,
        )
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert not [
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public" and g["status"] in ("pending", "active", "revoking")
        ]
    finally:
        reg.close()


def test_w07_3_success_path_checks_withdrawn_listener_still_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _GW:
        def __init__(self) -> None:
            self.ws = Workspace(tmp_path / "gw")
            self.config = Config(
                staticGateway="caddy",
                portPool=PortPool(start=22300, end=22310),
                visibility=WorkspaceVisibilityPolicy(),
            )

        def main_config_path(self) -> Path:
            return self.ws.static_gateway / "Caddyfile"

        def inspect_caddy_owner(self) -> dict[str, Any]:
            return {
                "owner": "lwa_service_user",
                "workspace_match": True,
                "admin_alive": True,
                "pid": None,
            }

    gw = _GW()
    gw.ws.ensure_workspace_dirs()
    old_plan = compile_route_plan(
        "ws",
        [
            _route(
                "private:old",
                alias="old",
                port=22301,
                listen_host="127.0.0.1",
                protocol="http",
                tls="off",
                tls_names=(),
                allowed_sources=("127.0.0.0/8",),
            )
        ],
    )
    new_plan = compile_route_plan("ws", [])
    monkeypatch.setattr(apply_mod, "runtime_config_matches", lambda actual, plan: (True, "ok"))
    first = apply_mod.apply_route_plan(
        gw,
        old_plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"apps": {"http": {}}},
        listener_verifier=lambda p: True,
    )
    assert first["ok"] is True
    monkeypatch.setattr(
        apply_mod,
        "_withdrawn_listeners_still_open",
        lambda previous, plan, rollback: ["127.0.0.1:22301"] if rollback is plan else [],
    )
    with pytest.raises(GatewayApplyError) as exc:
        apply_mod.apply_route_plan(
            gw,
            new_plan,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"apps": {"http": {}}},
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "withdrawn_listener"


# ---- W07-2 ---------------------------------------------------------------


def test_w07_2_outlet_disable_requires_gateway_cleans_empty_and_capability_blocks_publish(
    tmp_path: Path,
) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        # 缺少网关适配器时停用必须先失败且不改写配置（顺序不可反过来）。
        on_cfg = cfg
        pv = preview_outlet_change(ws, reg, False, config=on_cfg, gateway=_FakeGateway())
        with pytest.raises(VisibilityBlockedError, match="缺少网关适配器"):
            apply_outlet_change(
                ws, reg, False,
                preview_digest=pv["confirmationDigest"], confirmed=True,
                config=on_cfg, gateway=None,
            )
        assert load_config(ws).visibility.outlet.enabled is True

        # 空出口停用也要 sync 网关清理 Caddy。
        gw = _FakeGateway()
        pv2 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gw)
        result = apply_outlet_change(
            ws, reg, False,
            preview_digest=pv2["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gw,
        )
        assert result["enabled"] is False and result["gatewaySynced"] is True
        assert gw.sync_calls == [1]
        assert load_config(ws).visibility.outlet.enabled is False

        # 再次停用（无变更）也调网关同步，防止残留监听未被清理。
        gw2 = _FakeGateway()
        pv3 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gw2)
        result3 = apply_outlet_change(
            ws, reg, False,
            preview_digest=pv3["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gw2,
        )
        assert result3["changed"] is False and gw2.sync_calls == [1]

        # builtin 后端不具备公网出口能力，apply_publish 必须在占用端口前拒绝。
        builtin_text = new_workspace_config_text(static_gateway="builtin")
        builtin_text = builtin_text.replace(
            "  outlet:\n    enabled: false", "  outlet:\n    enabled: true"
        )
        ws.config_path.write_text(builtin_text, encoding="utf-8")
        builtin_cfg = load_config(ws)
        assert builtin_cfg.staticGateway == "builtin"
        assert builtin_cfg.visibility.outlet.enabled is True
        with pytest.raises(VisibilityBlockedError, match="不具备公网出口能力"):
            apply_publish(
                ws, reg, "demo",
                mode="loopback", listen_host="127.0.0.1", listen_port=43050,
                preview_digest="ignored", confirmed=True,
                gateway=_FakeGateway(), config=builtin_cfg,
            )
        assert not [
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public"
        ]
    finally:
        reg.close()


# ---- W07-4 ---------------------------------------------------------------


def test_w07_4_preflight_probes_headers_and_blocks_preview_and_apply(
    tmp_path: Path,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(401)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=port, private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        ws.app_public("demo").mkdir(parents=True, exist_ok=True)
        checks = preflight_public_checks(ws, "demo", protocol="http", mode="direct")
        by_name = {c["name"]: c for c in checks}
        assert by_name["app_login"]["status"] == "pass"
        assert by_name["response_headers"]["status"] == "pass"
        assert by_name["cache"]["status"] == "pass"
        assert by_name["sensitive_files"]["status"] == "pass"
        assert by_name["proxy_protection"]["status"] == "warn"
        assert by_name["long_connections"]["status"] == "unknown"

        ws.app_current("demo").joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        gw = _FakeGateway()
        cfg = load_config(ws)
        on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gw)
        apply_outlet_change(
            ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gw
        )
        cfg = load_config(ws)
        preview = preview_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43060,
            config=cfg, gateway=gw,
        )
        assert preview["blocked"] is True
        assert any("sensitive_files" in reason for reason in preview["blocked_reasons"])
        assert any("缓存" in w for w in preview["warnings"])
        assert any("长连接" in w for w in preview["warnings"])
        with pytest.raises(VisibilityBlockedError, match="公开前检查未通过"):
            apply_publish(
                ws, reg, "demo",
                mode="loopback", listen_host="127.0.0.1", listen_port=43060,
                preview_digest=preview["confirmation_digest"], confirmed=True,
                config=cfg, gateway=gw,
            )
        assert get_instance_state(reg, "demo")["public_mode"] is None
    finally:
        reg.close()
        server.shutdown()
        server.server_close()


def test_w07_4_new_model_route_hardening_and_rate_limit() -> None:
    plan = compile_route_plan(
        "ws",
        [
            _route(
                "private:demo",
                alias="demo",
                port=22350,
                listen_host="127.0.0.1",
                protocol="http",
                tls="off",
                tls_names=(),
                allowed_sources=("127.0.0.0/8",),
            )
        ],
    )
    default_cfg = Config(
        staticGateway="caddy",
        visibility=WorkspaceVisibilityPolicy(),
    )
    text = render_plan_config(plan, config=default_cfg)
    assert "request_body {" in text and "max_size" in text
    assert "header {" in text
    assert "X-Content-Type-Options nosniff" in text
    assert "X-Frame-Options SAMEORIGIN" in text
    assert "Referrer-Policy" in text
    assert "rate_limit" not in text

    rl_cfg = Config(
        staticGateway="caddy",
        visibility=WorkspaceVisibilityPolicy(),
    )
    from local_webpage_access.config import StaticRateLimit

    rl_cfg.staticRateLimit = StaticRateLimit(enabled=True, rps=5, burst=10)
    text_rl = render_plan_config(plan, config=rl_cfg, rate_limit_supported=True)
    assert "rate_limit {" in text_rl
    assert "events 10" in text_rl and "window 2s" in text_rl


# ---- W07-5 ---------------------------------------------------------------


def test_w07_5_api_validation_threadpool_and_partial_outlet_failure() -> None:
    assert visibility_error_status(ValueError("public bad")) == 400
    resp = _error_response(ValueError("public parameter invalid"))
    assert resp.status_code == 400


def test_w07_5_api_malformed_body_nested_public_private_string_and_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws, "demo", private=["lan"])
    token = ensure_token(ws)
    gateway = _FakeGateway()
    app = create_app(ws, config, reg, token=token)
    monkeypatch.setattr(adapter_mod, "StaticVisibilityGateway", lambda _ws, _cfg: gateway)
    # create_app 已在 routes 闭包导入函数；_api_gateway 内部再导入适配器，
    # 但这里直接替换 routes 模块的 _api_gateway 更稳妥。
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
            headers={"Origin": "http://127.0.0.1:17800"},
        ) as client:
            post_paths = [
                "/api/visibility/instances/demo/preview",
                "/api/visibility/instances/demo/apply",
                "/api/visibility/instances/demo/revoke",
                "/api/visibility/outlet/preview",
                "/api/visibility/outlet/apply",
                "/api/visibility/defaults/preview",
                "/api/visibility/defaults/apply",
                "/api/visibility/management/preview",
                "/api/visibility/management/apply",
                "/api/visibility/preflight",
            ]
            for path in post_paths:
                bad = client.post(
                    path, content="{bad",
                    headers={"content-type": "application/json"},
                )
                assert bad.status_code == 400, (path, bad.status_code, bad.text)
                arr = client.post(
                    path, content="[]",
                    headers={"content-type": "application/json"},
                )
                assert arr.status_code == 400, (path, arr.status_code, arr.text)

            # 非法 instanceId 不得吞成 sensitive_files pass。
            res = client.post("/api/visibility/preflight", json={"instanceId": "../x"})
            assert res.status_code == 400

            # 嵌套 public listenHost/listenPort 与字符串 private 必须被正确解析。
            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={
                    "private": "lan",
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43070,
                    },
                },
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["listen_port"] == 43070
            assert preview.get("previewDigest") == preview["confirmation_digest"]

            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={"private": "lan"},
            )
            assert res.status_code == 200, res.text

            # 启用出口：预览返回 confirmationDigest，应用端同时接受各种摘要别名。
            pv = client.post("/api/visibility/outlet/preview", json={"enabled": True})
            assert pv.status_code == 200, pv.text
            digest = pv.json()["preview"]["confirmationDigest"]
            ap = client.post(
                "/api/visibility/outlet/apply",
                json={"enabled": True, "confirmationDigest": digest},
            )
            assert ap.status_code == 200, ap.text

            # 发布 demo 到 loopback，再让网关注入失败使停用部分失败 → 409 ok:false。
            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={
                    "private": ["lan"],
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43071,
                    },
                },
            )
            assert res.status_code == 200, res.text
            pub_preview = res.json()["preview"]
            res = client.post(
                "/api/visibility/instances/demo/apply",
                json={
                    "private": ["lan"],
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43071,
                    },
                    "previewDigest": pub_preview["confirmation_digest"],
                    "confirmed": True,
                },
            )
            assert res.status_code == 200, res.text
            assert get_instance_state(reg, "demo")["public_mode"] == "loopback"

            off = client.post("/api/visibility/outlet/preview", json={"enabled": False})
            assert off.status_code == 200, off.text
            off_digest = off.json()["preview"]["confirmationDigest"]
            gateway.fail = True
            failed = client.post(
                "/api/visibility/outlet/apply",
                json={"enabled": False, "previewDigest": off_digest, "confirmed": True},
            )
            assert failed.status_code == 409, failed.text
            failed_body = failed.json()
            assert failed_body["ok"] is False
            assert failed_body["possiblyPublic"] is True
            assert "demo" in failed_body["failed"]

            # GET /outlet 在旧工作区缺 visibility 模型时必须返回 4xx 而不是 500。
            old_text = ws.config_path.read_text(encoding="utf-8")
            if "\nvisibility:" in old_text:
                old_text = old_text.split("\nvisibility:", 1)[0] + "\n"
            ws.config_path.write_text(old_text, encoding="utf-8")
            res = client.get("/api/visibility/outlet")
            assert res.status_code in (400, 409), res.text
            assert res.json()["ok"] is False
    finally:
        reg.close()


def test_w07_5_cli_partial_outlet_failure_exit_and_publish_strictness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws, "demo", private=["lan"])
    try:
        gateway = _FakeGateway()
        monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
        monkeypatch.setattr(
            publish_mod,
            "preview_outlet_change",
            lambda *a, **k: {
                "currentEnabled": True,
                "targetEnabled": False,
                "dependencies": [{"instance_id": "demo"}],
                "requiresConfirmation": True,
                "confirmationDigest": "digest",
            },
        )
        monkeypatch.setattr(
            publish_mod,
            "apply_outlet_change",
            lambda *a, **k: {
                "changed": True,
                "enabled": False,
                "revoked": [],
                "failed": {"demo": "gateway failure"},
                "possiblyPublic": True,
            },
        )
        runner = CliRunner()
        import logging

        logging.disable(logging.CRITICAL)
        res = runner.invoke(
            cli_app,
            [
                "--workspace", str(root), "access", "outlet",
                "--disable", "--preview-digest", "digest", "--confirm", "--json",
            ],
        )
        logging.disable(logging.NOTSET)
        assert res.exit_code == 1, res.output
        payload = json.loads(res.output)
        assert payload["ok"] is False
        assert payload["failed"]["demo"] == "gateway failure"

        # publish_public_visibility 绕过出口/预览确认现在必须被拒绝。
        cfg = load_config(ws)
        with pytest.raises(VisibilityBlockedError, match="公网出口未激活"):
            publish_public_visibility(
                reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=43080, gateway=gateway, config=cfg, confirmed=True,
            )
        cfg_on = cfg.model_copy(
            update={
                "visibility": cfg.visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        from local_webpage_access.config_edit import save_workspace_visibility

        save_workspace_visibility(ws, cfg_on.visibility)
        with pytest.raises(VisibilityBlockedError, match="缺少预览确认摘要"):
            publish_public_visibility(
                reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=43080, gateway=gateway, config=cfg_on, confirmed=True,
            )
    finally:
        reg.close()


def test_w07_5_public_hosts_render_hostless_fallback_and_switch_locked() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "203.0.113.10",
                "listen_port": 43100,
                "protocol": "http",
                "hosts": ("example.com",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    assert "http://:43100 {" in text
    assert "@lwa_public_host host example.com" in text
    assert "respond 404" in text
    assert hasattr(switch_public_mode, "__wrapped__")

def test_w06_instance_lan_networks_override_workspace_default(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        _seed(reg, ws, "other", host_port=21002, private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            portPool=PortPool(start=22400, end=22420),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
            ),
        )
        from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
        from local_webpage_access.visibility_store import set_instance_policy

        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(
            private=["lan"], lanNetworks=["10.0.0.0/24"]
        ))
        evidence = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        demo = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        other = next(r for r in plan.by_scope("private") if r.instance_id == "other")
        assert demo.listen_host == "10.0.0.10"
        assert demo.allowed_sources == ("10.0.0.0/24",)
        assert other.listen_host == "192.168.1.10"
        assert other.allowed_sources == ("192.168.1.0/24",)

        # 普通私网/公网策略变更未携带 lanNetworks 时必须保留现有实例覆盖。
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]))
        assert get_instance_state(reg, "demo")["lan_networks"] == ["10.0.0.0/24"]
        set_instance_policy(reg, "demo", {"private": ["lan"]})
        assert get_instance_state(reg, "demo")["lan_networks"] == ["10.0.0.0/24"]
    finally:
        reg.close()


def test_w06_private_gateway_port_conflicts_across_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.visibility_routes.is_port_in_use", lambda *_a, **_k: False
    )
    regs: list[Registry] = []
    ports_by_workspace: dict[str, int] = {}
    try:
        for name in ("a", "b"):
            ws = Workspace(tmp_path / name)
            ws.ensure_workspace_dirs()
            ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
            reg = Registry(ws.db_path)
            reg.open()
            regs.append(reg)
            _seed(reg, ws, "demo", private=["lan"])
            cfg = Config(
                staticGateway="caddy", gatewayTls="off",
                portPool=PortPool(start=22430, end=22440),
                visibility=WorkspaceVisibilityPolicy(
                    management=ManagementPolicy(scope="local"),
                    lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
                ),
            )
            plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
            ports = [
                route.listen_port
                for route in plan.routes
                if route.scope == "private" and route.access_mode == "lan"
            ]
            assert ports, f"workspace {name} 应生成 LAN 私网入口"
            ports_by_workspace[name] = ports[0]
        assert ports_by_workspace["a"] != ports_by_workspace["b"], "冲突端口应跳过并顺延"
    finally:
        for reg in regs:
            reg.close()


def test_w06_private_reduction_interruption_never_restores_old_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.visibility_service as service
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_service import apply_policy_change, preview_instance_policy

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
            ),
        )
        target = InstanceVisibilityPolicy(private=[])
        gateway = _FakeGateway()
        preview = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
        monkeypatch.setattr(service, "set_instance_policy", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            apply_policy_change(
                reg, "demo", target, gateway=gateway,
                preview_digest=preview["confirmation_digest"], confirmed=True, config=cfg,
            )
        grant = next(g for g in list_grants(reg, instance_id="demo", include_revoked=True) if g["scope"] == "lan")
        assert grant["status"] == "revoking"
        assert compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()]).by_scope("private") == []
    finally:
        reg.close()


def test_w06_multiple_lan_interfaces_require_manual_selection(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "10.0.0.0/24"], applicationDefault={"private": []},
            ),
        )
        evidence = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        with pytest.raises(RouteConflictError, match="多个"):
            compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        cfg.lanIpStrategy = "manual"
        cfg.manualLanIp = "10.0.0.10"
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "10.0.0.10"
    finally:
        reg.close()


def test_w06_tailscale_snapshot_rejects_non_tailscale_address() -> None:
    decision = tailscale_path_evidence(
        {"available": True, "state": "Running", "selectedIp": "192.168.1.10"},
        platform="macos",
    )
    assert decision.allowed is False
    assert decision.invalid_reason == "tailscale_address_invalid"


def test_w07_adapter_port_conflict_checks_local_bind_and_gateway_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    adapter = StaticVisibilityGateway(ws, load_config(ws))
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="203.0.113.10", listen_port=43120,
    )
    assert reason and ("本机" in reason or "占用" in reason)

    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        reason = adapter.port_conflict(
            instance_id="demo", address_family="ipv4", listen_host="127.0.0.1",
            listen_port=server.getsockname()[1],
        )
        assert reason and "占用" in reason
    finally:
        server.close()

    monkeypatch.setattr(adapter.static, "_admin_alive", lambda: True)
    monkeypatch.setattr(adapter.static, "inspect_caddy_owner", lambda: {"owner": "other", "workspace_match": False})
    assert adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43121,
    )

    monkeypatch.setattr(
        adapter.static,
        "inspect_caddy_owner",
        lambda: (_ for _ in ()).throw(OSError("admin ownership unavailable")),
    )
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43122,
    )
    assert reason and "无法核实" in reason and "拒绝发布" in reason

    monkeypatch.setattr(adapter.static, "inspect_caddy_owner", lambda: None)
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43123,
    )
    assert reason and "归属未知" in reason


def test_w07_route_response_marker_is_rendered_and_verified(tmp_path: Path) -> None:
    from local_webpage_access.visibility_routes import route_response_marker

    plan = compile_route_plan("ws", [{
        "entry_id": "public:demo", "workspace_id": "ws", "scope": "public",
        "access_mode": "loopback", "address_family": "ipv4", "listen_host": "127.0.0.1",
        "listen_port": 43130, "protocol": "http", "upstream_port": 21001,
        "instance_id": "demo", "instance_identity": "id-demo",
    }])
    marker = route_response_marker(plan.routes[0])
    assert marker in render_plan_config(plan)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    adapter = StaticVisibilityGateway(ws, load_config(ws))
    probe = adapter._target_probes(plan)[0]
    assert probe["expected_headers"]["X-LWA-Route-Marker"] == marker

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            if self.path != "/wrong":
                self.send_header("X-LWA-Route-Marker", marker)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        probe = {**probe, "url": f"http://127.0.0.1:{port}/"}
        assert _default_probe(probe) is True
        assert _default_probe({**probe, "url": f"http://127.0.0.1:{port}/wrong"}) is False
    finally:
        server.shutdown()
        server.server_close()


def test_w07_release_requires_connection_backend_and_mapping_evidence(tmp_path: Path) -> None:
    from local_webpage_access.visibility_store import release_reservation, reserve_resource

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=[])
        reserve_resource(reg, port=43140, instance_id="demo", reason="retracted")
        with pytest.raises(VisibilityBlockedError, match="长连接|后端|外部映射"):
            release_reservation(
                reg, port=43140, verified_clear=True, confirmed_by="maintainer", release_reason="cleanup",
            )
        released = release_reservation(
            reg, port=43140, verified_clear=True, confirmed_by="maintainer", release_reason="cleanup",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
        assert released["state"] == "released"
    finally:
        reg.close()


def test_w07_pure_revoke_interruption_keeps_revoking_and_suppresses_route(tmp_path: Path) -> None:
    import local_webpage_access.visibility_service as service

    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        gateway = _FakeGateway()
        first = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43150, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43150, preview_digest=first["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(service, "set_instance_policy", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        try:
            preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
            with pytest.raises(KeyboardInterrupt):
                revoke_public_instance(
                    reg, "demo", preview_digest=preview["confirmation_digest"],
                    confirmed=True, config=cfg, gateway=gateway,
                )
        finally:
            monkeypatch.undo()
        grant = next(g for g in list_grants(reg, instance_id="demo", include_revoked=True) if g["scope"] == "public")
        assert grant["status"] == "revoked"
        assert compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public") == []
    finally:
        reg.close()


def test_w06_network_refresh_replaces_stale_lan_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    current = {"address": "192.168.1.10"}
    seen: list[list[str]] = []
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "192.168.2.0/24"],
                applicationDefault={"private": []},
            ),
        )

        def candidates() -> list[dict[str, Any]]:
            address = current["address"]
            return [{
                **_candidate(address),
                "network": f"{address.rsplit('.', 1)[0]}.0/24",
            }]

        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", candidates)
        monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: current["address"])
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_resolution",
            lambda _cfg: type("R", (), {"reason": "ok", "probe_address": current["address"]})(),
        )
        monkeypatch.setattr(
            "local_webpage_access.static_gateway.StaticGateway._admin_alive", lambda self: True
        )

        def sync(_gateway: Any, candidate: Any) -> dict[str, Any]:
            plan = compile_workspace_routes_from_state(ws, cfg, reg)
            seen.append([r.listen_host for r in plan.by_scope("private")])
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(apply_mod, "apply_route_plan", sync)
        assert access_mod.refresh_network_entries(ws, cfg, reg).caddy_reload_error is None
        current["address"] = "192.168.2.10"
        assert access_mod.refresh_network_entries(ws, cfg, reg).caddy_reload_error is None
        assert seen == [["192.168.1.10"], ["192.168.2.10"]]
    finally:
        reg.close()



def test_w06_cli_access_set_threads_lan_networks_through_preview_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _FakeGateway()
        def open_registry() -> tuple[Workspace, Config, Registry]:
            if reg._conn is None:
                reg.open()
            return ws, load_config(ws), reg

        monkeypatch.setattr(access_cli, "open_workspace_registry", open_registry)
        monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
        calls: list[dict[str, Any]] = []

        def preview(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append({"phase": "preview", **kwargs})
            return {
                "confirmation_digest": "lan-digest",
                "mode": "loopback",
                "listen_host": "127.0.0.1",
                "listen_port": 43160,
                "requires_confirmation": True,
                "blocked": False,
            }

        def apply(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append({"phase": "apply", **kwargs})
            return {"operation_id": "op-lan", "policy_revision": 2, "verified": True}

        monkeypatch.setattr(publish_mod, "preview_publish", preview)
        monkeypatch.setattr(publish_mod, "apply_publish", apply)
        runner = CliRunner()
        common = [
            "--workspace", str(ws.root), "access", "set", "demo", "public",
            "--mode", "loopback", "--listen-host", "127.0.0.1", "--listen-port", "43160",
            "--lan-network", "10.0.0.0/24", "--lan-network", "192.168.1.0/24",
        ]
        previewed = runner.invoke(cli_app, [*common, "--preview"])
        assert previewed.exit_code == 0, previewed.output
        applied = runner.invoke(
            cli_app, [*common, "--preview-digest", "lan-digest", "--confirm"]
        )
        assert applied.exit_code == 0, applied.output
        assert [call["phase"] for call in calls] == ["preview", "preview", "apply"]
        assert all(
            call["lan_networks"] == ["10.0.0.0/24", "192.168.1.0/24"]
            for call in calls
        )
    finally:
        reg.close()
