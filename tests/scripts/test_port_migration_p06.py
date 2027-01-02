"""P06 端口收敛迁移、快照、故障恢复与回滚测试。"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path

import pytest

from local_webpage_access.config import (
    NEW_GATEWAY_TLS_PORT,
    NEW_HTTP_SHARE_PORT,
    NEW_MANAGER_PORT,
    NEW_MANAGER_TLS_PORT,
    NEW_PORT_POOL_END,
    NEW_PORT_POOL_START,
    load_config,
)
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
from local_webpage_access.port_migration import (
    PortMigrationError,
    PortMigrationInterrupted,
    apply_port_migration,
    port_migration_status,
    preview_port_migration,
    read_port_migration_journal,
    rollback_port_migration,
)
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_routes import (
    PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
    PRIVATE_PORT_PURPOSE_SHARE_HTTP,
)
from local_webpage_access.visibility_store import (
    _host_connect,
    ensure_instance_identity,
    get_instance_state,
)


def _write_config(ws: Workspace) -> None:
    ws.config_path.write_text(
        """\
managerPort: 17801
managerHost: 0.0.0.0
portPool:
  start: 18000
  end: 19999
staticGateway: caddy
staticGatewayPort: 8080
gatewayTls: internal
gatewayTlsPort: 8443
managerTlsPort: 9443
instanceBindHost: 127.0.0.1
visibility:
  version: 1
  management:
    scope: local
  applicationDefault:
    private: []
  outlet:
    enabled: false
""",
        encoding="utf-8",
    )


def _seed_workspace(tmp_path: Path, *, with_container: bool = False) -> tuple[Workspace, Registry, dict[str, str]]:
    ws = Workspace(tmp_path / "p06ws")
    ws.ensure_workspace_dirs()
    _write_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    identities: dict[str, str] = {}
    # demo 后端越界（19000），kept 在目标池内（18000）
    for iid, port in (("demo", 19000), ("kept", 18000)):
        if with_container and iid == "demo":
            manifest = InstanceManifest(
                id=iid,
                name=iid,
                version="1",
                kind=Kind.NODE,
                runtime=Runtime.DOCKER_COMPOSE,
                servingMode=ServingMode.CONTAINER,
                resourceProfile=ResourceProfile.TINY,
                container=ContainerConfig(
                    projectName="proj-demo",
                    serviceName="app",
                    image="demo:latest",
                    internalPort=3000,
                    hostPort=port,
                    composePath="apps/demo/docker/compose.yaml",
                    dockerfilePath="apps/demo/docker/Dockerfile",
                ),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        else:
            manifest = InstanceManifest(
                id=iid,
                name=iid,
                version="1",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(hostPort=port),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        manifest.save(ws.app_manifest_path(iid))
        reg.upsert_from_manifest(manifest)
        reg.allocate_port(iid, port)
        ensure_instance_identity(reg, iid, default_private=["lan"])
        identities[iid] = str((get_instance_state(reg, iid) or {})["identity"])
    if with_container:
        compose = ws.root / "apps" / "demo" / "docker" / "compose.yaml"
        compose.parent.mkdir(parents=True, exist_ok=True)
        compose.write_text(
            "services:\n  app:\n    image: demo:latest\n    ports:\n      - \"19000:3000\"\n",
            encoding="utf-8",
        )
        (ws.root / "apps" / "demo" / "docker" / ".env").write_text(
            "APP_PORT=19000\n", encoding="utf-8"
        )
    mapping = {
        f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}": {
            "port": 19999,
            "instance_id": "demo",
            "instance_identity": identities["demo"],
            "scope": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.20",
            "purpose": PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS,
        },
        f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}": {
            "port": 19998,
            "instance_id": "demo",
            "instance_identity": identities["demo"],
            "scope": "lan",
            "address_family": "ipv4",
            "listen_host": "192.168.1.20",
            "purpose": PRIVATE_PORT_PURPOSE_SHARE_HTTP,
        },
    }
    with reg.txn() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            ("visibility_private_gateway_ports", json.dumps(mapping)),
        )
    reg.allocate_port("demo", 19999)
    reg.allocate_port("demo", 19998)
    routes = {
        "workspace_id": "ws-p06",
        "policy_revision": 1,
        "routes": [
            {
                "entry_id": "r-demo-alias",
                "workspace_id": "ws-p06",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "demo",
                "instance_identity": identities["demo"],
                "aliases": ["demo"],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 19000,
            },
            {
                "entry_id": "r-kept-alias",
                "workspace_id": "ws-p06",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 8443,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "kept",
                "instance_identity": identities["kept"],
                "aliases": ["kept"],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 18000,
            },
            {
                "entry_id": "r-demo-root",
                "workspace_id": "ws-p06",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.20",
                "listen_port": 19999,
                "protocol": "https",
                "tls": "internal",
                "instance_id": "demo",
                "instance_identity": identities["demo"],
                "aliases": [],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 19000,
            },
            {
                "entry_id": "r-mgmt",
                "workspace_id": "ws-p06",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "aliases": [],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 17801,
            },
        ],
        "warnings": [],
    }
    (ws.static_gateway / "visibility-routes.json").write_text(
        json.dumps(routes, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    # 避开本机真实运行态可能占用的低号池端口，仅用于测试隔离
    with contextlib.closing(_host_connect()) as conn, conn:
        for port in range(18001, 18031):
            conn.execute(
                "INSERT OR REPLACE INTO host_visibility_reservations("
                "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
                "alias, purpose, reason, state, reserved_at) VALUES "
                "(?,'ipv4','192.168.1.99','other-ws','other','oid','', 'private_dedicated',"
                "'test isolation','reserved','2026-12-28T00:00:00+08:00')",
                (port,),
            )
    return ws, reg, identities


def _preview(ws: Workspace) -> dict:
    return preview_port_migration(ws, listeners=[])


def test_apply_requires_confirmation_and_fresh_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    before = ws.config_path.read_text(encoding="utf-8")
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(ws, preview_digest=preview["digest"], confirmed=False)
    assert exc.value.code == "confirmation_required"
    assert ws.config_path.read_text(encoding="utf-8") == before
    # 漂移：摘要不匹配必须拒绝且零写入
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(ws, preview_digest="not-the-digest", confirmed=True)
    assert exc.value.code == "stale_preview"
    assert ws.config_path.read_text(encoding="utf-8") == before
    assert read_port_migration_journal(ws) is None


def test_apply_migrates_config_registry_routes_compose_and_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_validate_recovery_channel", lambda *a, **k: None)
    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, identities = _seed_workspace(tmp_path, with_container=True)
    reg.close()
    preview = _preview(ws)
    calls: list[str] = []
    seen_configs: list[object] = []
    restarts: list[str] = []

    def route_applier(ws_arg, cfg):
        calls.append("route")
        seen_configs.append(cfg)
        return {"ok": True, "status": "verified", "planDigest": "x"}

    def restarter(name, ws_arg, cfg):
        restarts.append(name)
        return {"ok": True}

    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-1",
        route_applier=route_applier,
        service_restarter=restarter,
        verification_hook=lambda ctx: {"ok": True},
        listeners=[],
    )
    assert result["status"] == "completed"
    assert result["operationId"] == "op-1"
    assert calls == ["route"]
    assert restarts == ["manager"]
    cfg = load_config(ws)
    assert cfg.managerPort == NEW_MANAGER_PORT
    assert cfg.managerHost == "127.0.0.1"
    assert cfg.gatewayTlsPort == NEW_GATEWAY_TLS_PORT
    assert cfg.managerTlsPort == NEW_MANAGER_TLS_PORT
    assert cfg.staticGatewayPort == NEW_HTTP_SHARE_PORT
    assert cfg.gatewayPlainPort is None
    assert (cfg.portPool.start, cfg.portPool.end) == (NEW_PORT_POOL_START, NEW_PORT_POOL_END)
    assert seen_configs and seen_configs[0].managerPort == NEW_MANAGER_PORT
    # registry: 越界 19000 迁移到目标池，旧端口登记释放，专口映射更新
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.port_owner(19000) is None
        new_port = reg.instance_ports("demo")[0]
        assert NEW_PORT_POOL_START <= new_port <= NEW_PORT_POOL_END
        assert reg.port_owner(new_port) == "demo"
        mapping = json.loads(
            reg._fetchone(
                "SELECT value FROM workspace_meta WHERE key = ?",
                ("visibility_private_gateway_ports",),
            )["value"]
        )
        https_entry = mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}"]
        share_entry = mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}"]
        assert https_entry["purpose"] == PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS
        assert share_entry["purpose"] == PRIVATE_PORT_PURPOSE_SHARE_HTTP
        assert https_entry["port"] != 19999
        assert share_entry["port"] != 19998
        assert NEW_PORT_POOL_START <= https_entry["port"] <= NEW_PORT_POOL_END
        # 旧后端口登记与旧专口保留已清理，新专口保持保留
        assert reg.port_owner(19999) is None
        assert reg.port_owner(19998) is None
        with contextlib.closing(_host_connect()) as h:
            host_old = h.execute(
                "SELECT COUNT(*) FROM host_visibility_reservations "
                "WHERE port IN (19999, 19998) AND state = 'reserved'"
            ).fetchone()[0]
            host_new = h.execute(
                "SELECT COUNT(*) FROM host_visibility_reservations "
                "WHERE workspace_id = ? AND state = 'reserved'",
                (result["workspaceId"],),
            ).fetchone()[0]
        assert host_old == 0
        assert host_new >= 2
    finally:
        reg.close()
    # manifest/compose/.env 全部随 hostPort 更新
    manifest = json.loads(ws.app_manifest_path("demo").read_text(encoding="utf-8"))
    assert manifest["container"]["hostPort"] == new_port
    compose_text = (ws.root / "apps" / "demo" / "docker" / "compose.yaml").read_text(encoding="utf-8")
    assert f"{new_port}:3000" in compose_text and "19000:3000" not in compose_text
    assert f"APP_PORT={new_port}" in (ws.root / "apps" / "demo" / "docker" / ".env").read_text(encoding="utf-8")
    # 新路由清单/快照/期刊状态
    assert port_migration_status(ws)["present"] is True
    assert Path(result["journalPath"]).is_file()
    assert (Path(result["snapshotDir"]) / "snapshot.json").is_file()
    # 重复执行幂等：不再调用 route/restart，不重复分配
    again = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-1",
        route_applier=lambda *a: calls.append("again"),
        service_restarter=restarter,
        listeners=[],
    )
    assert again["idempotent"] is True
    assert again["operationId"] == "op-1"
    assert calls == ["route"] and restarts == ["manager"]
    reg = Registry(ws.db_path)
    reg.open()
    try:
        # 双账本契约：后端口与换号后的专口都在 ports 表，旧端口已清理。
        assert reg.instance_ports("demo") == sorted(
            {new_port, https_entry["port"], share_entry["port"]}
        )
        reserved_ports = {
            int(r["port"])
            for r in reg._fetchall(
                "SELECT port FROM visibility_reservations WHERE instance_id = 'demo' AND state = 'reserved'"
            )
        }
        assert {https_entry["port"], share_entry["port"]}.issubset(reserved_ports)
    finally:
        reg.close()


@pytest.mark.parametrize("stage", ["reserve", "rebuild", "reload", "verify", "commit"])
def test_fault_injection_rolls_back_and_restores_consistent_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    before_config = ws.config_path.read_text(encoding="utf-8")
    before_routes = (ws.static_gateway / "visibility-routes.json").read_text(encoding="utf-8")
    before_manifest = ws.app_manifest_path("demo").read_text(encoding="utf-8")
    route_calls: list[str] = []

    def applier(ws_arg, cfg):
        route_calls.append("apply")
        return {"ok": True, "status": "verified"}

    def flt(name: str):
        return RuntimeError(f"injected {name}") if name == stage else None

    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id=f"op-{stage}",
            route_applier=applier,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=flt,
            listeners=[],
        )
    result = exc.value.result or {}
    assert result.get("stage") == stage
    assert result.get("status") == "rolled_back"
    assert (result.get("rollback") or {}).get("status") == "rolled_back"
    journal = read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "rolled_back"
    assert ws.config_path.read_text(encoding="utf-8") == before_config
    assert (ws.static_gateway / "visibility-routes.json").read_text(encoding="utf-8") == before_routes
    assert ws.app_manifest_path("demo").read_text(encoding="utf-8") == before_manifest
    # 回滚后旧配置、旧端口、旧映射全部恢复；目标端口无残留分配/保留
    cfg = load_config(ws)
    assert cfg.managerPort == 17801 and cfg.staticGatewayPort == 8080
    assert (cfg.portPool.start, cfg.portPool.end) == (18000, 19999)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.port_owner(19000) == "demo"
        assert sorted(reg.instance_ports("demo")) == [19000, 19998, 19999]
        mapping = json.loads(
            reg._fetchone(
                "SELECT value FROM workspace_meta WHERE key = ?",
                ("visibility_private_gateway_ports",),
            )["value"]
        )
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}"]["port"] == 19999
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}"]["port"] == 19998
        # 临时保留已清理
        remaining = reg._fetchall(
            "SELECT * FROM visibility_reservations WHERE state = 'reserved' "
            "AND instance_id = 'demo' AND port NOT IN (19999, 19998)"
        )
        assert remaining == []
    finally:
        reg.close()
    with contextlib.closing(_host_connect()) as h:
        rows = h.execute(
            "SELECT port FROM host_visibility_reservations WHERE state = 'reserved' "
            "AND instance_id = 'demo'"
        ).fetchall()
    assert all(int(r["port"]) in (19999, 19998) for r in rows)
    # reload 故障发生在路由重载前，仅回滚时应用一次旧路由；
    # verify/commit 故障发生在路由重载后，回滚时再应用一次旧路由。
    if stage in ("verify", "commit"):
        assert route_calls == ["apply", "apply"]
    elif stage == "reload":
        assert route_calls == ["apply"]
    else:
        assert route_calls == []


@pytest.mark.parametrize("stage", ["reserve", "rebuild", "reload", "verify", "commit"])
def test_interrupted_migration_resumes_idempotently_without_duplicate_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    calls: list[str] = []

    def flt(name: str):
        if name == stage:
            return PortMigrationInterrupted(
                f"interrupted at {name}", stage=name, code="interrupted"
            )
        return None

    with pytest.raises(PortMigrationInterrupted):
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-resume",
            route_applier=lambda ws_arg, cfg: (calls.append("route"), {"ok": True, "status": "verified"})[1],
            service_restarter=lambda *a: {"ok": True},
            fault_injector=flt,
            listeners=[],
        )
    journal = read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "in_progress"
    assert journal["stage"] == {
        "reserve": "reserved",
        "rebuild": "dedicated",
        "reload": "config_written",
        "verify": "verified",
        "commit": "verified",
    }[stage]
    # 续跑使用同摘要/操作标识完成；无第二次故障
    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-resume",
        route_applier=lambda ws_arg, cfg: (calls.append("route"), {"ok": True, "status": "verified"})[1],
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert result["status"] == "completed"
    assert calls == ["route"]
    cfg = load_config(ws)
    assert cfg.managerPort == NEW_MANAGER_PORT
    assert cfg.staticGatewayPort == NEW_HTTP_SHARE_PORT
    assert (cfg.portPool.start, cfg.portPool.end) == (NEW_PORT_POOL_START, NEW_PORT_POOL_END)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        ports = reg.instance_ports("demo")
        # 后端口 + 两个换号专口（双账本契约），无重复分配。
        assert len(ports) == len(set(ports)) == 3
        assert reg.port_owner(19000) is None
        with contextlib.closing(_host_connect()) as h:
            target_rows = h.execute(
                "SELECT port, alias FROM host_visibility_reservations "
                "WHERE instance_id = 'demo' AND state = 'reserved'"
            ).fetchall()
        target_ports = [int(r["port"]) for r in target_rows if not r["alias"]]
        assert len(target_ports) == len(set(target_ports)) == 2
        backend_ports = set(ports) - set(target_ports)
        assert len(backend_ports) == 1
        new_port = backend_ports.pop()
        assert NEW_PORT_POOL_START <= new_port <= NEW_PORT_POOL_END
        assert set(ports) == {new_port, *target_ports}
    finally:
        reg.close()
    # 完成后重复调用同 digest 幂等返回
    again = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-resume",
        route_applier=lambda *a: calls.append("again"),
        listeners=[],
    )
    assert again["idempotent"] is True
    assert calls == ["route"]


def test_backup_failure_aborts_without_mutations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    before = ws.config_path.read_text(encoding="utf-8")

    def fail_snapshot(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(pm, "_create_snapshot", fail_snapshot)
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws, preview_digest=preview["digest"], confirmed=True, listeners=[]
        )
    assert exc.value.code == "backup_failed"
    assert (exc.value.result or {}).get("status") == "aborted"
    assert ws.config_path.read_text(encoding="utf-8") == before
    journal = read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "aborted"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert sorted(reg.instance_ports("demo")) == [19000, 19998, 19999]
        assert not any(18000 <= p <= 18999 for p in reg.instance_ports("demo"))
        assert reg._fetchall("SELECT * FROM visibility_reservations WHERE state='reserved'") == []
    finally:
        reg.close()


def test_reserve_race_releases_temporary_allocations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm
    import local_webpage_access.visibility_store as vs

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    calls = {"n": 0}

    def conflict(*a, **k):
        calls["n"] += 1
        raise RuntimeError("host ledger race")

    monkeypatch.setattr(vs, "reserve_resource", conflict)
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-race",
            route_applier=lambda *a: {"ok": True, "status": "verified"},
            listeners=[],
        )
    assert exc.value.code == "port_race"
    assert (exc.value.result or {}).get("stage") == "reserve"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert sorted(reg.instance_ports("demo")) == [19000, 19998, 19999]
        assert reg.port_owner(19000) == "demo"
        assert reg._fetchall("SELECT * FROM visibility_reservations WHERE state='reserved'") == []
    finally:
        reg.close()


def test_legacy_plaintext_requires_close_choice_and_stays_closed_after_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        """\
managerPort: 17800
portPool: {start: 18000, end: 19999}
staticGateway: caddy
staticGatewayPort: 8080
gatewayTls: off
instanceBindHost: 127.0.0.1
""",
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open(migrate_schema=True)
    try:
        manifest = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=18000),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        reg.allocate_port("demo", 18000)
        ensure_instance_identity(reg, "demo", default_private=[])
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
    finally:
        reg.close()
    routes = {
        "workspace_id": "legacy-ws",
        "policy_revision": 1,
        "routes": [
            {
                "entry_id": "r-legacy-http",
                "workspace_id": "legacy-ws",
                "scope": "private",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 8080,
                "protocol": "http",
                "tls": "off",
                "instance_id": "demo",
                "instance_identity": identity,
                "aliases": ["demo"],
                "allowed_sources": ["192.168.1.0/24"],
                "serve": "proxy",
                "upstream_port": 18000,
            }
        ],
        "warnings": [],
    }
    (ws.static_gateway / "visibility-routes.json").write_text(
        json.dumps(routes, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    preview = _preview(ws)
    assert preview["model"] == "legacy"
    assert preview["config"]["legacyPlaintext"]["detected"] is True
    assert preview["config"]["legacyPlaintext"]["becomesShareAuthorization"] is False
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws, preview_digest=preview["digest"], confirmed=True, listeners=[]
        )
    assert exc.value.code == "legacy_plaintext_choice_required"
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            legacy_plaintext_choice="keep",
            listeners=[],
        )
    assert exc.value.code == "invalid_legacy_plaintext_choice"
    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        legacy_plaintext_choice="close",
        operation_id="op-legacy",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert result["status"] == "completed"
    assert result["legacyPlaintextChoice"] == "close"
    cfg = load_config(ws)
    assert cfg.staticGatewayPort is None
    assert cfg.gatewayPlainPort is None
    # 不自动创建任何 HTTP 分享授权
    reg = Registry(ws.db_path)
    reg.open()
    try:
        metas = reg._fetchall(
            "SELECT key, value FROM workspace_meta WHERE key LIKE 'visibility_http_share_scopes:%'"
        )
        assert metas == []
    finally:
        reg.close()
    rb = rollback_port_migration(
        ws,
        operation_id="op-legacy",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    cfg_after = load_config(ws)
    # 回滚恢复其余旧配置，但旧全量明文必须保持关闭
    assert cfg_after.staticGatewayPort is None
    assert cfg_after.gatewayPlainPort is None


def test_rollback_completed_migration_restores_old_ports_and_reservations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm
    from local_webpage_access.visibility_store import reserve_resource

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, identities = _seed_workspace(tmp_path)
    try:
        wsid = reg.get_or_create_workspace_id()
        for port in (19999, 19998):
            reserve_resource(
                reg,
                port=port,
                address_family="ipv4",
                listen_host="192.168.1.20",
                instance_id="demo",
                instance_identity=identities["demo"],
                purpose="private_dedicated",
                reason="旧专口保留",
                workspace_id=wsid,
            )
        reg.allocate_port("demo", 19999)
        reg.allocate_port("demo", 19998)
    finally:
        reg.close()
    preview = _preview(ws)
    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-rb",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert result["status"] == "completed"
    cleanup = result["cleanup"]
    assert len(cleanup["releasedOldDedicatedReservations"]) == 2
    rb = rollback_port_migration(
        ws,
        operation_id="op-rb",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    cfg = load_config(ws)
    assert cfg.managerPort == 17801
    assert cfg.staticGatewayPort == 8080
    assert (cfg.portPool.start, cfg.portPool.end) == (18000, 19999)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.port_owner(19000) == "demo"
        for port in (19999, 19998):
            row = reg._fetchone(
                "SELECT * FROM visibility_reservations WHERE port = ? AND state = 'reserved'",
                (port,),
            )
            assert row is not None
        mapping = json.loads(
            reg._fetchone(
                "SELECT value FROM workspace_meta WHERE key = ?",
                ("visibility_private_gateway_ports",),
            )["value"]
        )
        assert mapping[f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_PRIMARY_HTTPS}"]["port"] == 19999
    finally:
        reg.close()
    with contextlib.closing(_host_connect()) as h:
        rows = h.execute(
            "SELECT port FROM host_visibility_reservations WHERE state = 'reserved' "
            "AND instance_id = 'demo'"
        ).fetchall()
    assert sorted(int(r["port"]) for r in rows) == [19998, 19999]
    # 回滚幂等：第二次直接返回相同结果
    again = rollback_port_migration(
        ws,
        operation_id="op-rb",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert again["status"] == rb["status"]


def test_rollback_preserves_live_revoked_http_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, identities = _seed_workspace(tmp_path)
    identity = identities["demo"]
    share_key = f"visibility_http_share_scopes:{identity}"
    with reg.txn() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            (share_key, json.dumps(["lan"])),
        )
    reg.close()
    preview = _preview(ws)

    state = {"revoked": False}

    def applier(ws_arg, cfg):
        # 模拟 HTTPS 故障/迁移期间用户关闭分享（回滚时不再重复删除）
        if not state["revoked"]:
            state["revoked"] = True
            r = Registry(ws.root / "registry" / "local-web.db")
            r.open()
            try:
                with r.txn() as tx:
                    tx.execute("DELETE FROM workspace_meta WHERE key = ?", (share_key,))
            finally:
                r.close()
        return {"ok": True, "status": "verified"}

    def flt(stage: str):
        return RuntimeError("fail commit after revoke") if stage == "commit" else None

    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-revoke",
            route_applier=applier,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=flt,
            listeners=[],
        )
    result = exc.value.result or {}
    assert result["status"] == "rolled_back"
    assert any("share" in str(x) for x in (result.get("rollback") or {}).get("revocationsPreserved") or [])
    reg = Registry(ws.db_path)
    reg.open()
    try:
        row = reg._fetchone("SELECT value FROM workspace_meta WHERE key = ?", (share_key,))
        assert row is not None
        assert json.loads(row["value"]) == []
    finally:
        reg.close()


def test_rollback_keeps_risk_and_occupancy_when_new_listener_still_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-risk",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert result["status"] == "completed"
    new_backend = next(
        int(item["targetPort"])
        for item in result["items"]
        if item["id"] == "backend:demo"
    )
    new_dedicated = [
        int(item["targetPort"])
        for item in result["items"]
        if item["kind"] == "private_dedicated" and item["instance_id"] == "demo"
    ]

    def fake_state(host: str, port: int) -> str:
        if port in [new_backend, *new_dedicated]:
            return "open"
        return "closed"

    monkeypatch.setattr(pm, "_migration_listener_state", fake_state)
    rb = rollback_port_migration(
        ws,
        operation_id="op-risk",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert rb["status"] == "rolled_back_with_risk"
    assert len(rb["risks"]) == 3
    assert all(risk.get("occupancyKept") for risk in rb["risks"])
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.port_owner(new_backend) == "demo"
        risk_rows = reg._fetchall(
            "SELECT port, purpose FROM visibility_reservations "
            "WHERE state = 'reserved' AND purpose = 'migration_risk'"
        )
        assert sorted(int(r["port"]) for r in risk_rows) == sorted(new_dedicated)
    finally:
        reg.close()
    # 配置仍回滚到旧端口，旧链接恢复
    cfg = load_config(ws)
    assert cfg.managerPort == 17801
    assert cfg.staticGatewayPort == 8080


def test_rollback_host_reservation_conflict_is_reported_as_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm
    from local_webpage_access.visibility_store import reserve_resource

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, identities = _seed_workspace(tmp_path)
    wsid = reg.get_or_create_workspace_id()
    reserve_resource(
        reg,
        port=19999,
        address_family="ipv4",
        listen_host="192.168.1.20",
        instance_id="demo",
        instance_identity=identities["demo"],
        purpose="private_dedicated",
        reason="old",
        workspace_id=wsid,
    )
    reg.close()
    preview = _preview(ws)
    apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-conflict",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    # 迁移完成后其他工作区抢占了旧保留端口
    with contextlib.closing(_host_connect()) as h, h:
        h.execute(
            "UPDATE host_visibility_reservations SET workspace_id = 'other-ws', "
            "instance_id = 'other', instance_identity = 'oid', state = 'reserved', "
            "released_at = NULL WHERE port = 19999"
        )
    rb = rollback_port_migration(
        ws,
        operation_id="op-conflict",
        route_applier=lambda *a: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert rb["status"] == "rolled_back_with_risk"
    assert any(r.get("port") == 19999 for r in rb["risks"])


# ---------------------------------------------------------------------------
# P06 审计缺陷回归（BUG-1564 ～ BUG-1567）
# ---------------------------------------------------------------------------


def _interrupt_at(stage_name: str):
    def flt(name: str):
        if name == stage_name:
            return PortMigrationInterrupted(
                f"interrupted at {name}", stage=name, code="interrupted"
            )
        return None

    return flt


def _ok_route(ws_arg, cfg):  # noqa: ANN001, ANN201
    return {"ok": True, "status": "verified"}


def test_in_progress_migration_rejects_different_operation_id_even_with_same_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1564：未完成迁移遇到不同 operation_id（同摘要）必须拒绝，不得覆盖日志/快照。"""
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    with pytest.raises(PortMigrationInterrupted):
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-1",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_interrupt_at("reserve"),
            listeners=[],
        )
    before = read_port_migration_journal(ws)
    assert before is not None and before["status"] == "in_progress"
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-2",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert exc.value.code == "migration_in_progress"
    after = read_port_migration_journal(ws)
    assert after == before and after["operationId"] == "op-1"


def test_completed_migration_same_operation_id_with_different_digest_is_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1565：同 operation_id 异参不得被当作幂等成功。"""
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    done = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-2",
        route_applier=_ok_route,
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert done["status"] == "completed"
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest="COMPLETELY-WRONG-DIGEST",
            confirmed=True,
            operation_id="op-2",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert exc.value.code == "operation_id_conflict"
    # 同 ID 同摘要、以及未传 ID 同摘要仍为幂等重放。
    same = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-2",
        listeners=[],
    )
    assert same["idempotent"] is True
    no_id = apply_port_migration(
        ws, preview_digest=preview["digest"], confirmed=True, listeners=[]
    )
    assert no_id["idempotent"] is True


def test_dedicated_renumber_registers_ports_table_and_rollback_cleans_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1566：换号专口必须写入 ports 表；中断回滚后不残留新端口，续跑完成后正常入账。"""
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)

    # 1) 中断后回滚：ports 表与临时专口保留均不得残留新专口
    ws_rb, reg_rb, _ = _seed_workspace(tmp_path / "rollback_case")
    reg_rb.close()
    preview_rb = _preview(ws_rb)
    rb_targets = {
        int(item["targetPort"])
        for item in preview_rb["items"]
        if item["kind"] == "private_dedicated" and item["classification"] == "renumber"
    }
    assert rb_targets
    with pytest.raises(PortMigrationInterrupted):
        apply_port_migration(
            ws_rb,
            preview_digest=preview_rb["digest"],
            confirmed=True,
            operation_id="op-ports-rb",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_interrupt_at("reserve"),
            listeners=[],
        )
    reg = Registry(ws_rb.db_path)
    reg.open()
    try:
        assert all(reg.port_owner(port) == "demo" for port in rb_targets)
    finally:
        reg.close()
    rb_result = rollback_port_migration(
        ws_rb,
        operation_id="op-ports-rb",
        route_applier=_ok_route,
        service_restarter=lambda *a: {"ok": True},
    )
    assert rb_result["status"] == "rolled_back"
    reg = Registry(ws_rb.db_path)
    reg.open()
    try:
        assert all(reg.port_owner(port) is None for port in rb_targets)
        active_reserved = {
            int(row["port"])
            for row in reg._fetchall(
                "SELECT port FROM visibility_reservations WHERE state = 'reserved'"
            )
        }
        assert rb_targets.isdisjoint(active_reserved)
    finally:
        reg.close()

    # 2) 中断后续跑完成：新专口写入并保留于 ports 表
    ws, reg2, _ = _seed_workspace(tmp_path / "resume_case")
    reg2.close()
    preview = _preview(ws)
    dedicated_targets = {
        int(item["targetPort"])
        for item in preview["items"]
        if item["kind"] == "private_dedicated" and item["classification"] == "renumber"
    }
    assert dedicated_targets
    with pytest.raises(PortMigrationInterrupted):
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-ports",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_interrupt_at("reserve"),
            listeners=[],
        )
    done = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-ports",
        route_applier=_ok_route,
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert done["status"] == "completed"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        owned = set(reg.instance_ports("demo"))
        assert dedicated_targets.issubset(owned)
    finally:
        reg.close()


def test_in_progress_migration_same_operation_id_with_different_digest_is_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未完成迁移遇到同 operation_id 但不同预览摘要必须报 operation_id_conflict，不得静默续跑。"""
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    with pytest.raises(PortMigrationInterrupted):
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-inprog",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_interrupt_at("reserve"),
            listeners=[],
        )
    before = read_port_migration_journal(ws)
    assert before is not None and before["status"] == "in_progress"
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest="COMPLETELY-WRONG-DIGEST",
            confirmed=True,
            operation_id="op-inprog",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert exc.value.code == "operation_id_conflict"
    assert exc.value.result is not None
    assert exc.value.result["expectedDigest"] == preview["digest"]
    assert exc.value.result["actualDigest"] == "COMPLETELY-WRONG-DIGEST"
    # 原 journal 未被改写，使用正确摘要仍可正常续跑完成
    after = read_port_migration_journal(ws)
    assert after == before
    done = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-inprog",
        route_applier=_ok_route,
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    assert done["status"] == "completed"


def test_dedicated_allocate_port_failure_rolls_back_temp_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """专口 reserve_resource 成功后若 allocate_port 竞态失败，自动回滚必须释放本地与主机临时保留。"""
    import sqlite3

    import local_webpage_access.port_migration as pm
    from local_webpage_access.visibility_store import host_ledger_path

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    dedicated_targets = {
        int(item["targetPort"])
        for item in preview["items"]
        if item["kind"] == "private_dedicated" and item["classification"] == "renumber"
    }
    assert dedicated_targets
    fail_port = min(dedicated_targets)
    orig_allocate = Registry.allocate_port

    def flaky_allocate(self: Registry, instance_id: str, port: int) -> bool:
        if port == fail_port:
            return False
        return orig_allocate(self, instance_id, port)

    monkeypatch.setattr(Registry, "allocate_port", flaky_allocate)
    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-alloc-race",
            route_applier=_ok_route,
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert exc.value.code == "port_race"

    # 本地 visibility_reservations 与 ports 均不残留该目标专口
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.port_owner(fail_port) is None
        local_active = reg._fetchall(
            "SELECT port FROM visibility_reservations WHERE port = ? AND state = 'reserved'",
            (fail_port,),
        )
        assert local_active == []
    finally:
        reg.close()

    # 主机账本 host_visibility_reservations 同样已释放该目标专口
    hpath = host_ledger_path()
    assert hpath.is_file()
    conn = sqlite3.connect(str(hpath))
    try:
        host_active = conn.execute(
            "SELECT port FROM host_visibility_reservations WHERE port = ? AND state = 'reserved'",
            (fail_port,),
        ).fetchall()
        assert host_active == []
    finally:
        conn.close()


def test_migration_reservation_reasons_use_camel_case_operation_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1567：保留/审计原因必须带真实 operationId，而非 (None)。"""
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    ws, reg, _ = _seed_workspace(tmp_path)
    reg.close()
    preview = _preview(ws)
    apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-reason",
        route_applier=_ok_route,
        service_restarter=lambda *a: {"ok": True},
        listeners=[],
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reasons = [
            str(row["reason"] or "") + " " + str(row["release_reason"] or "")
            for row in reg._fetchall(
                "SELECT reason, release_reason FROM visibility_reservations"
            )
        ]
    finally:
        reg.close()
    joined = " ".join(reasons)
    assert "op-reason" in joined
    assert "(None)" not in joined


@pytest.mark.parametrize("rollback_mode", ["explicit", "auto"])
def test_rollback_preserves_live_lan_networks_and_policy_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback_mode: str
) -> None:
    import local_webpage_access.port_migration as pm
    from local_webpage_access.visibility_store import set_instance_policy

    monkeypatch.setattr(pm, "_validate_recovery_channel", lambda *a, **k: None)
    monkeypatch.setattr(pm, "_port_bindable", lambda *a: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *a: "closed")
    ws, reg, _ = _seed_workspace(tmp_path)
    set_instance_policy(
        reg,
        "demo",
        {
            "private": ["lan"],
            "lanNetworks": ["192.168.1.0/24"],
            "httpShareScopes": ["lan"],
        },
    )
    reg.close()
    preview = _preview(ws)
    route_states: list[dict] = []

    def route_applier(_ws, _cfg):
        current = Registry(ws.db_path)
        current.open()
        try:
            route_states.append(get_instance_state(current, "demo") or {})
        finally:
            current.close()
        return {"ok": True, "status": "verified"}

    def narrow_live_policy() -> None:
        current = Registry(ws.db_path)
        current.open()
        try:
            set_instance_policy(
                current,
                "demo",
                {
                    "private": ["lan"],
                    "lanNetworks": ["192.168.1.20/32"],
                    "httpShareScopes": ["lan"],
                },
            )
        finally:
            current.close()

    kwargs = {
        "route_applier": route_applier,
        "service_restarter": lambda *a: True,
        "listeners": [],
    }
    rollback_kwargs = {key: value for key, value in kwargs.items() if key != "listeners"}
    if rollback_mode == "auto":
        def fault(stage: str):
            if stage == "commit":
                narrow_live_policy()
                return RuntimeError("injected commit failure")
            return None

        with pytest.raises(PortMigrationError) as exc:
            apply_port_migration(
                ws,
                preview_digest=preview["digest"],
                confirmed=True,
                operation_id=f"op-lan-{rollback_mode}",
                fault_injector=fault,
                **kwargs,
            )
        rollback = (exc.value.result or {}).get("rollback") or {}
    else:
        result = apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id=f"op-lan-{rollback_mode}",
            **kwargs,
        )
        assert result["status"] == "completed"
        narrow_live_policy()
        rollback = rollback_port_migration(
            ws, operation_id=f"op-lan-{rollback_mode}", **rollback_kwargs
        )
    assert rollback["status"] == "rolled_back"
    assert route_states[-1]["lan_networks"] == ["192.168.1.20/32"]
    assert route_states[-1]["policy_revision"] >= 3
    reg = Registry(ws.db_path)
    reg.open()
    try:
        final = get_instance_state(reg, "demo")
        assert final is not None
        assert final["lan_networks"] == ["192.168.1.20/32"]
        assert final["policy_revision"] >= 3
    finally:
        reg.close()


def test_running_container_is_recreated_for_new_and_rollback_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_validate_recovery_channel", lambda *a, **k: None)
    monkeypatch.setattr(pm, "_port_bindable", lambda *a: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda *a: "closed")
    ws, reg, _ = _seed_workspace(tmp_path, with_container=True)
    manifest = InstanceManifest.load(ws.app_manifest_path("demo"))
    manifest.desiredState = DesiredState.RUNNING
    manifest.status = Status.RUNNING
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    reg.close()
    recreate_calls: list[tuple[str, int]] = []
    monkeypatch.setattr(
        pm,
        "_recreate_migrated_container",
        lambda _ws, iid, port: recreate_calls.append((iid, port)),
    )
    preview = _preview(ws)
    target = next(
        item["targetPort"]
        for item in preview["items"]
        if item.get("kind") == "backend" and item.get("instance_id") == "demo"
    )
    kwargs = {
        "route_applier": lambda *a: {"ok": True, "status": "verified"},
        "service_restarter": lambda *a: True,
        "listeners": [],
    }
    rollback_kwargs = {key: value for key, value in kwargs.items() if key != "listeners"}
    result = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-running-container",
        **kwargs,
    )
    assert result["status"] == "completed"
    assert recreate_calls == [("demo", target)]
    rollback = rollback_port_migration(
        ws, operation_id="op-running-container", **rollback_kwargs
    )
    assert rollback["status"] == "rolled_back"
    assert recreate_calls == [("demo", target), ("demo", 19000)]


def test_stopped_container_runtime_recreate_does_not_call_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_workspace(tmp_path, with_container=True)
    reg.close()

    def unexpected(*_args, **_kwargs):
        raise AssertionError("stopped container must not invoke docker")

    monkeypatch.setattr(pm.subprocess, "run", unexpected)
    pm._recreate_migrated_container(ws, "demo", 18031)


# ---- W02/H8 迁移自动/手动回滚共用入口、日志先行与逐阶段中断恢复 ---------------


def _h8_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import local_webpage_access.port_migration as pm

    monkeypatch.setattr(pm, "_port_bindable", lambda host, port: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda host, port: "closed")
    ws, reg, _ = _seed_workspace(tmp_path)
    reg_state = {
        "ports": sorted(reg.instance_ports("demo")),
        "owner19000": reg.port_owner(19000),
        "mapping": json.loads(
            reg._fetchone(
                "SELECT value FROM workspace_meta WHERE key = ?",
                ("visibility_private_gateway_ports",),
            )["value"]
        ),
        "reservations": [
            dict(r)
            for r in reg._fetchall(
                "SELECT * FROM visibility_reservations WHERE state = 'reserved'"
            )
        ],
    }
    reg.close()
    preview = _preview(ws)
    before = {
        "config": ws.config_path.read_text(encoding="utf-8"),
        "routes": (ws.static_gateway / "visibility-routes.json").read_text(
            encoding="utf-8"
        ),
        "manifest": ws.app_manifest_path("demo").read_text(encoding="utf-8"),
    }
    return ws, preview, before, reg_state


def _h8_assert_consistent(ws: Workspace, before: dict, reg_state: dict) -> None:
    assert ws.config_path.read_text(encoding="utf-8") == before["config"]
    assert (
        ws.static_gateway / "visibility-routes.json"
    ).read_text(encoding="utf-8") == before["routes"]
    assert ws.app_manifest_path("demo").read_text(encoding="utf-8") == before["manifest"]
    cfg = load_config(ws)
    assert cfg.managerPort == 17801 and cfg.staticGatewayPort == 8080
    assert (cfg.portPool.start, cfg.portPool.end) == (18000, 19999)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert sorted(reg.instance_ports("demo")) == reg_state["ports"]
        assert reg.port_owner(19000) == reg_state["owner19000"]
        mapping = json.loads(
            reg._fetchone(
                "SELECT value FROM workspace_meta WHERE key = ?",
                ("visibility_private_gateway_ports",),
            )["value"]
        )
        assert mapping == reg_state["mapping"]
        assert (
            reg._fetchall(
                "SELECT * FROM visibility_reservations WHERE state = 'reserved'"
            )
            == []
        )
    finally:
        reg.close()
    with contextlib.closing(_host_connect()) as h:
        rows = h.execute(
            "SELECT port FROM host_visibility_reservations WHERE state = 'reserved' "
            "AND instance_id = 'demo'"
        ).fetchall()
    assert all(int(r["port"]) in (19999, 19998) for r in rows)


def test_h8_write_rollback_journal_failure_stops_before_steps_and_blocks_forward(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    ws, preview, before, reg_state = _h8_setup(tmp_path, monkeypatch)
    real_write = pm._write_journal
    write_state = {"rollback_failed": False}
    release_calls = {"n": 0}
    real_release = pm._release_tracked_reservations

    def _flaky_write(ws_arg, journal):
        if journal.get("status") == "rolling_back" and not write_state["rollback_failed"]:
            write_state["rollback_failed"] = True
            raise OSError("simulated journal write failure")
        return real_write(ws_arg, journal)

    def _count_release(ws_arg, journal):
        release_calls["n"] += 1
        return real_release(ws_arg, journal)

    monkeypatch.setattr(pm, "_write_journal", _flaky_write)
    monkeypatch.setattr(pm, "_release_tracked_reservations", _count_release)

    def _fault(stage: str):
        return RuntimeError(f"injected {stage}") if stage == "verify" else None

    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-h8-write",
            route_applier=lambda w, c: {"ok": True, "status": "verified"},
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_fault,
            listeners=[],
        )
    assert (exc.value.result or {}).get("status") == "rollback_failed"
    # 回滚日志写失败：资源恢复步骤一次都未执行
    assert release_calls["n"] == 0
    journal = read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "rollback_failed"
    assert journal["failedStage"] == "verify"

    # 重开工作区（重新读取磁盘日志）后不得继续正向迁移
    with pytest.raises(PortMigrationError) as guard:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-h8-write",
            route_applier=lambda w, c: {"ok": True, "status": "verified"},
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert guard.value.code == "rollback_incomplete"

    # 手动回滚续做：使用同一回滚入口完成恢复，最终状态一致
    applied_configs: list[tuple[int, int]] = []

    def _route(w, cfg):
        applied_configs.append((cfg.managerPort, cfg.staticGatewayPort))
        return {"ok": True, "status": "verified"}

    result = rollback_port_migration(
        ws,
        operation_id="op-h8-write",
        route_applier=_route,
        service_restarter=lambda *a: {"ok": True},
    )
    assert result["status"] == "rolled_back"
    assert applied_configs and applied_configs[-1] == (17801, 8080)
    assert release_calls["n"] == 1
    journal2 = read_port_migration_journal(ws)
    assert journal2 is not None and journal2["status"] == "rolled_back"
    assert journal2["rollback"]["completedSteps"] == [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ]
    _h8_assert_consistent(ws, before, reg_state)


@pytest.mark.parametrize(
    "crash_step",
    [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ],
)
def test_h8_interrupt_after_each_restore_step_resumes_without_repeating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, crash_step: str
) -> None:
    import local_webpage_access.port_migration as pm

    ws, preview, before, reg_state = _h8_setup(tmp_path, monkeypatch)
    real_mark = pm._mark_rollback_step
    real_release = pm._release_tracked_reservations
    real_restore = pm._restore_snapshot_files
    real_routes = pm._apply_routes_for_config
    marked: list[str] = []
    counts = {"release": 0, "restore": 0, "rollback_routes": 0, "crashed": False}

    def _flaky_mark(ws_arg, journal, step, payload=None):
        real_mark(ws_arg, journal, step, payload)
        marked.append(step)
        if step == crash_step and not counts["crashed"]:
            counts["crashed"] = True
            raise RuntimeError(f"simulated crash after {step}")

    def _count_release(ws_arg, journal):
        counts["release"] += 1
        return real_release(ws_arg, journal)

    def _count_restore(*args, **kwargs):
        counts["restore"] += 1
        return real_restore(*args, **kwargs)

    def _count_routes(ws_arg, cfg, *, route_applier=None, gateway=None, stage="reload"):
        if stage == "rollback":
            counts["rollback_routes"] += 1
        return real_routes(
            ws_arg, cfg, route_applier=route_applier, gateway=gateway, stage=stage
        )

    monkeypatch.setattr(pm, "_mark_rollback_step", _flaky_mark)
    monkeypatch.setattr(pm, "_release_tracked_reservations", _count_release)
    monkeypatch.setattr(pm, "_restore_snapshot_files", _count_restore)
    monkeypatch.setattr(pm, "_apply_routes_for_config", _count_routes)

    def _fault(stage: str):
        return RuntimeError(f"injected {stage}") if stage == "verify" else None

    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-h8-step",
            route_applier=lambda w, c: {"ok": True, "status": "verified"},
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_fault,
            listeners=[],
        )
    assert (exc.value.result or {}).get("status") == "rollback_failed"
    journal = read_port_migration_journal(ws)
    assert journal is not None and journal["status"] == "rollback_failed"
    assert crash_step in journal["rollback"]["completedSteps"]

    # 重开工作区后正向迁移必须被阻止
    with pytest.raises(PortMigrationError) as guard:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-h8-step",
            route_applier=lambda w, c: {"ok": True, "status": "verified"},
            service_restarter=lambda *a: {"ok": True},
            listeners=[],
        )
    assert guard.value.code == "rollback_incomplete"

    # 手动回滚从下一未完成步骤续做，不重复已完成的释放/恢复
    result = rollback_port_migration(
        ws,
        operation_id="op-h8-step",
        route_applier=lambda w, c: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert result["status"] in ("rolled_back", "rolled_back_with_risk")
    assert result["status"] == "rolled_back", result
    assert marked.count(crash_step) == 1, f"已完成的 {crash_step} 不应重复执行"
    assert counts["release"] == 1
    assert counts["restore"] == 1
    assert counts["rollback_routes"] == 1
    journal2 = read_port_migration_journal(ws)
    assert journal2 is not None and journal2["status"] == "rolled_back"
    assert journal2["rollback"]["completedSteps"] == [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ]
    _h8_assert_consistent(ws, before, reg_state)


def test_h8_auto_and_manual_share_entry_and_persist_rollback_before_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.port_migration as pm

    ws, preview, before, reg_state = _h8_setup(tmp_path, monkeypatch)
    real_begin = pm._begin_rollback_journal
    real_rollback = pm._rollback_runtime_and_files
    sources: list[str] = []
    observed_disk: list[dict] = []
    state = {"aborted": False}

    def _trace_begin(ws_arg, journal, *, reason, source, preserve_tightened=False):
        sources.append(source)
        return real_begin(
            ws_arg,
            journal,
            reason=reason,
            source=source,
            preserve_tightened=preserve_tightened,
        )

    def _abort_before_steps(ws_arg, journal, **kwargs):
        if not state["aborted"]:
            state["aborted"] = True
            disk = read_port_migration_journal(ws_arg)
            observed_disk.append(disk or {})
            raise RuntimeError("simulated crash after rollback journal persisted")
        return real_rollback(ws_arg, journal, **kwargs)

    monkeypatch.setattr(pm, "_begin_rollback_journal", _trace_begin)
    monkeypatch.setattr(pm, "_rollback_runtime_and_files", _abort_before_steps)

    def _fault(stage: str):
        return RuntimeError(f"injected {stage}") if stage == "verify" else None

    with pytest.raises(PortMigrationError) as exc:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-h8-shared",
            route_applier=lambda w, c: {"ok": True, "status": "verified"},
            service_restarter=lambda *a: {"ok": True},
            fault_injector=_fault,
            listeners=[],
        )
    assert (exc.value.result or {}).get("status") == "rollback_failed"
    assert sources == ["auto"]
    assert observed_disk and observed_disk[0].get("status") == "rolling_back"
    rb = observed_disk[0].get("rollback") or {}
    assert rb.get("operationId") == "op-h8-shared"
    assert rb.get("pendingSteps") == [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ]
    assert rb.get("resources", {}).get("reserved") is not None

    result = rollback_port_migration(
        ws,
        operation_id="op-h8-shared",
        route_applier=lambda w, c: {"ok": True, "status": "verified"},
        service_restarter=lambda *a: {"ok": True},
    )
    assert sources == ["auto", "manual"]
    assert result["status"] == "rolled_back"
    _h8_assert_consistent(ws, before, reg_state)
