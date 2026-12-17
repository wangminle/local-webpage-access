"""W06 私网端口映射持久化失败、管理与应用共用 Tailscale IPv6 的回归。"""

from __future__ import annotations

import contextlib
import dataclasses
import socket
import sqlite3
from pathlib import Path

import pytest

from local_webpage_access import config, visibility_apply, visibility_gateway_adapter
from local_webpage_access import visibility_routes as routes
from local_webpage_access import visibility_store
from local_webpage_access.config import Config, PortPool
from local_webpage_access.errors import RegistryError
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import ManagementPolicy, WorkspaceVisibilityPolicy
from tests.scripts.test_visibility_round9_bugfixes import (
    _candidate,
    _dual_stack_snapshot,
    _seed,
    _workspace,
)


@pytest.fixture
def private_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setattr(routes, "is_port_in_use", lambda *_a, **_kw: False)
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, private=["lan", "tailscale"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="internal",
            portPool=PortPool(start=19111, end=19121),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="tailscale"),
                lanNetworks=["192.168.1.0/24"],
            ),
        )
        yield ws, reg, cfg
    finally:
        reg.close()


def _compile(ws, reg, cfg):
    return routes.compile_workspace_routes_from_state(
        ws, cfg, reg, lan_evidence=[_candidate()], tailscale_snapshot=_dual_stack_snapshot()
    )


def _check_ledgers(reg):
    mapping = routes._load_private_gateway_ports(reg)
    expected = {item["port"] for item in mapping.values()}
    assert set(reg.instance_ports("demo")) == expected
    assert visibility_store.reserved_ports(reg, include_host_ledger=False) == expected
    with contextlib.closing(visibility_store._host_connect()) as conn:
        rows = conn.execute("SELECT port FROM host_visibility_reservations WHERE state='reserved'")
        assert sorted(row["port"] for row in rows) == sorted(expected)
    return mapping


@pytest.mark.parametrize("existing", [False, True])
def test_private_mapping_write_error_aborts_allocation(private_workspace, existing):
    ws, reg, cfg = private_workspace
    if existing:
        _compile(ws, reg, cfg)
    before = _check_ledgers(reg)
    # 拒绝真实元数据写入，既覆盖首次分配也覆盖已有端口刷新。
    reg.conn.execute("""
        CREATE TEMP TRIGGER reject_mapping BEFORE INSERT ON workspace_meta
        WHEN NEW.key='visibility_private_gateway_ports'
             AND instr(NEW.value, 'demo:tailscale:ipv4') > 0
        BEGIN SELECT RAISE(ABORT, 'mapping write failed'); END
    """)
    with pytest.raises(RegistryError, match="mapping write failed"):
        _compile(ws, reg, cfg)
    after = _check_ledgers(reg)
    if existing:
        assert after == before
    else:
        assert "demo:tailscale:ipv4" not in after
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    recovered = _check_ledgers(reg)
    assert len(recovered) == 3
    _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == recovered


def test_workspace_commit_failure_aborts_host_reservation(private_workspace, monkeypatch):
    ws, reg, cfg = private_workspace

    # 在映射语句已执行、工作区 COMMIT 尚未完成时拒绝一次提交。
    class LockedOnCommit(sqlite3.Connection):
        armed = False

        def execute(self, sql, parameters=()):
            if (
                "INSERT OR REPLACE INTO workspace_meta" in sql
                and parameters[0] == routes._PRIVATE_PORT_META_KEY
            ):
                self.armed = True
            if self.armed and sql == "COMMIT":
                self.armed = False
                raise sqlite3.OperationalError("database is locked")
            return super().execute(sql, parameters)

    reg.close()
    original = sqlite3.connect
    with monkeypatch.context() as mp:
        mp.setattr(sqlite3, "connect", lambda *a, **kw: original(*a, factory=LockedOnCommit, **kw))
        reg.open()
    with pytest.raises(RegistryError, match="database is locked"):
        _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == {}
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    assert len(_check_ledgers(reg)) == 3


def test_host_commit_failure_retries_same_local_mapping(private_workspace, monkeypatch):
    ws, reg, cfg = private_workspace
    original = visibility_store._host_connect

    def deny_commit(action, arg, *_):
        if action == sqlite3.SQLITE_TRANSACTION and arg == "COMMIT":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def failing_host():
        conn = original()
        conn.set_authorizer(deny_commit)
        return conn

    with monkeypatch.context() as mp:
        mp.setattr(visibility_store, "_host_connect", failing_host)
        with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
            _compile(ws, reg, cfg)
    first = routes._load_private_gateway_ports(reg)
    assert len(first) == 1
    reg.close()
    reg.open()
    _compile(ws, reg, cfg)
    recovered = _check_ledgers(reg)
    assert len(recovered) == 3
    assert all(recovered[key] == entry for key, entry in first.items())


def test_unwritten_mapping_cannot_reserve_a_port(private_workspace):
    ws, reg, cfg = private_workspace
    reg.conn.execute("""
        CREATE TEMP TRIGGER ignore_mapping BEFORE INSERT ON workspace_meta
        WHEN NEW.key='visibility_private_gateway_ports'
        BEGIN SELECT RAISE(IGNORE); END
    """)
    with pytest.raises(RegistryError, match="端口映射"):
        _compile(ws, reg, cfg)
    assert _check_ledgers(reg) == {}


@pytest.mark.parametrize(
    "failure", [TimeoutError, ConnectionRefusedError, OSError, "probe", "only_ipv6"]
)
def test_shared_management_ipv6_failure_keeps_healthy_routes(
    private_workspace, monkeypatch: pytest.MonkeyPatch, failure
):
    ws, reg, cfg = private_workspace
    plan = _compile(ws, reg, cfg)
    if failure == "only_ipv6":
        plan = dataclasses.replace(
            plan,
            routes=tuple(
                r for r in plan.routes if r.access_mode != "tailscale" or r.address_family == "ipv6"
            ),
        )
    gateway = StaticVisibilityGateway(ws, cfg)
    monkeypatch.setattr(gateway.static, "inspect_caddy_owner", lambda: {"owner": "none"})
    monkeypatch.setattr(gateway.static, "detect_backend", lambda: "caddy")
    v6 = _dual_stack_snapshot()["ipv6"]
    assert {r.scope for r in plan.routes if r.listen_host == v6} == {"management", "private"}

    def connect(address, **_kwargs):
        if address[0] == v6 and failure != "probe":
            error = TimeoutError if failure == "only_ipv6" else failure
            raise error("IPv6 unavailable")
        return contextlib.nullcontext()

    def runtime():
        text = gateway.static.main_config_path().read_text(encoding="utf-8")
        digest = next(
            line.split(":", 1)[1].strip()
            for line in text.splitlines()
            if line.startswith("# visibility-plan:")
        )
        return {"_lwa_plan_digest": digest}

    def apply(gw, candidate, **kwargs):
        return visibility_apply.apply_route_plan(
            gw,
            candidate,
            validator=lambda *_: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=runtime,
            **kwargs,
        )

    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(config, "load_config", lambda _ws: cfg)
    monkeypatch.setattr(
        visibility_gateway_adapter, "compile_workspace_routes_from_state", lambda *_: plan
    )
    monkeypatch.setattr(visibility_gateway_adapter, "apply_route_plan", apply)
    monkeypatch.setattr(gateway, "_run_target_probe", lambda probe: v6 not in probe["url"])
    monkeypatch.setattr(gateway, "_probe_tls_certificate", lambda host, port: {"ok": host != v6})
    result = gateway.apply_management_route()
    applied = routes.load_route_manifest(ws)
    assert result["planDigest"] == applied.digest()
    if failure == "only_ipv6":
        assert not result["newEntryVerified"]
        assert result["managementEntries"] == []
        assert "没有可核实的远程管理入口" in result["reason"]
        assert {r.listen_host for r in applied.by_scope("private")} == {"192.168.1.10"}
        return
    assert result["newEntryVerified"], result["reason"]
    assert [r["listenHost"] for r in result["managementEntries"]] == ["100.64.0.8"]
    assert {r.listen_host for r in applied.by_scope("private")} == {"192.168.1.10", "100.64.0.8"}
    assert [r.listen_host for r in applied.by_scope("management")] == ["100.64.0.8"]
    assert any("IPv6" in warning and "管理" in warning for warning in applied.warnings)
