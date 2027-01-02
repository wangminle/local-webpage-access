"""迁移回滚的身份与阶段边界。每例使用独立工作区和 Registry。"""
import sqlite3
from pathlib import Path

import pytest

from local_webpage_access import port_migration as pm
from local_webpage_access.config import load_config
from local_webpage_access.doctor import _verify_caddy_process_identity
from local_webpage_access.visibility_store import begin_public_retraction, set_instance_policy
from tests.scripts.test_audit_fixes_v0116_bugs import _seed_migration_ws


@pytest.fixture
def migration(tmp_path, monkeypatch):
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda *_: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *_: "closed")
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    opts = dict(
        operation_id="test-recovery", route_applier=lambda *_: {"ok": True},
        service_restarter=lambda *_: True,
    )
    pm.apply_port_migration(ws, preview_digest=preview["digest"], confirmed=True,
                            listeners=[], host_reservations=[], **opts)
    return ws, opts


def test_bug1610_public_retraction_stays_in_progress(tmp_path):
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    backup = tmp_path / "before.db"
    try:
        set_instance_policy(reg, "demo", {"private": [], "public": {
            "mode": "direct", "addressFamily": "ipv4",
            "listenHost": "203.0.113.10", "listenPort": 24001,
        }})
        pm._backup_sqlite(ws.db_path, backup)
        begin_public_retraction(reg, "demo")
    finally:
        reg.close()
    live = pm._capture_live_auth_state(ws)
    pm._restore_sqlite_file(backup, ws.db_path)
    pm._preserve_live_revocations(ws, live)
    with sqlite3.connect(ws.db_path) as conn:
        assert conn.execute("SELECT status FROM visibility_grants WHERE scope='public'").fetchall() == [
            ("revoking",)
        ]
        assert conn.execute("SELECT operation_stage FROM visibility_identities").fetchone() == (
            "retracting",
        )


@pytest.mark.parametrize("key", ["operationId", "previewDigest"])
def test_bug1612_incomplete_journal_cannot_authorize_snapshot(migration, key):
    ws, opts = migration
    journal = pm.read_port_migration_journal(ws)
    del journal[key]
    pm._write_journal(ws, journal)
    opts.pop("operation_id")
    with pytest.raises(pm.PortMigrationError, match="快照") as error:
        pm.rollback_port_migration(ws, **opts)
    assert error.value.code == "snapshot_mismatch"
    assert load_config(ws).managerPort == 17800


def test_bug1613_restart_intent_does_not_count_as_completed(migration):
    ws, _ = migration
    journal = pm.read_port_migration_journal(ws)
    journal["servicesSwitched"] = False
    journal["restartedServices"] = ["manager"]
    calls = []
    pm._switch_services(ws, journal, load_config(ws),
                        service_restarter=lambda name, *_: calls.append(name))
    assert calls == ["manager"]
    assert journal["restartedServices"] == ["manager"]


def test_bug1613_unverified_recovery_is_a_risk(migration):
    ws, opts = migration
    opts["service_restarter"] = lambda *_: {"verified": False}
    result = pm.rollback_port_migration(ws, **opts)
    assert result["status"] == "rolled_back_with_risk"
    assert any(r.get("service") == "manager" for r in result["risks"])


@pytest.mark.parametrize("change", ["recreated", "unreadable", "missing_snapshot"])
def test_bug1615_rollbacks_require_proven_instance_continuity(migration, change, monkeypatch):
    ws, opts = migration
    if change == "recreated":
        with sqlite3.connect(ws.db_path) as conn:
            conn.execute("UPDATE visibility_identities SET identity='new-owner' WHERE instance_id='demo'")
    elif change == "missing_snapshot":
        (pm._snapshot_root(ws) / "registry.db").unlink()
    else:
        def unavailable(_path):
            raise sqlite3.OperationalError("busy")
        monkeypatch.setattr(pm, "_connect_ro", unavailable)
    with pytest.raises(pm.PortMigrationError):
        pm.rollback_port_migration(ws, **opts)
    assert pm.read_port_migration_journal(ws)["status"] == "completed"
    assert load_config(ws).managerPort == 17800
    if change == "recreated":
        with sqlite3.connect(ws.db_path) as conn:
            assert conn.execute("SELECT identity FROM visibility_identities").fetchone() == (
                "new-owner",
            )


@pytest.mark.parametrize("args", ["", "--config /other/Caddyfile", "--config /other --pidfile /other/run/caddy.pid"])
def test_bug1620_unrelated_caddy_must_not_be_probed(tmp_path: Path, args):
    ok, _ = _verify_caddy_process_identity(tmp_path, 42, "/other/caddy", f"/other/caddy run {args}")
    assert not ok


def test_bug1620_workspace_path_with_spaces(tmp_path: Path):
    root = tmp_path / "Local Web"
    cfg = root / "static-gateway" / "Caddyfile"
    cfg.parent.mkdir(parents=True)
    cfg.touch()
    ok, _ = _verify_caddy_process_identity(root, 42, "/bin/caddy", f"/bin/caddy run --config {cfg} --adapter caddyfile")
    assert ok


@pytest.mark.parametrize("port,host", [(17880, "127.0.0.1"), (8080, "192.168.1.10")])
def test_bug1614_confirmed_plaintext_shutdown_checks_previous_bindings(tmp_path, monkeypatch, port, host):
    ws, reg, _ = _seed_migration_ws(
        tmp_path / "ws", gateway_tls="off", static_gateway_port=port,
        legacy_model=True, runtime_kind="static", backend_port=18010,
    )
    reg.close()
    preview = pm.preview_port_migration(ws, listeners=[{"host": host, "port": port}], host_reservations=[])
    assert preview["config"]["legacyPlaintext"]["detected"]
    monkeypatch.setattr(pm, "_migration_listener_state",
                        lambda h, p: "open" if (h, p) == (host, port) else "closed")
    assert pm._check_old_listeners_closed(preview) == [f"{host}:{port} (open)"]


def test_bug1609_orphan_share_metadata_does_not_authorize_route(tmp_path):
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan, write_route_manifest

    ws, reg, identity = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    try:
        set_instance_policy(reg, "demo", {"private": ["lan"], "httpShareScopes": ["lan"]})
        with reg.txn() as tx:
            tx.execute("UPDATE visibility_identities SET state='deleted' WHERE instance_id='demo'")
    finally:
        reg.close()
    route = RouteEntry(
        entry_id="legacy", workspace_id="ws-1", scope="private", access_mode="lan",
        address_family="ipv4", listen_host="192.168.1.10", listen_port=8080,
        protocol="http", instance_id="demo", instance_identity=identity, aliases=("demo",),
        upstream_port=19000, allowed_sources=("192.168.1.0/24",),
    )
    write_route_manifest(ws, RoutePlan(workspace_id="ws-1", routes=(route,), policy_revision=1))
    preview = pm.preview_port_migration(ws, listeners=[], host_reservations=[])
    assert preview["explicitShareLinks"] == []
    assert preview["shares"][0]["status"] == "closed"
