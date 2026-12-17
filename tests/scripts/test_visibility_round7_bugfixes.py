"""第七轮 W06/W07 验收残留回归测试。"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from local_webpage_access import access as access_mod
from local_webpage_access import access_workflow
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_publish as publish_mod
from local_webpage_access import visibility_routes as routes_mod
from local_webpage_access.config import (
    Config,
    PortPool,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    OutletPolicy,
    PublicGrant,
    VisibilityBlockedError,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_publish import (
    preview_revoke_public,
    revoke_public_instance,
)
from local_webpage_access.visibility_routes import (
    RoutePlan,
    compile_route_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
)
from local_webpage_access.visibility_service import (
    preview_instance_policy,
    publish_public_visibility,
)
from local_webpage_access.visibility_sources import (
    candidate_network,
    tailscale_path_evidence,
)
from tests.scripts.test_visibility_round5_bugfixes import (
    _FakeGateway,
    _candidate,
    _route,
    _seed,
    _workspace_with_outlet,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _ws(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _config() -> Config:
    return Config(
        staticGateway="caddy",
        gatewayTls="off",
        portPool=PortPool(start=22600, end=22620),
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="local"),
            lanNetworks=["192.168.1.0/24", "192.168.2.0/24"],
            applicationDefault={"private": []},
        ),
    )


def test_sync_applies_pruned_plan_instead_of_recompiling_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    cfg = _config()
    plan = compile_route_plan(
        "ws",
        [
            _route("private:lan:demo", alias="demo", allowed_sources=("192.168.1.0/24",)),
            _route(
                "private:tailscale:other",
                alias="other",
                listen_host="100.64.0.8",
                allowed_sources=("100.64.0.0/10",),
                access_mode="tailscale",
            ),
            _route(
                "private:lan:third",
                alias="third",
                port=8444,
                allowed_sources=("192.168.1.0/24",),
            ),
        ],
    )
    seen: list[RoutePlan] = []

    class _Static:
        def __init__(self, workspace: Any, config: Any) -> None:
            self.ws = workspace
            self.config = config

        def detect_backend(self) -> str:
            return "caddy"

        def _admin_alive(self) -> bool:
            return True

    monkeypatch.setattr(access_mod, "StaticGateway", _Static) if hasattr(access_mod, "StaticGateway") else None
    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)
    monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [_candidate()])
    monkeypatch.setattr("local_webpage_access.tailscale_network.cached_tls_snapshot", lambda: {})
    monkeypatch.setattr(access_mod, "compile_workspace_routes_from_state", lambda *a, **k: plan) if hasattr(access_mod, "compile_workspace_routes_from_state") else None
    monkeypatch.setattr("local_webpage_access.visibility_routes.compile_workspace_routes_from_state", lambda *a, **k: plan)
    monkeypatch.setattr(
        "local_webpage_access.visibility_sources.reconcile_private_routes",
        lambda *a, **k: {"revokedScopes": ["tailscale"], "fingerprint": "next"},
    )
    monkeypatch.setattr(apply_mod, "read_apply_state", lambda _ws: {"status": "failed"})
    monkeypatch.setattr(apply_mod, "apply_route_plan", lambda _gw, candidate: seen.append(candidate) or {"ok": True})
    try:
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert len(seen) == 1
        assert [route.access_mode for route in seen[0].by_scope("private")] == ["lan", "lan"]
    finally:
        reg.close()


def test_build_plan_uses_target_lan_networks_and_verify_checks_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter.config = _config()
        candidates = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: candidates)
        monkeypatch.setattr(routes_mod, "is_port_in_use", lambda port, **kwargs: False)
        plan = adapter._build_plan(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "route_version": 2,
                "target_policy": {"private": ["lan"], "lanNetworks": ["10.0.0.0/24"]},
                "target_binding": None,
            }
        )
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "10.0.0.10"
        assert route.allowed_sources == ("10.0.0.0/24",)

        adapter._applied = {"op": plan}
        adapter._apply_errors = {}
        monkeypatch.setattr(
            "local_webpage_access.visibility_gateway_adapter.read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        verdict = adapter.verify_visibility(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "target_policy": {"private": ["lan"], "lanNetworks": ["192.168.1.0/24"]},
            },
            {"ok": True, "targetsVerified": True},
        )
        assert verdict["ok"] is False
    finally:
        reg.close()


def test_lazy_tailscale_snapshot_rechecks_runtime_and_prefix_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.cached_tls_snapshot",
        lambda: {
            "available": True,
            "state": "Running",
            "ipv4": "100.64.0.8",
            "userSpace": True,
            "runtimePath": "user_space",
            "interfaceChecks": {
                "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"}
            },
        },
    )
    decision = tailscale_path_evidence(platform="macos")
    assert decision.allowed is False
    assert decision.invalid_reason == "user_space_unverified"
    assert candidate_network({"trusted": True, "address": "192.168.1.10", "prefixlen": True}) is None
    assert candidate_network({"trusted": True, "address": "192.168.1.10", "prefixlen": 0}) is None


def test_private_port_is_stable_across_dhcp_and_skips_cross_workspace_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_a, reg_a = _ws(tmp_path, "a")
    ws_b, reg_b = _ws(tmp_path, "b")
    try:
        for ws, reg in ((ws_a, reg_a), (ws_b, reg_b)):
            _seed(reg, ws, "demo", private=["lan"])
        _seed(reg_b, ws_b, "v6app", private=["tailscale"])
        monkeypatch.setattr(routes_mod, "is_port_in_use", lambda port, **kwargs: False)
        cfg = _config()
        first = compile_workspace_routes_from_state(ws_a, cfg, reg_a, lan_evidence=[_candidate()])
        moved = compile_workspace_routes_from_state(
            ws_a,
            cfg,
            reg_a,
            lan_evidence=[{**_candidate("192.168.2.10"), "network": "192.168.2.0/24"}],
        )
        old = next(r for r in first.by_scope("private") if r.instance_id == "demo")
        new = next(r for r in moved.by_scope("private") if r.instance_id == "demo")
        assert new.listen_port == old.listen_port
        rows = reg_a._fetchall(
            "SELECT * FROM visibility_reservations WHERE purpose='private_dedicated' AND state='reserved'"
        )
        assert len(rows) == 1
        assert rows[0]["listen_host"] == "192.168.2.10"

        other = compile_workspace_routes_from_state(ws_b, cfg, reg_b, lan_evidence=[_candidate()])
        other_port = next(r for r in other.by_scope("private") if r.instance_id == "demo").listen_port
        assert other_port != old.listen_port

        calls: list[tuple[int, str]] = []
        monkeypatch.setattr(
            routes_mod,
            "is_port_in_use",
            lambda port, **kwargs: calls.append((port, str(kwargs.get("host")))) or False,
        )
        v6 = routes_mod._allocate_private_gateway_port(
            reg_b,
            cfg,
            "v6app",
            "tailscale",
            listen_host="fd7a:115c:a1e0::8",
            forbidden=set(),
            instance_identity="v6-id",
        )
        assert v6 > 0
        assert calls and all(host == "fd7a:115c:a1e0::8" for _, host in calls)

        from local_webpage_access.config_edit import save_workspace_visibility

        public_cfg = cfg.model_copy(
            update={
                "visibility": cfg.visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        save_workspace_visibility(ws_b, public_cfg.visibility)
        override = compile_workspace_routes_from_state(
            ws_b,
            public_cfg,
            reg_b,
            override_instance_id="demo",
            override_public={
                "mode": "loopback",
                "listenHost": "127.0.0.1",
                "listenPort": other_port,
            },
            lan_evidence=[_candidate()],
        )
        assert other_port in {r.listen_port for r in override.by_scope("public")}
        assert other_port not in {r.listen_port for r in override.by_scope("private")}
    finally:
        reg_a.close()
        reg_b.close()


def test_removed_private_route_noop_rollback_is_not_reported_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        plan = compile_route_plan(
            "ws",
            [_route("private:demo", allowed_sources=("192.168.1.0/24",))],
        )
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter._applied = {"op": plan}
        adapter._previous = {"op": plan}
        adapter._apply_errors = {}
        monkeypatch.setattr(
            "local_webpage_access.visibility_gateway_adapter.read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        result = adapter.rollback_visibility(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "removed": [{"kind": "private", "scope": "lan"}],
            }
        )
        assert result["ok"] is False
        assert result["verified"] is False
        assert result["rolledBack"] is False
    finally:
        reg.close()


def test_pure_public_revoke_applies_only_retraction_once(tmp_path: Path) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        from local_webpage_access.visibility_publish import apply_publish, preview_publish

        gateway = _FakeGateway()
        preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43200, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43200, preview_digest=preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        gateway.calls.clear()
        revoked_preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
        revoke_public_instance(
            reg, "demo", preview_digest=revoked_preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        assert len(gateway.calls) == 1
        assert gateway.calls[0]["phase"] == "retract"
    finally:
        reg.close()


def test_api_type_errors_are_400_and_service_publish_rechecks_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access.manager_visibility_routes import visibility_error_status

    assert visibility_error_status(TypeError("bad revision")) == 400
    assert visibility_error_status(sqlite3.InterfaceError("bad operation id")) == 400

    ws = Workspace(tmp_path / "api")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    gateway = _FakeGateway()
    try:
        _seed(reg, ws, "demo", private=["lan"])
        token = ensure_token(ws)
        app = create_app(ws, load_config(ws), reg, token=token)
        import local_webpage_access.manager_visibility_routes as api_mod

        monkeypatch.setattr(api_mod, "_api_gateway", lambda _ws, _cfg: gateway)
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
            headers={"Origin": "http://127.0.0.1:17800"},
        ) as client:
            preview = client.post(
                "/api/visibility/instances/demo/preview", json={"private": ["lan"]}
            )
            assert preview.status_code == 200, preview.text
            digest = preview.json()["preview"]["confirmationDigest"]
            for body in (
                {"private": ["lan"], "previewDigest": digest, "expectedRevision": []},
                {"private": ["lan"], "previewDigest": digest, "operationId": {"bad": 1}},
            ):
                response = client.post("/api/visibility/instances/demo/apply", json=body)
                assert response.status_code == 400, response.text

        target = InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback")
        )
        reg.open()
        binding = {
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 43210,
        }
        service_preview = preview_instance_policy(
            reg, "demo", target, config=load_config(ws), public_binding=binding, gateway=gateway,
        )
        monkeypatch.setattr(
            publish_mod,
            "outlet_capability",
            lambda *a, **k: {"ready": False, "reasons": ["injected unavailable"]},
        )
        monkeypatch.setattr(
            publish_mod,
            "preflight_public_checks",
            lambda *a, **k: [],
        )
        cfg = load_config(ws).model_copy(
            update={
                "visibility": load_config(ws).visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        with pytest.raises(VisibilityBlockedError, match="不具备公网出口能力"):
            publish_public_visibility(
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=43210,
                gateway=gateway,
                config=cfg,
                preview_digest=service_preview["confirmation_digest"],
                confirmed=True,
            )
    finally:
        reg.close()


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_ipv6_host_matchers_are_unbracketed_and_adaptable(tmp_path: Path) -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "management:v6",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 17800,
            },
            {
                "entry_id": "public:v6",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv6",
                "listen_host": "2001:db8::10",
                "listen_port": 43220,
                "protocol": "http",
                "hosts": ("2001:db8::10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
        ],
    )
    text = render_plan_config(plan)
    assert "host [fd7a:115c:a1e0::8]" not in text
    assert "host [2001:db8::10]" not in text
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(text, encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(adapted.stdout)
    hosts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "host" and isinstance(item, list):
                    hosts.extend(str(v) for v in item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload)
    assert "fd7a:115c:a1e0::8" in hosts
    assert "2001:db8::10" in hosts


def test_manual_lan_refresh_calls_visibility_sync_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        cfg = _config().model_copy(update={"lanIpStrategy": "manual", "manualLanIp": "192.168.1.10"})
        monkeypatch.setattr(access_workflow, "config_with_latest_lan_policy", lambda _ws, value: value)
        monkeypatch.setattr(access_workflow, "cached_resolve_lan_ip", lambda _cfg: "192.168.1.10")
        calls: list[str] = []
        monkeypatch.setattr(
            "local_webpage_access.access.sync_caddy_tls_bind",
            lambda *_args: calls.append("caddy") or (True, None),
        )
        monkeypatch.setattr(
            "local_webpage_access.access.sync_visibility_model_routes",
            lambda *_args: calls.append("visibility") or (True, None),
        )
        access_workflow.maybe_throttled_lan_refresh(ws, cfg, reg)
        assert calls == ["caddy"]
    finally:
        reg.close()
