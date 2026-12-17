"""第八轮遗留报告回归：BUG-1140～BUG-1146。"""

from __future__ import annotations

import json
import socket
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_gateway_adapter as adapter_mod
from local_webpage_access.cli import app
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
    StaticConfig,
    Status,
)
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    recover_blocked_plan,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    ManagementPolicy,
    VisibilityPolicyError,
    WorkspaceVisibilityPolicy,
    validate_lan_cidr,
)
from local_webpage_access.visibility_publish import (
    apply_outlet_change,
    apply_publish,
    preview_outlet_change,
    preview_publish,
)
from local_webpage_access.visibility_routes import (
    RoutePlan,
    compile_route_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
)
from local_webpage_access.visibility_store import (
    active_reservations,
    create_operation,
    ensure_instance_identity,
    list_operations,
    release_reservation,
    reserve_resource,
    reserved_ports,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _workspace(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _seed(reg: Registry, ws: Workspace, iid: str = "demo", *, private: list[str] | None = None) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid.title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private) if private is not None else ["lan"])


def _candidate(address: str = "192.168.1.10", network: str = "192.168.1.0/24") -> dict[str, Any]:
    return {
        "interface": "eth0",
        "address": address,
        "prefixlen": 24,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


class _GatewayFake:
    requires_caddy_binary = True
    supports_visibility_gateway = True
    is_test_double = True

    def __init__(self) -> None:
        self.fail = False
        self.rollback_ok = True
        self.listener_ok = True
        self.applied: list[dict[str, Any]] = []

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("gateway apply failed")
        self.applied.append(dict(plan))
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if not self.rollback_ok:
            raise RuntimeError("rollback failed")
        return {"ok": True, "verified": True, "rolledBack": True}

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_ok

    def sync_workspace_routes(self) -> dict[str, Any]:
        return {"ok": True}


# ---- BUG-1140 -------------------------------------------------------------


def test_bug1140_cross_workspace_private_port_conflict_skips_to_next_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.visibility_routes.is_port_in_use", lambda *_a, **_k: False
    )
    regs: list[Registry] = []
    ports: dict[str, int] = {}
    try:
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22430, end=22440),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        for name in ("a", "b"):
            ws = Workspace(tmp_path / name)
            ws.ensure_workspace_dirs()
            ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
            reg = Registry(ws.db_path)
            reg.open()
            regs.append(reg)
            _seed(reg, ws)
            plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
            route = next(
                r for r in plan.routes if r.scope == "private" and r.access_mode == "lan"
            )
            ports[name] = route.listen_port
            if name == "b":
                assert ports["a"] in reserved_ports(regs[0], include_host_ledger=True)
        assert ports["a"] != ports["b"]
        assert 22430 <= ports["a"] <= 22440
        assert 22430 <= ports["b"] <= 22440
    finally:
        for reg in regs:
            reg.close()


# ---- BUG-1141 -------------------------------------------------------------


def test_bug1141_shared_private_listener_restricts_sources_per_entry() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:a:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "a",
                "instance_identity": "id-a",
                "aliases": ("demo-a",),
            },
            {
                "entry_id": "private:b:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("10.0.0.0/8",),
                "upstream_port": 21002,
                "instance_id": "b",
                "instance_identity": "id-b",
                "aliases": ("demo-b",),
            },
        ],
    )
    text = render_plan_config(
        plan,
        admin_port=20199,
        global_options=["auto_https disable_redirects", "skip_install_trust"],
    )
    assert "@lwa_src_0 {" in text
    assert "@lwa_src_1 {" in text
    block0 = text.split("@lwa_src_0 {", 1)[1].split("}", 1)[0]
    block1 = text.split("@lwa_src_1 {", 1)[1].split("}", 1)[0]
    assert "remote_ip 192.168.1.0/24" in block0 and "path /demo-a /demo-a/*" in block0
    assert "remote_ip 10.0.0.0/8" in block1 and "path /demo-b /demo-b/*" in block1
    assert "respond 403" in text
    # 不会把两个来源并集放进同一个 remote_ip 规则。
    assert "remote_ip 192.168.1.0/24 10.0.0.0/8" not in text


# ---- BUG-1142 -------------------------------------------------------------


def test_bug1142_protected_recovery_clears_block_only_with_confirmation_and_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = Config(
                staticGateway="caddy",
                gatewayTls="off",
                visibility=WorkspaceVisibilityPolicy(
                    management=ManagementPolicy(scope="local"),
                    applicationDefault={"private": []},
                ),
            )
            self._main = self.ws.static_gateway / "Caddyfile"

        def detect_backend(self) -> str:
            return "caddy"

        def main_config_path(self) -> Path:
            return self._main

    class _ReadySocket:
        def __enter__(self) -> "_ReadySocket":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: _ReadySocket())
    gw = _ApplyGateway(tmp_path / "gw")
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8088,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            }
        ],
    )

    def current_runtime() -> dict[str, str]:
        if not gw._main.is_file():
            return {}
        text = gw._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    state_path = apply_mod.state_path(gw.ws)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(
            {
                "block_reuse": True,
                "status": "unknown",
                "stage": "rollback_failed",
                "applied_digest": plan.digest(),
                "applied_plan": plan.to_dict(),
            }
        ),
        encoding="utf-8",
    )
    # 未确认时普通 apply 仍被阻断。
    with pytest.raises(GatewayApplyError, match="阻止复用"):
        apply_mod.apply_route_plan(
            gw,
            plan,
            validator=lambda _p, _t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=current_runtime,
        )
    with pytest.raises(VisibilityPolicyError):
        recover_blocked_plan(gw, plan, confirmed_by="", reason="manual")

    def broken_runtime() -> dict[str, Any]:
        raise OSError("admin unavailable")

    with pytest.raises(GatewayApplyError) as exc_info:
        recover_blocked_plan(
            gw,
            plan,
            confirmed_by="alice",
            reason="manual verified",
            validator=lambda _p, _t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=broken_runtime,
        )
    assert exc_info.value.stage == "recovery_runtime_unavailable"
    assert json.loads(state_path.read_text(encoding="utf-8"))["block_reuse"] is True

    result = recover_blocked_plan(
        gw,
        plan,
        confirmed_by="alice",
        reason="manual verified",
        validator=lambda _p, _t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
        target_probes=[{"url": "http://192.168.1.10:8088/demo/"}],
        probe_runner=lambda _probe: True,
    )
    assert result["ok"] is True
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["block_reuse"] is False
    assert state["status"] == "verified"
    assert state["recovery_confirmed_by"] == "alice"
    assert state["recovery_reason"] == "manual verified"
    assert state["recovery_runtime_sha256"]
    assert state["recovery_target_digest"] == plan.digest()

    # 已恢复后再次调用必须显式拒绝，避免误用。
    with pytest.raises(GatewayApplyError) as again:
        recover_blocked_plan(gw, plan, confirmed_by="alice", reason="again")
    assert again.value.stage == "not_blocked"


def test_bug1142_adapter_recovery_replays_only_currently_authorized_intersection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        route = lambda iid, port, alias: {  # noqa: E731
            "entry_id": f"private:{iid}:lan",
            "workspace_id": "ws",
            "scope": "private",
            "access_mode": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.10",
            "listen_port": port,
            "protocol": "http",
            "allowed_sources": ("192.168.1.0/24",),
            "upstream_port": 21000 + port % 100,
            "instance_id": iid,
            "instance_identity": f"id-{iid}",
            "aliases": (alias,),
        }
        previous = compile_route_plan("ws", [route("a", 8081, "a"), route("b", 8082, "b")])
        fresh = compile_route_plan("ws", [route("b", 8082, "b"), route("c", 8083, "c")])
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state", lambda *_a, **_k: fresh)
        monkeypatch.setattr(adapter, "_safe_previous_plan", lambda: previous)
        captured: dict[str, Any] = {}

        def fake_recover(gateway: Any, target: RoutePlan, **kwargs: Any) -> dict[str, Any]:
            captured["gateway"] = gateway
            captured["target"] = target
            captured["kwargs"] = kwargs
            return {"ok": True, "status": "verified", "digest": target.digest()}

        monkeypatch.setattr(adapter_mod, "recover_blocked_plan", fake_recover)
        result = adapter.recover_blocked_routes(confirmed_by="alice", reason="verified")
        assert result["recovered"] is True
        target = captured["target"]
        assert {r.instance_id for r in target.routes} == {"b"}
        assert "c" not in {r.instance_id for r in target.routes}
        assert "a" not in {r.instance_id for r in target.routes}
        assert captured["kwargs"]["confirmed_by"] == "alice"
        assert captured["kwargs"]["reason"] == "verified"
    finally:
        reg.close()


# ---- BUG-1143 -------------------------------------------------------------


def test_bug1143_tailscale_ipv6_timeout_is_not_verified_and_only_prunes_ipv6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = Config(staticGateway="caddy", gatewayTls="off")
            self._main = self.ws.static_gateway / "Caddyfile"

        def detect_backend(self) -> str:
            return "caddy"

        def main_config_path(self) -> Path:
            return self._main

    class _ReadySocket:
        def __enter__(self) -> "_ReadySocket":
            return self

        def __exit__(self, *_exc: object) -> bool:
            return False

    def fake_connect(address: Any, *_a: Any, **_k: Any) -> Any:
        host = address[0] if isinstance(address, tuple) else str(address)
        if host == "fd7a:115c:a1e0::8":
            raise TimeoutError("simulated IPv6 timeout")
        return _ReadySocket()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    gw = _ApplyGateway(tmp_path / "gw")
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "private:demo:ts-v4",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv4",
                "listen_host": "100.64.0.8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("100.64.0.8",),
                "allowed_sources": ("100.64.0.0/10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:ts-v6",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "tls_names": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
            {
                "entry_id": "private:demo:lan",
                "workspace_id": "ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8080,
                "protocol": "http",
                "allowed_sources": ("192.168.1.0/24",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "aliases": ("demo",),
            },
        ],
    )

    def current_runtime() -> dict[str, str]:
        text = gw._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    result = apply_mod.apply_route_plan(
        gw,
        plan,
        validator=lambda _p, _t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
    )
    assert result["ok"] is True
    state = apply_mod.read_apply_state(gw.ws) or {}
    applied = RoutePlan.from_dict(state["applied_plan"])
    assert all(r.listen_host != "fd7a:115c:a1e0::8" for r in applied.routes)
    assert {r.listen_host for r in applied.routes} == {"100.64.0.8", "192.168.1.10"}
    assert any("Tailscale IPv6" in warning for warning in applied.warnings)
    assert apply_mod._default_probe({"url": "http://127.0.0.1:1/", "allow_timeout": True}) is False


# ---- BUG-1144 -------------------------------------------------------------


def test_bug1144_lan_cidr_rejects_host_bits_with_canonical_hint() -> None:
    with pytest.raises(ValueError, match=r"主机位越界.*192\.168\.1\.0/24"):
        validate_lan_cidr("192.168.1.7/24")
    assert validate_lan_cidr("192.168.1.0/24") == "192.168.1.0/24"
    with pytest.raises(ValueError, match="IPv6"):
        validate_lan_cidr("fd00::/8")


# ---- BUG-1145 -------------------------------------------------------------


def test_bug1145_operations_same_second_tie_break_by_rowid_desc(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws)
        create_operation(reg, operation_id="op-a", kind="apply", payload={"x": 1})
        create_operation(reg, operation_id="op-b", kind="apply", payload={"x": 2})
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_operations SET created_at = '2026-12-17T00:00:00'"
            )
        ops = list_operations(reg, limit=10)
        assert [op["operation_id"] for op in ops[:2]] == ["op-b", "op-a"]
    finally:
        reg.close()


# ---- BUG-1146 -------------------------------------------------------------


def test_bug1146_pending_public_reservation_reason_not_prematurely_active(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws)
        gateway = _GatewayFake()
        cfg = load_config(ws)
        on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
        apply_outlet_change(
            ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gateway
        )
        cfg = load_config(ws)
        seen: list[list[dict[str, Any]]] = []
        original_apply = gateway.apply_visibility

        def capture_apply(plan: dict[str, Any]) -> dict[str, Any]:
            if (plan.get("target_policy") or {}).get("public"):
                seen.append([dict(row) for row in active_reservations(reg)])
                raise RuntimeError("simulated gateway failure")
            return original_apply(plan)

        gateway.apply_visibility = capture_apply  # type: ignore[method-assign]
        p = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            config=cfg,
            gateway=gateway,
        )
        with pytest.raises(Exception) as caught:
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42560,
                preview_digest=p["confirmation_digest"],
                confirmed=True,
                config=cfg,
                gateway=gateway,
            )
        assert seen, f"应捕获到网关应用前的保留记录：{caught.value}"
        rows = [row for row in seen[0] if int(row.get("port") or 0) == 42560]
        assert rows
        assert rows[0]["reason"].startswith("pending public grant")
        assert "active public grant" not in rows[0]["reason"]

        # 成功后原因才转为 active public grant。
        gateway.apply_visibility = original_apply  # type: ignore[method-assign]
        p2 = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42560,
            preview_digest=p2["confirmation_digest"],
            confirmed=True,
            config=cfg,
            gateway=gateway,
        )
        active = [
            row for row in active_reservations(reg) if int(row.get("port") or 0) == 42560
        ]
        assert active and active[0]["reason"].startswith("active public grant")
    finally:
        reg.close()


def test_bug1146_release_reservation_cli_requires_confirmation_and_evidence(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws)
        reserve_resource(
            reg,
            port=42570,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            instance_identity="id-demo",
            purpose="public",
            reason="pending public grant (op-test)",
        )
    finally:
        reg.close()
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access", "release-reservation"]
    missing_confirm = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--listen-host",
            "127.0.0.1",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--active-connections",
            "0",
            "--backend-clear",
            "--external-mapping",
            "confirmed_removed",
            "--json",
        ],
    )
    assert missing_confirm.exit_code != 0
    assert "missing_confirmation" in missing_confirm.stdout

    missing_evidence = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--listen-host",
            "127.0.0.1",
            "--confirm",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--json",
        ],
    )
    assert missing_evidence.exit_code != 0
    assert "核实证据" in missing_evidence.stdout

    ok = runner.invoke(
        app,
        [
            *base,
            "--port",
            "42570",
            "--family",
            "ipv4",
            "--listen-host",
            "127.0.0.1",
            "--confirm",
            "--confirmed-by",
            "alice",
            "--reason",
            "manual verified clean",
            "--active-connections",
            "0",
            "--backend-clear",
            "--external-mapping",
            "confirmed_removed",
            "--json",
        ],
    )
    assert ok.exit_code == 0, ok.output
    payload = json.loads(ok.stdout)
    assert payload["ok"] is True
    reservation = payload["reservation"]
    assert reservation["state"] == "released"
    assert reservation["release_confirmed_by"] == "alice"
    assert reservation["release_reason"] == "manual verified clean"

    # 直接使用 store 的无证据调用仍被拒绝。
    reg = Registry(ws.db_path)
    reg.open()
    try:
        with pytest.raises(VisibilityPolicyError):
            release_reservation(
                reg,
                port=42570,
                listen_host="127.0.0.1",
                verified_clear=True,
                confirmed_by="alice",
                release_reason="x",
                release_evidence={},
            )
    finally:
        reg.close()
