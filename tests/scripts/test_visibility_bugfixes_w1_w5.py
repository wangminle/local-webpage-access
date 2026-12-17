"""W01–W05 第二轮剩余缺陷回归测试（26 条）。"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import yaml

from local_webpage_access.config import load_config, new_workspace_config_text
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.init_workspace import init_workspace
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
from local_webpage_access.registry.connection import get_schema_version
from local_webpage_access.visibility_apply import apply_route_plan, runtime_config_matches
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    PublicGrant,
    VisibilityConflictError,
    default_workspace_visibility,
)
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    compile_route_plan,
    load_route_manifest,
    render_plan_config,
)
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_grants,
    release_reservation,
    reserve_resource,
    reserved_aliases,
    reserved_ports,
    set_instance_policy,
    update_public_binding,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _seed(reg: Registry, ws: Workspace, iid: str, *, host_port: int = 21001, private=("lan",)):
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
    ensure_instance_identity(reg, iid, source_identity="src", default_private=list(private))
    return manifest


def _new_ws(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    root = tmp_path / name
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


# ---- W01 --------------------------------------------------------------------


def test_w01_legacy_registry_open_caps_schema8_no_wal_and_init_force_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.config import example_config_text
    from local_webpage_access.visibility_migration import preview_migration

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    original = example_config_text() + "\n# legacy marker\n"
    ws.config_path.write_text(original, encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert get_schema_version(reg.conn) == 8
        tables = {
            row[0]
            for row in reg.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "instances" in tables
        assert "visibility_identities" not in tables
        assert str(reg.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        reg.close()
    assert not ws.db_path.with_name(ws.db_path.name + "-wal").exists()
    preview = preview_migration(ws)
    assert preview["canPreview"] is True
    assert preview["schemaVersion"] == 8
    assert preview["classification"] == "legacy"
    # init --force 不得覆盖旧工作区配置或直接标记新模型
    monkeypatch.setattr(
        "local_webpage_access.manager_service.maybe_start_manager", lambda *a, **k: None
    )
    with pytest.raises(ValueError, match="禁止使用 init --force"):
        init_workspace(ws.root, force=True, start_manager=False)
    assert ws.config_path.read_text(encoding="utf-8") == original


def test_w01_missing_or_corrupt_config_never_auto_upgrades_existing_workspace(
    tmp_path: Path,
) -> None:
    from local_webpage_access.config import example_config_text

    ws = Workspace(tmp_path / "legacy-missing")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    reg.close()
    ws.config_path.unlink()

    reopened = Registry(ws.db_path)
    reopened.open()
    try:
        assert get_schema_version(reopened.conn) == 8
        assert str(reopened.conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal"
    finally:
        reopened.close()
    with pytest.raises(ValueError, match="禁止使用 init"):
        init_workspace(ws.root, start_manager=False)
    assert not ws.config_path.exists()

    ws.config_path.write_text("visibility: [broken\n", encoding="utf-8")
    corrupted = Registry(ws.db_path)
    corrupted.open()
    try:
        assert get_schema_version(corrupted.conn) == 8
    finally:
        corrupted.close()

    # 没有工作区目录证据的独立 SQLite 文件仍可用于独立 schema 迁移。
    standalone_path = tmp_path / "standalone.db"
    sqlite3.connect(standalone_path).close()
    standalone = Registry(standalone_path)
    standalone.open()
    try:
        assert get_schema_version(standalone.conn) == 9
    finally:
        standalone.close()


def test_w01_dynamic_admin_port_and_existing_instance_ports_block_preview(tmp_path: Path) -> None:
    ws, reg = _new_ws(tmp_path)
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        (ws.run / "admin-port").write_text("20444\n", encoding="utf-8")
        gw = StaticVisibilityGateway(ws, cfg)
        target = InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
        )

        def _preview(port: int, existing=()) -> dict[str, Any]:
            from local_webpage_access.visibility_service import preview_instance_policy

            return preview_instance_policy(
                reg,
                "demo",
                target,
                config=cfg,
                gateway=gw,
                existing_instance_ports=existing,
                public_binding={
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": port,
                },
            )

        admin_block = _preview(20444)
        assert admin_block["blocked"] is True
        assert any("网关管理接口" in reason for reason in admin_block["blocked_reasons"])
        backend_block = _preview(21001)
        assert backend_block["blocked"] is True
        assert any("已被实例后端占用" in reason for reason in backend_block["blocked_reasons"])
        explicit_block = _preview(20999, existing=[20999])
        assert explicit_block["blocked"] is True
        assert any("已被实例后端占用" in reason for reason in explicit_block["blocked_reasons"])
    finally:
        reg.close()


def test_w01_flow_yaml_insert_preserves_comma_comment_and_syntax(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "flow")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "{staticGateway: builtin, managerPort: 17800,} # keep trailing comment\n",
        encoding="utf-8",
    )
    save_workspace_visibility(ws, default_workspace_visibility())
    text = ws.config_path.read_text(encoding="utf-8")
    assert "# keep trailing comment" in text
    assert ",," not in text
    data = yaml.safe_load(text)
    assert isinstance(data, dict)
    assert data["managerPort"] == 17800
    assert data["visibility"]["version"] == 1
    assert load_config(ws).visibility is not None


def test_w01_store_revoked_history_host_ledger_and_uri_classification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.visibility_store import classify_workspace

    ws, reg = _new_ws(tmp_path, "store")
    try:
        _seed(reg, ws, "demo")
        state = ensure_instance_identity(reg, "demo", default_private=["lan"])
        identity = state["identity"]
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42001,
            status="active",
        )
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42002,
            status="revoked",
        )
        rows = list_grants(reg, instance_id="demo", include_revoked=True)
        public_rows = [row for row in rows if row["scope"] == "public"]
        assert len(public_rows) == 1 and public_rows[0]["status"] == "revoked"
        assert int(public_rows[0]["listen_port"]) == 42001
        assert get_instance_state(reg, "demo")["public_mode"] is None  # type: ignore[index]
        # 再次 revoked 不得改写历史审计行
        update_public_binding(
            reg,
            "demo",
            mode="loopback",
            address_family="ipv4",
            listen_host="127.0.0.1",
            listen_port=42003,
            status="revoked",
        )
        still = [row for row in list_grants(reg, instance_id="demo", include_revoked=True) if row["scope"] == "public"]
        assert len(still) == 1 and int(still[0]["listen_port"]) == 42001

        # 同实例同端口 IPv4+IPv6 两条主机账本行都要存在
        reserve_resource(
            reg, port=43000, address_family="ipv4", listen_host="127.0.0.1",
            instance_id="demo", instance_identity=identity, reason="dual v4",
        )
        reserve_resource(
            reg, port=43000, address_family="ipv6", listen_host="::1",
            instance_id="demo", instance_identity=identity, reason="dual v6",
        )
        hpath = Path(os.environ["LWA_HOST_STATE_DIR"]) / "visibility-reservations.sqlite"
        hconn = sqlite3.connect(hpath)
        try:
            host_rows = hconn.execute(
                "SELECT address_family FROM host_visibility_reservations "
                "WHERE port = 43000 AND state = 'reserved' ORDER BY address_family"
            ).fetchall()
        finally:
            hconn.close()
        assert [row[0] for row in host_rows] == ["ipv4", "ipv6"]

        import local_webpage_access.visibility_store as store_mod

        original_host_connect = store_mod._host_connect
        monkeypatch.setattr(
            store_mod,
            "_host_connect",
            lambda: (_ for _ in ()).throw(OSError("injected host ledger failure")),
        )
        with pytest.raises(OSError, match="injected host ledger failure"):
            reserve_resource(
                reg,
                port=43002,
                instance_id="demo",
                instance_identity=identity,
                reason="host ledger unavailable",
            )
        assert 43002 not in reserved_ports(reg, include_host_ledger=False)
        monkeypatch.setattr(store_mod, "_host_connect", original_host_connect)
    finally:
        reg.close()

    # 跨工作区冲突回滚不得删除本工作区历史 released 审计行
    ws_a, reg_a = _new_ws(tmp_path, "ws-a")
    ws_b, reg_b = _new_ws(tmp_path, "ws-b")
    try:
        _seed(reg_a, ws_a, "a1")
        _seed(reg_b, ws_b, "b1")
        reserve_resource(
            reg_a, port=43001, instance_id="a1", reason="first", workspace_id="ws-a"
        )
        release_reservation(
            reg_a, port=43001, verified_clear=True, confirmed_by="test", release_reason="done",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
        reserve_resource(
            reg_b, port=43001, instance_id="b1", reason="other ws", workspace_id="ws-b"
        )
        with pytest.raises(VisibilityConflictError):
            reserve_resource(
                reg_a, port=43001, instance_id="a1", reason="conflict", workspace_id="ws-a"
            )
        hist = reg_a._fetchone(
            "SELECT state, release_reason FROM visibility_reservations WHERE port = 43001"
        )
        assert hist is not None and hist["state"] == "released"
        assert hist["release_reason"] == "done"
        # 主机账本中的别名保留对其它工作区可见
        reserve_resource(
            reg_b, port=0, alias="host-alias", instance_id="b1", reason="alias", workspace_id="ws-b"
        )
        assert "host-alias" in reserved_aliases(reg_a)
    finally:
        reg_a.close()
        reg_b.close()

    # 含 #/?/% 的工作区路径必须正确分类（SQLite URI 已转义）
    special_root = tmp_path / "special#1?x%2"
    special_root.mkdir()
    ws_s = Workspace(special_root)
    ws_s.ensure_workspace_dirs()
    ws_s.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg_s = Registry(ws_s.db_path)
    reg_s.open()
    reg_s.close()
    assert classify_workspace(special_root) == "current"


# ---- W02 --------------------------------------------------------------------


def test_w02_operation_lock_reentrant_and_config_field_preserved(tmp_path: Path) -> None:
    from local_webpage_access.visibility_policy import ApplicationDefaultPolicy
    from local_webpage_access.visibility_publish import apply_outlet_change, preview_outlet_change
    from local_webpage_access.visibility_service import operation_locked, visibility_operation_lock

    ws, reg = _new_ws(tmp_path, "lock")
    try:
        state = {"active": 0, "max": 0}

        @operation_locked
        def work(*, workspace: Any) -> None:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            time.sleep(0.08)
            state["active"] -= 1

        threads = [
            threading.Thread(target=work, kwargs={"workspace": ws}) for _ in range(2)
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert state["max"] == 1
        with visibility_operation_lock(ws):
            with visibility_operation_lock(ws):
                pass

        # 预览后并发修改其它 visibility 字段：锁内重读配置，写入不得丢字段
        cfg = load_config(ws)
        preview = preview_outlet_change(
            ws, reg, True, config=cfg, gateway=StaticVisibilityGateway(ws, cfg)
        )
        changed_default = cfg.visibility.model_copy(
            update={"applicationDefault": ApplicationDefaultPolicy(private=["lan"])}
        )
        save_workspace_visibility(ws, changed_default)
        apply_outlet_change(
            ws,
            reg,
            True,
            preview_digest=preview["confirmationDigest"],
            config=cfg,
            gateway=StaticVisibilityGateway(ws, cfg),
        )
        fresh = load_config(ws).visibility
        assert fresh.outlet.enabled is True
        assert fresh.applicationDefault.private == ["lan"]
        # 显式 CAS 摘要过期拒绝写入
        with pytest.raises(VisibilityConflictError):
            save_workspace_visibility(ws, changed_default, expected_digest="stale-digest")
    finally:
        reg.close()


def test_w02_zip_update_detects_source_change_and_requires_both_confirmations(
    tmp_path: Path,
) -> None:
    from local_webpage_access.errors import ZipImportError
    from local_webpage_access.importer import Importer
    from local_webpage_access.visibility_service import VisibilityServiceCode

    ws, reg = _new_ws(tmp_path, "zip")
    try:
        cfg = load_config(ws)
        importer = Importer(ws, cfg, reg)
        z1 = tmp_path / "site-v1.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("index.html", "<h1>v1</h1>")
        imported = importer.import_zip(z1, visibility="lan")
        iid = imported.instance_id
        state = ensure_instance_identity(reg, iid)
        from local_webpage_access.visibility_store import source_identity_for

        assert state["source_identity"] == source_identity_for("zip", path=str(z1.resolve()))
        set_instance_policy(
            reg,
            iid,
            InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
            expected_revision=int(state["policy_revision"]),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42010,
            },
        )
        z2 = tmp_path / "site-v2.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("index.html", "<h1>v2</h1>")
        with pytest.raises(ZipImportError) as exc:
            importer.update_zip(z2, iid, restart=False)
        assert exc.value.code == VisibilityServiceCode.SOURCE_CHANGE_CONFIRM
        with pytest.raises(ZipImportError) as exc2:
            importer.update_zip(z2, iid, restart=False, allow_source_change=True)
        assert exc2.value.code == VisibilityServiceCode.CONTINUE_PUBLIC_CONFIRM
        updated = importer.update_zip(
            z2,
            iid,
            restart=False,
            allow_source_change=True,
            confirm_continue_public=True,
        )
        assert updated.visibility_public is True
        assert get_instance_state(reg, iid)["source_identity"] == source_identity_for(
            "zip", path=str(z2.resolve())
        )
    finally:
        reg.close()


# ---- W03 --------------------------------------------------------------------


def test_w03_gateway_switch_blocks_builtin_with_active_public_grants(tmp_path: Path) -> None:
    from local_webpage_access.errors import LwaError
    from local_webpage_access.gateway_switch import plan_switch

    ws, reg = _new_ws(tmp_path, "gw")
    try:
        _seed(reg, ws, "demo")
        state = ensure_instance_identity(reg, "demo")
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public=PublicGrant(mode="loopback")),
            expected_revision=int(state["policy_revision"]),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42020,
            },
        )
        cfg = load_config(ws).model_copy(update={"staticGateway": "caddy"})
        with pytest.raises(LwaError) as exc:
            plan_switch(ws, cfg, reg, "builtin")
        assert exc.value.code == "GATEWAY_PUBLIC_GRANTS_ACTIVE"
    finally:
        reg.close()


# ---- W04 --------------------------------------------------------------------


def test_w04_route_validation_hosts_listeners_and_runtime_bind_identity(tmp_path: Path) -> None:
    base = {
        "workspace_id": "ws",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 18080,
        "upstream_port": 21001,
    }
    for bad_host in ("evil.example\n", "a b", "a{b}", "a/b"):
        with pytest.raises(RouteConflictError):
            compile_route_plan(
                "ws",
                [
                    {
                        **base,
                        "entry_id": "management",
                        "scope": "management",
                        "access_mode": "lan",
                        "hosts": (bad_host,),
                        "allowed_sources": ("192.168.1.0/24",),
                    }
                ],
            )
    # lan 与 tailscale 同实际地址/端口但接入方式不同 → 拒绝（避免 ambiguous site）
    with pytest.raises(RouteConflictError):
        compile_route_plan(
            "ws",
            [
                {**base, "entry_id": "a-lan", "scope": "private", "access_mode": "lan", "aliases": ("a",)},
                {**base, "entry_id": "a-ts", "scope": "private", "access_mode": "tailscale", "aliases": ("a",)},
            ],
        )
    # 带别名的私网入口与公网同地址端口冲突
    with pytest.raises(RouteConflictError):
        compile_route_plan(
            "ws",
            [
                {**base, "entry_id": "priv", "scope": "private", "access_mode": "lan", "aliases": ("a",)},
                {
                    **base,
                    "entry_id": "pub",
                    "scope": "public",
                    "access_mode": "loopback",
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "upstream_port": 21002,
                },
            ],
        )
    # 运行配置绑定 IP 不匹配不得通过
    plan = compile_route_plan(
        "ws",
        [
            {
                **base,
                "entry_id": "priv",
                "scope": "private",
                "access_mode": "lan",
                "aliases": ("a",),
                "allowed_sources": ("192.168.1.0/24",),
            }
        ],
    )
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["127.0.0.2:18080"],
                        "routes": [
                            {
                                "match": [{"remote_ip": {"ranges": ["192.168.1.0/24"]}}],
                                "handle": [
                                    {"match": [{"path": ["/a/*"]}], "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]}]},
                                    {"match": [{"path": ["/a"]}], "handle": [{"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:21001"}]}]},
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is False and "缺少监听" in detail


# ---- W05 --------------------------------------------------------------------


def test_w05_manager_proxy_headers_origin_and_local_scope_fallthrough() -> None:
    from local_webpage_access.visibility_manager import (
        ManagerRequestContext,
        evaluate_manager_request,
    )
    from local_webpage_access.visibility_policy import ManagementPolicy

    local_policy = ManagementPolicy(scope="local")
    for ctx in (
        ManagerRequestContext(client_host="127.0.0.1", real_ip="192.168.1.50"),
        ManagerRequestContext(client_host="127.0.0.1", forwarded_host="192.168.1.10"),
        ManagerRequestContext(client_host="127.0.0.1", forwarded="for=192.168.1.50"),
    ):
        decision = evaluate_manager_request(local_policy, ctx)
        assert decision.allowed is False and decision.local_session is False
    # 同时提供 allowed_hosts 时 local 范围也不能漏进 tailscale 分支
    fallthrough = evaluate_manager_request(
        local_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="100.64.0.8:17800",
            forwarded_for="100.64.0.9",
            token_valid=True,
        ),
        allowed_hosts=["100.64.0.8"],
        tailscale_evidence_verified=True,
    )
    assert fallthrough.allowed is False and fallthrough.code == "scope_denied"

    lan_policy = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    # XFF 必须取最右侧可信网关追加地址，最左跳伪造不得通过
    spoof = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            forwarded_for="192.168.1.50, 10.0.0.9",
            forwarded_proto="https",
            scheme="https",
            token_valid=True,
        ),
        allowed_hosts=["192.168.1.10"],
    )
    assert spoof.allowed is False and spoof.source_ip == "10.0.0.9"
    # Origin 必须同时匹配 scheme/host/port
    for origin in ("http://192.168.1.10:9443", "https://192.168.1.10:17800", "https://evil:9443"):
        denied = evaluate_manager_request(
            lan_policy,
            ManagerRequestContext(
                client_host="127.0.0.1",
                host_header="192.168.1.10:9443",
                origin=origin,
                scheme="https",
                forwarded_for="192.168.1.50",
                forwarded_proto="https",
                token_valid=True,
            ),
            allowed_hosts=["192.168.1.10"],
        )
        assert denied.allowed is False and denied.code == "origin_mismatch"
    ok = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            origin="https://192.168.1.10:9443",
            scheme="https",
            forwarded_for="192.168.1.50",
            forwarded_proto="https",
            token_valid=True,
        ),
        allowed_hosts=["192.168.1.10"],
    )
    assert ok.allowed is True
    # allowed_hosts 缺失且带 Origin：fail-closed
    missing = evaluate_manager_request(
        lan_policy,
        ManagerRequestContext(
            client_host="127.0.0.1",
            host_header="192.168.1.10:9443",
            origin="https://192.168.1.10:9443",
            scheme="https",
            forwarded_for="192.168.1.50",
            token_valid=True,
        ),
    )
    assert missing.allowed is False and missing.code == "origin_mismatch"


def test_w05_hot_migration_loads_guard_and_remote_proxy_token_cannot_be_local_agent(
    tmp_path: Path,
) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.config import example_config_text
    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.visibility_policy import ManagementPolicy

    ws = Workspace(tmp_path / "hot")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(example_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        token = ensure_token(ws)
        cfg = load_config(ws)
        assert cfg.visibility is None
        app = create_app(ws, cfg, reg, token=token)
        with TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 45678)) as c:
            # 热迁移前旧模型无守卫
            assert c.get("/api/health", headers={"X-Forwarded-For": "192.168.1.50"}).status_code == 200
            new_policy = default_workspace_visibility().model_copy(
                update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
            )
            save_workspace_visibility(ws, new_policy)
            # 热迁移后中间件立即生效；管理路由尚未应用核实时拒绝远程访问。
            not_ready = c.get(
                "/api/instances",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert not_ready.status_code == 403
            assert not_ready.json()["error"]["code"] == "management_route_not_ready"
            # 写入已核实的远程管理路由清单后，来源/令牌/Agent 本机边界各自生效。
            from local_webpage_access.visibility_apply import state_path
            from local_webpage_access.visibility_routes import compile_workspace_plan, write_route_manifest

            ready_plan = compile_workspace_plan(
                "ws",
                apps=[],
                management={
                    "scope": "lan",
                    "listenHost": "192.168.1.10",
                    "listenPort": 9443,
                    "protocol": "https",
                    "tls": "internal",
                    "hosts": ("192.168.1.10",),
                    "allowed_sources": ("192.168.1.0/24",),
                    "upstreamPort": cfg.managerPort,
                },
            )
            write_route_manifest(ws, ready_plan)
            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": ready_plan.digest()}),
                encoding="utf-8",
            )
            denied = c.get(
                "/api/instances",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert denied.status_code == 401
            assert denied.json()["error"]["code"] == "unauthorized"
            outside = c.get(
                "/api/health",
                headers={
                    "X-Forwarded-For": "10.9.9.9",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                },
            )
            assert outside.status_code == 403
            assert outside.json()["error"]["code"] == "source_denied"
            # 远程经同机反代携带有效 token 访问 Agent M1：不得升级为本机 owner
            remote = c.get(
                "/api/agent/v1/capabilities",
                headers={
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                    "Host": "192.168.1.10:9443",
                    "Authorization": f"Bearer {token}",
                },
            )
            assert remote.status_code == 403
            assert remote.json()["error"]["code"] == "permission_denied"
    finally:
        reg.close()


def test_w05_wsl2_tailscale_path_and_corrupt_key_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import platform_detect, visibility_sources
    from local_webpage_access.visibility_manager import validate_management_certificate

    monkeypatch.setattr(platform_detect, "detect_platform", lambda: platform_detect.PLATFORM_WSL)
    decision = visibility_sources.tailscale_path_evidence(
        {"available": True, "state": "Running", "ipv4": "100.64.0.8"}
    )
    assert decision.allowed is False
    assert decision.code == "tailscale_path_unverified"

    # 生成有效证书后用损坏私钥验证必须 fail-closed
    cert = tmp_path / "leaf.crt"
    key = tmp_path / "leaf.key"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
            "-keyout", str(key), "-out", str(cert), "-days", "1",
            "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    ok = validate_management_certificate(cert, key, ["127.0.0.1"])
    assert ok["ok"] is True
    bad_key = tmp_path / "bad.key"
    bad_key.write_text("not a private key\n", encoding="utf-8")
    bad = validate_management_certificate(cert, bad_key, ["127.0.0.1"])
    assert bad["ok"] is False
    assert any("私钥" in reason for reason in bad["reasons"])


# ---- W04 真实隔离 Caddy 端到端：无别名公网 + 撤回后旧端口关闭 -----------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _http_get(url: str) -> tuple[int, str]:
    try:
        with urllib.request.urlopen(url, timeout=2) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class _Upstream(BaseHTTPRequestHandler):
    marker = "UPSTREAM_OK"

    def do_GET(self) -> None:  # noqa: N802
        body = f"{self.marker}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_w04_real_isolated_caddy_no_alias_public_and_revoke_closes_old_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    upstream_port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port, static_port, pub_port = _free_port(), _free_port(), _free_port()
        while len({admin_port, static_port, pub_port}) < 3:
            admin_port, static_port, pub_port = _free_port(), _free_port(), _free_port()
        site = tmp_path / "site"
        site.mkdir()
        (site / "index.html").write_text("STATIC_OK", encoding="utf-8")
        ws = Workspace(tmp_path / "caddy-ws")
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        public_entry = {
            "entry_id": "public:demo",
            "workspace_id": "ws-real",
            "scope": "public",
            "access_mode": "loopback",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": pub_port,
            "protocol": "http",
            "upstream_port": upstream_port,
            "instance_id": "demo",
            "instance_identity": "id-demo",
        }
        static_entry = {
            "entry_id": "local:demo",
            "workspace_id": "ws-real",
            "scope": "local",
            "access_mode": "local",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": static_port,
            "protocol": "http",
            "upstream_port": None,
            "instance_id": "demo",
            "instance_identity": "id-demo",
            "serve": "static",
            "root": str(site),
        }
        plan_with_public = compile_route_plan("ws-real", [static_entry, public_entry])
        main.write_text(
            render_plan_config(plan_with_public, admin_port=admin_port), encoding="utf-8"
        )
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(tmp_path),
                "XDG_DATA_HOME": str(tmp_path / "caddy-data"),
                "XDG_CONFIG_HOME": str(tmp_path / "caddy-config"),
            }
        )
        proc = subprocess.Popen(
            ["caddy", "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(
                    f"http://127.0.0.1:{admin_port}/config/", timeout=0.5
                ).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        assert runtime_config_matches(loaded, plan_with_public)[0] is True
        status, body = _http_get(f"http://127.0.0.1:{pub_port}/anything")
        assert status == 200 and "UPSTREAM_OK" in body

        class RealGateway:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)
                self.main_config_path = lambda: main

            def detect_backend(self) -> str:
                return "caddy"

            def inspect_caddy_owner(self) -> dict[str, Any]:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": proc.pid,
                }

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        "caddy", "reload", "--config", str(main),
                        "--adapter", "caddyfile", "--address", f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        revoked_plan = compile_route_plan("ws-real", [static_entry])
        applied = apply_route_plan(
            RealGateway(),
            revoked_plan,
            admin_port=admin_port,
            access_log=ws.logs / "static-access.log",
            runtime_config_loader=lambda: json.loads(
                urllib.request.urlopen(
                    f"http://127.0.0.1:{admin_port}/config/", timeout=2
                ).read()
            ),
        )
        assert applied["ok"] is True and applied["runtimeVerified"] is True
        assert load_route_manifest(ws).digest() == revoked_plan.digest()  # type: ignore[union-attr]
        # 撤回后旧公网端口必须真实关闭（连接失败），本机静态入口仍可用
        with pytest.raises(OSError):
            socket.create_connection(("127.0.0.1", pub_port), timeout=0.5)
        status, body = _http_get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "STATIC_OK" in body
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        server.shutdown()
        server.server_close()


def test_workspace_uri_and_pending_operation_identity(tmp_path):
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_store import (
        classify_workspace, create_operation, has_unfinished_operations,
    )

    ws, reg = _new_ws(tmp_path, "路径 #1%20")
    try:
        assert classify_workspace(ws.root) == "current"
        with pytest.raises(VisibilityBlockedError, match="不在 registry"):
            preview_instance_policy(reg, "missing", {"private": []})
        _seed(reg, ws, "demo")
        old = get_instance_state(reg, "demo")["identity"]
        create_operation(reg, operation_id="stale", kind="change", payload={},
                         instance_id="demo", instance_identity=old)
        assert has_unfinished_operations(reg, instance_id="demo")
        new = ensure_instance_identity(reg, "demo", force_new=True)
        assert old != new["identity"]
        assert not has_unfinished_operations(reg, instance_id="demo")
    finally:
        reg.close()


def test_agent_auth_never_elevates_forwarded_or_denied_session(tmp_path):
    from types import SimpleNamespace

    from starlette.requests import Request
    from local_webpage_access.agent.auth import AgentAuthError, authenticate_local_owner
    from local_webpage_access.manager_api import ensure_token

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    token = ensure_token(ws)
    headers = [(b"host", b"localhost:17800"), (b"authorization", f"Bearer {token}".encode())]
    scope = {"type": "http", "client": ("127.0.0.1", 12345), "headers": headers}
    assert authenticate_local_owner(Request(scope), ws).kind == "local_owner"
    denied = SimpleNamespace(allowed=True, local_agent_allowed=False)
    with pytest.raises(AgentAuthError, match="本机直连"):
        authenticate_local_owner(Request({**scope, "state": {"manager_decision": denied}}), ws)
    for header in (b"forwarded", b"x-forwarded-for", b"x-real-ip", b"x-forwarded-host"):
        with pytest.raises(AgentAuthError, match="反代头"):
            authenticate_local_owner(Request({**scope, "headers": [*headers, (header, b"127.0.0.1")]}), ws)


def test_no_gateway_cannot_attest_and_empty_process_info_blocks_reload(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from local_webpage_access import visibility_apply
    from local_webpage_access.visibility_manager import (
        apply_management_change, preview_management_change,
    )

    ws, reg = _new_ws(tmp_path)
    reg.close()
    gateway = SimpleNamespace(
        ws=ws, detect_backend=lambda: "caddy",
        inspect_caddy_owner=lambda: dict(
            owner="lwa_service_user", workspace_match=True, admin_alive=True, pid=12345,
        ),
    )
    monkeypatch.setattr(visibility_apply, "_pid_cmdline", lambda _: "")
    with pytest.raises(visibility_apply.GatewayIsolationError, match="命令行"):
        visibility_apply.assert_workspace_gateway_owned(gateway)

    config = load_config(ws)
    policy = config.visibility
    current = policy.management.model_copy(update={"scope": "lan", "networks": ["192.168.1.0/24"]})
    save_workspace_visibility(ws, policy.model_copy(update={"management": current}))
    target = {"scope": "local"}
    preview = preview_management_change(current, target)
    result = apply_management_change(ws, target, preview_digest=preview["confirmationDigest"], confirmed=True)
    assert result["newEntryVerified"] is False
    assert result["oldEntryCleanup"] == "not_checked"
