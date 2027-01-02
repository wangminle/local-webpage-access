"""第二轮审计整改 W06–W12 专项回归。

覆盖数据一致性、可见性、Agent/生命周期与并发、管理 API 限额脱敏、
请求上下文与游标/事务/导入锁。全部使用临时目录、虚构数据与隔离网络。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.config import Config, PortPool
from local_webpage_access.errors import LifecycleError, LwaError
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry


# ---- 通用夹具 ---------------------------------------------------------------


def _module_real_import_holder() -> list[Any]:
    from local_webpage_access.importer import Importer

    return [Importer.import_from_dir]


_REAL_IMPORT_FROM_DIR = _module_real_import_holder()


def _write_workspace_config(ws: Workspace) -> None:
    from local_webpage_access.config import example_config_text

    ws.config_path.write_text(example_config_text(), encoding="utf-8")


def _make_static_zip(path: Path, html: str = "<h1>hello</h1>") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("index.html", html)
    return path


@pytest.fixture()
def mgr_env(workspace_root: Path):
    """带一个静态实例的管理页环境：(ws, cfg, reg, app, token, iid)。"""
    from local_webpage_access.importer import Importer
    from local_webpage_access.manager_api import create_app, ensure_token

    ws = Workspace(workspace_root)
    ws.ensure_workspace_dirs()
    _write_workspace_config(ws)
    config = Config(staticGateway="builtin", portPool=PortPool(start=21000, end=21050))
    reg = Registry(ws.db_path)
    reg.open()
    zip_path = _make_static_zip(ws.inbox / "seed.zip")
    result = Importer(ws, config, reg).import_zip(str(zip_path))
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    app.state.loopback_identity_trusted = True
    yield ws, config, reg, app, token, result.instance_id
    reg.close()


def _local_client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 50000))


def _remote_client(app: Any) -> TestClient:
    return TestClient(app, base_url="http://lan.example:17800", client=("10.9.8.7", 51000))


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# =============================================================================
# W06 跨文件与登记一致性
# =============================================================================


@pytest.mark.parametrize(
    ("text", "old", "new", "expected"),
    [
        ("/srv/lwa/apps/demo", "/srv/lwa", "/data/lwa", "/data/lwa/apps/demo"),
        ("/srv/lwa-backup/apps/demo", "/srv/lwa", "/data/lwa", "/srv/lwa-backup/apps/demo"),
        ("/srv/lwa2", "/srv/lwa", "/data/lwa", "/srv/lwa2"),
        (
            'cfg=/srv/lwa/apps/a path="/srv/lwa" alt=D:\\srv\\lwa\\apps\\b',
            "/srv/lwa",
            "/new root/lwa",
            'cfg=/new root/lwa/apps/a path="/new root/lwa" alt=D:\\srv\\lwa\\apps\\b',
        ),
        (
            "见 /srv/lwa/apps/a 与 /srv/lwa（旧路径）",
            "/srv/lwa",
            r"/tmp/新 空间\$\1",
            r"见 /tmp/新 空间\$\1/apps/a 与 /tmp/新 空间\$\1（旧路径）",
        ),
        # B12 边界：独立命令行参数/注释/兄弟词元仍须改写；空格兄弟目录与 Unicode 后缀不误伤。
        (
            "ExecStart=/usr/bin/python3 -m lwa daemon --workspace /opt/lwa --foreground",
            "/opt/lwa",
            "/srv/new",
            "ExecStart=/usr/bin/python3 -m lwa daemon --workspace /srv/new --foreground",
        ),
        (
            "path /opt/lwa # comment\ncfg=/opt/lwa next=1",
            "/opt/lwa",
            "/srv/new",
            "path /srv/new # comment\ncfg=/srv/new next=1",
        ),
        (
            'root * "/opt/lwa 2/apps/a" /opt/lwa 2/apps/b /opt/lwa副本/apps/c /opt/lwa/apps/d',
            "/opt/lwa",
            "/srv/new",
            'root * "/opt/lwa 2/apps/a" /opt/lwa 2/apps/b /opt/lwa副本/apps/c /srv/new/apps/d',
        ),
        (
            r"root=C:/a/lwa/apps/x alt=C:\a\lwa\apps\y",
            r"C:\a\lwa",
            r"D:\b\lwa",
            r"root=D:\b\lwa/apps/x alt=D:\b\lwa\apps\y",
        ),
    ],
)
def test_m28_text_path_rewrite_keeps_path_boundaries(
    text: str, old: str, new: str, expected: str
) -> None:
    from local_webpage_access.workspace_migrate import _contains_old_path, _rewrite_text_paths

    out = _rewrite_text_paths(text, old, new)
    assert out == expected
    if out != text:
        assert _contains_old_path(text, old) is True
    if old != new and old not in new:
        assert _contains_old_path(out, old) is False
    if old != new:
        assert "\\1" not in out or new.endswith("\\1")


def test_m28_path_field_rewrite_full_components() -> None:
    from local_webpage_access.workspace_migrate import _rewrite_str

    assert _rewrite_str("/srv/lwa/apps/demo", "/srv/lwa", "/data/my ws") == "/data/my ws/apps/demo"
    assert _rewrite_str("C:\\lwa\\apps\\demo", "C:\\lwa", "D:\\new") == "D:\\new\\apps\\demo"
    assert _rewrite_str("/srv/lwa-backup", "/srv/lwa", "/data") == "/srv/lwa-backup"
    assert _rewrite_str("/srv/lwa", "/srv/lwa/", "/data/") == "/data"
    # 同名后缀与嵌套路径不能被误改
    assert _rewrite_str("/opt/srv/lwa", "/srv/lwa", "/data") == "/opt/srv/lwa"
    assert _rewrite_str("/srv/lwa/lwa", "/srv/lwa", "/data") == "/data/lwa"


def test_m27_snapshot_delete_path_rejects_symlink_and_accepts_derived(workspace: Workspace) -> None:
    from local_webpage_access.versions import _derive_snapshot_delete_path, build_snapshot_dir

    manifest_dir = workspace.app_manifest_path("demo").parent
    manifest_dir.mkdir(parents=True, exist_ok=True)
    target = build_snapshot_dir(workspace, "demo", 7)
    target.mkdir(parents=True, exist_ok=True)
    path, safe, reason = _derive_snapshot_delete_path(workspace, "demo", 7)
    assert safe is True and path == target and reason == ""

    outside = workspace.root.parent / "outside-snap"
    outside.mkdir(exist_ok=True)
    nested_parent = target.parent
    # 把 builds 目录替换成指向外部目录的符号链接，必须拒绝
    import shutil

    shutil.rmtree(nested_parent)
    nested_parent.symlink_to(outside, target_is_directory=True)
    _, safe2, reason2 = _derive_snapshot_delete_path(workspace, "demo", 7)
    assert safe2 is False and "符号链接" in reason2
    assert outside.exists()


def test_m19_alias_recovery_marker_records_pending_and_event(
    workspace: Workspace, registry: Registry
) -> None:
    from local_webpage_access.path_alias import (
        _alias_recovery_path,
        _mark_alias_recovery_pending,
    )

    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo", register_visibility=False)
    state = {
        "alias": "home-bookshelf",
        "previous_alias": "old-alias",
        "stage": "manifest_saving",
        "gateway_reloaded": True,
    }
    _mark_alias_recovery_pending(
        workspace,
        registry,
        "demo",
        state,
        failed_stage="registry_update",
        errors=["disk full", "event failed"],
    )
    data = json.loads(_alias_recovery_path(workspace, "demo").read_text(encoding="utf-8"))
    assert data["pending_recovery"] is True
    assert data["stage"] == "compensation_failed"
    assert data["failed_stage"] == "registry_update"
    assert data["compensation_errors"] == ["disk full", "event failed"]
    assert data["previous_alias"] == "old-alias"
    events = registry.list_events("demo")
    assert any(
        e.get("event_type") == "path-alias" and "待恢复" in str(e.get("message") or "")
        for e in events
    )


def test_m20_temp_dedicated_released_requires_ownership(workspace: Workspace) -> None:
    """M20：主机账本 workspace_id 不符时必须保留 pending，不误标他人资源已释放。"""
    from local_webpage_access.logging import now_iso
    from local_webpage_access.port_migration import _mark_temp_dedicated_released
    from local_webpage_access.visibility_store import _host_connect, host_ledger_path

    conn = _host_connect()
    try:
        conn.execute(
            "INSERT INTO host_visibility_reservations("
            "port, address_family, listen_host, workspace_id, instance_id, "
            "instance_identity, alias, purpose, reason, state, reserved_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                21001, "ipv4", "127.0.0.1", "ws-other", "demo", "ident-demo",
                "", "private", "test", "reserved", now_iso(),
            ),
        )
        conn.commit()
    finally:
        conn.close()
    result = _mark_temp_dedicated_released(
        workspace,
        {
            "port": 21001,
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "instance_id": "demo",
            "instance_identity": "ident-demo",
            "itemId": "item-1",
        },
        workspace_id="ws-real",
    )
    assert result["ok"] is False
    assert result["host"] == "other_workspace"
    assert result["issues"] and "其他工作区" in result["issues"][0]["reason"]
    assert host_ledger_path().is_file()
    conn = sqlite3.connect(str(host_ledger_path()))
    try:
        row = conn.execute(
            "SELECT workspace_id, state FROM host_visibility_reservations WHERE port=21001"
        ).fetchone()
    finally:
        conn.close()
    assert row == ("ws-other", "reserved")


# =============================================================================
# W07 可见性：M10 严格路由校验
# =============================================================================


def _route_entry(**overrides: Any):
    from local_webpage_access.visibility_routes import RouteEntry

    base = dict(
        entry_id="private:demo",
        workspace_id="ws",
        scope="private",
        access_mode="lan",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=22350,
        upstream_host="127.0.0.1",
        upstream_port=21001,
        instance_id="demo",
        instance_identity="ident-demo",
        allowed_sources=("127.0.0.0/8",),
    )
    base.update(overrides)
    return RouteEntry(**base)


def test_m10_private_route_requires_allowed_sources_and_upstream() -> None:
    from local_webpage_access.visibility_routes import (
        RouteConflictError,
        RoutePlan,
        validate_route_plan,
    )

    with pytest.raises(RouteConflictError):
        validate_route_plan(RoutePlan("ws", (_route_entry(allowed_sources=()),)))
    with pytest.raises(RouteConflictError):
        validate_route_plan(RoutePlan("ws", (_route_entry(allowed_sources=("not-a-cidr",)),)))
    with pytest.raises(RouteConflictError):
        validate_route_plan(RoutePlan("ws", (_route_entry(upstream_host=""),)))
    with pytest.raises(RouteConflictError):
        validate_route_plan(RoutePlan("ws", (_route_entry(upstream_port=None),)))
    validate_route_plan(RoutePlan("ws", (_route_entry(),)))


def test_m14_overbroad_candidate_and_partial_availability() -> None:
    from local_webpage_access.visibility_sources import source_interfaces_for_networks

    candidates = [
        {
            "interface": "eth0",
            "address": "192.168.1.10",
            "prefixlen": 24,
            "network": "192.168.1.0/24",
            "trusted": True,
        },
        # 过宽候选（network 与 address/prefix 推导不一致）必须被拒
        {
            "interface": "eth1",
            "address": "10.0.0.5",
            "prefixlen": 8,
            "network": "10.0.0.0/8",
            "trusted": True,
        },
    ]
    info = source_interfaces_for_networks(["192.168.1.0/24"], candidates=candidates)
    assert info["availability"] == "available"
    assert info["allAuthorizedNetworksMatched"] is True
    assert [m["interface"] for m in info["matchingInterfaces"]] == ["eth0"]
    bad = source_interfaces_for_networks(
        ["10.0.0.0/8"],
        candidates=[{"interface": "eth1", "address": "10.0.0.5", "prefixlen": 8, "network": "10.0.0.0/16", "trusted": True}],
    )
    assert bad["availability"] == "unavailable"
    assert bad["hasTrustedPath"] is False


# =============================================================================
# W10 脱敏（M7）
# =============================================================================


def test_m7_redaction_structured_fields_and_text_samples(tmp_path: Path) -> None:
    from local_webpage_access.redaction import redact_payload, redact_text

    markers = {
        "SECRET_TOKEN_1",
        "PASSWORD_2",
        "APIKEY_3",
        "PRIVATE_4",
        "COOKIE_5",
        "URLPASS_6",
        "QUERY_7",
        "HEADER_8",
    }
    payload = {
        "token": "SECRET_TOKEN_1",
        "nested": {
            "password": "PASSWORD_2",
            "apiKey": "APIKEY_3",
            "privateKey": "PRIVATE_4",
            "valid_token": True,
            "message": "failed with token=SECRET_TOKEN_1 at /tmp/ws/apps/demo",
        },
        "headers": [
            "Authorization: Bearer HEADER_8",
            "Cookie: session=COOKIE_5",
            "X-LWA-Token: SECRET_TOKEN_1",
        ],
        "url": "https://user:URLPASS_6@example.test/path?token=QUERY_7&x=1",
        "raw_json": json.dumps({"password": "PASSWORD_2", "ok": "keep-me"}),
    }
    red = redact_payload(payload, tmp_path)
    blob = json.dumps(red, ensure_ascii=False)
    for marker in markers:
        assert marker not in blob, f"marker {marker} leaked: {blob}"
    assert red["nested"]["valid_token"] is True
    assert "keep-me" in blob
    # 非敏感结构仍可定位（文本保留故障信息，路径被工作区根替换）
    assert "failed with" in blob

    text = (
        "Authorization: Bearer HEADER_8\n"
        "X-LWA-Token: SECRET_TOKEN_1\n"
        "url=https://user:URLPASS_6@example.test/a?token=QUERY_7\n"
        '{"password":"PASSWORD_2","x":1}\n'
    )
    out = redact_text(text, tmp_path)
    for marker in markers:
        assert marker not in out, f"text marker {marker} leaked: {out}"
    # 幂等
    assert redact_text(out, tmp_path) == out


def test_m7_address_anonymization_is_separate_and_idempotent() -> None:
    from local_webpage_access.redaction import redact_text

    text = (
        "private 192.168.1.25 public 8.8.8.8 v6 2001:4860:4860::8888 "
        "mapped ::ffff:192.168.1.25 loop 127.0.0.1 v6loop ::1 "
        "tailscale fd7a:115c:a1e0::1234"
    )
    out = redact_text(text, anonymize_addresses=True)
    for original in ("192.168.1.25", "8.8.8.8", "2001:4860:4860::8888", "fd7a:115c:a1e0::1234"):
        assert original not in out
    assert "192.0.2." in out and "203.0.113." in out and "2001:db8:" in out
    assert "127.0.0.1" in out and "::1" in out
    assert redact_text(out, anonymize_addresses=True) == out
    # 默认不启用地址匿名化：地址仍保留用于故障定位
    assert "192.168.1.25" in redact_text(text)


def test_m7_evidence_sanitization_ipv6_and_mapped_no_truncation() -> None:
    from local_webpage_access.evidence_sanitization import sanitize_environment_text

    text = (
        "connect ::ffff:192.168.1.5 via 2001:4860:4860::8888 and fd7a:115c:a1e0::9 "
        "local ::1 unknown 10.0.0.8"
    )
    out = sanitize_environment_text(text)
    assert "192.168.1.5" not in out
    assert "2001:4860:4860::8888" not in out
    assert "fd7a:115c:a1e0::9" not in out
    assert "10.0.0.8" not in out
    assert "::1" in out
    assert "2001:db8::11" in out
    assert "192.168.1" not in out
    assert sanitize_environment_text(out) == out

# =============================================================================
# W09 管理接口输入与授权
# =============================================================================


def test_m1_remote_directory_permission_matrix_before_scan(monkeypatch, mgr_env) -> None:
    from local_webpage_access.importer import Importer

    ws, cfg, reg, app, token, iid = mgr_env
    local = _local_client(app)
    remote = _remote_client(app)
    try:
        called: list[str] = []

        def deny_import(*args, **kwargs):
            called.append("import")
            raise AssertionError("远程请求不得在权限拒绝后扫描/打包目录")

        monkeypatch.setattr(Importer, "import_from_dir", deny_import)
        src = ws.root.parent / "remote-new-source"
        src.mkdir(exist_ok=True)
        (src / "index.html").write_text("<h1>new</h1>", encoding="utf-8")
        resp = remote.post(
            "/api/import-from-dir",
            headers=_auth(token),
            json={"sourceDir": str(src)},
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "host_directory_forbidden"
        assert called == []
        monkeypatch.undo()
        monkeypatch.setattr(Importer, "import_from_dir", _REAL_IMPORT_FROM_DIR[0])

        # 本机回环管理员可选取新目录并产生审计事件
        def fake_start(ws_, cfg_, reg_, instance_id, **kwargs):
            from local_webpage_access.models import (
                DesiredState,
                InstanceManifest,
                Status,
            )

            m = InstanceManifest.load(ws_.app_manifest_path(instance_id))
            m.status = Status.RUNNING
            m.desiredState = DesiredState.RUNNING
            m.save(ws_.app_manifest_path(instance_id))
            reg_.update_status(instance_id, Status.RUNNING.value, desired_state="running")
            return m

        monkeypatch.setattr("local_webpage_access.lifecycle.start_instance", fake_start)
        folder = ws.root.parent / "local-folder-site"
        folder.mkdir(exist_ok=True)
        (folder / "index.html").write_text("<h1>folder</h1>", encoding="utf-8")
        resp = local.post(
            "/api/import-from-dir",
            headers=_auth(token),
            json={"sourceDir": str(folder), "name": "folder-site"},
        )
        assert resp.status_code == 200, resp.text
        folder_iid = resp.json()["instanceId"]
        events = reg.list_events(folder_iid)
        assert any(
            e.get("event_type") == "security"
            and "local_loopback" in str(e.get("message") or "")
            for e in events
        )

        # 远程换源：在任何 validate/pack 前拒绝
        def deny_update(*args, **kwargs):
            called.append("update")
            raise AssertionError("远程换源不得进入 importer")

        monkeypatch.setattr(Importer, "update_from_dir", deny_update)
        other = ws.root.parent / "remote-other-source"
        other.mkdir(exist_ok=True)
        (other / "index.html").write_text("<h1>other</h1>", encoding="utf-8")
        resp = remote.post(
            f"/api/instances/{folder_iid}/update-from-dir",
            headers=_auth(token),
            json={"sourceDir": str(other), "allowSourceChange": True},
        )
        assert resp.status_code == 403, resp.text
        assert resp.json()["error"]["code"] == "host_directory_forbidden"
        assert called == []

        # 本机换源必须显式 allowSourceChange，未确认时也在 importer 前 409
        resp = local.post(
            f"/api/instances/{folder_iid}/update-from-dir",
            headers=_auth(token),
            json={"sourceDir": str(other)},
        )
        assert resp.status_code == 409, resp.text
        assert resp.json()["error"]["code"] == "source_change_confirm"
        assert called == []

        # 远程刷新既有关联源（省略 sourceDir）允许进入 importer 并审计
        class _Res:
            source_dir_changed = False
            skipped = False
            needs_rebuild = False
            needs_restart = False
            rebuilt = False
            prev_hash = "p"
            zip_hash = "z"
            new_source_dir = str(folder)

        monkeypatch.setattr(
            Importer, "update_from_dir", lambda *a, **k: _Res()
        )
        resp = remote.post(
            f"/api/instances/{folder_iid}/update-from-dir",
            headers=_auth(token),
            json={},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["runtimeAction"] == "source_only"
        events = reg.list_events(folder_iid)
        assert any(
            e.get("event_type") == "update"
            and "remote_admin" in str(e.get("message") or "")
            for e in events
        )
    finally:
        local.close()
        remote.close()


def test_m2_proxy_identity_matrix_and_write_credential(monkeypatch, mgr_env) -> None:
    from local_webpage_access.manager_api import ensure_agent_token, read_agent_token

    ws, cfg, reg, app, token, iid = mgr_env
    local = _local_client(app)
    remote = _remote_client(app)
    app.state.gateway_tls = False
    try:
        # TLS/反代关闭：明确本机直连读免 token
        assert local.get("/api/instances").status_code == 200
        # 写请求任何模式均要求有效凭据
        agent_token = ensure_agent_token(ws)
        assert agent_token != token and read_agent_token(ws) == agent_token
        direct_write = local.post(f"/api/instances/{iid}/stop")
        assert direct_write.status_code == 403
        assert direct_write.json()["error"]["code"] == "csrf_forbidden"
        agent_write = local.post(
            f"/api/instances/{iid}/stop", headers=_auth(agent_token)
        )
        assert agent_write.status_code == 403
        token_write = local.post(
            "/api/instances/missing/stop", headers=_auth(token)
        )
        assert token_write.status_code == 404

        app.state.gateway_tls = True
        # 无反代头 = 明确直连本机
        assert local.get("/api/instances").status_code == 200
        # 可信反代完整链：单跳或多跳全回环
        assert (
            local.get(
                "/api/instances", headers={"X-Forwarded-For": "127.0.0.1"}
            ).status_code
            == 200
        )
        assert (
            local.get(
                "/api/instances",
                headers={"X-Forwarded-For": "127.0.0.1, 127.0.0.2"},
            ).status_code
            == 200
        )
        assert (
            local.get(
                "/api/instances",
                headers={"Forwarded": "for=127.0.0.1;proto=https"},
            ).status_code
            == 200
        )
        assert (
            local.get("/api/instances", headers={"X-Real-IP": "::1"}).status_code
            == 200
        )
        # 证据不全/错误/多跳非回环取消本机豁免
        for headers in (
            {"X-Forwarded-For": ""},
            {"X-Forwarded-For": "unknown"},
            {"X-Forwarded-For": "127.0.0.1, 10.9.8.7"},
            {"X-Forwarded-For": "10.9.8.7"},
            {"X-Forwarded-Proto": "https"},
            {"X-Forwarded-Host": "lan.example"},
            {"Forwarded": "proto=https"},
            {"Forwarded": "for=_hidden"},
            {"X-Real-IP": "_hidden"},
            {"X-Forwarded-For": "::ffff:10.0.0.5"},
        ):
            resp = local.get("/api/instances", headers=headers)
            assert resp.status_code == 401, (headers, resp.text)
        # 本机 peer 但 Host 非本机名（DNS rebinding）也不得豁免
        assert (
            local.get(
                "/api/instances",
                headers={"X-Forwarded-For": "127.0.0.1", "Host": "evil.example"},
            ).status_code
            == 401
        )
        # 远程管理写必须有效管理 token（Agent token 不可调用）
        assert remote.post(f"/api/instances/{iid}/stop").status_code == 401
        assert (
            remote.post(
                f"/api/instances/{iid}/stop", headers=_auth(agent_token)
            ).status_code
            == 401
        )
    finally:
        app.state.gateway_tls = False
        local.close()
        remote.close()


def test_m3_strict_booleans_reject_bad_types_without_side_effects(
    monkeypatch, mgr_env
) -> None:
    from local_webpage_access.manager_api import _api_bool, _body_bool
    from local_webpage_access.models import InstanceManifest

    for value in ("false", "true", 0, 1, None, [], {}):
        with pytest.raises(Exception):
            _body_bool({"x": value}, "x", False)
        with pytest.raises(Exception):
            _api_bool({"x": value}, "x")
    assert _body_bool({}, "x", True) is True
    assert _body_bool({"x": False}, "x", True) is False
    assert _api_bool({}, "x") is False

    ws, cfg, reg, app, token, iid = mgr_env
    client = _local_client(app)
    try:
        import local_webpage_access.path_alias as pa

        alias_calls: list[bool] = []

        def fake_alias(ws_, cfg_, reg_, instance_id, alias, *, skip_compat_check=False, **kw):
            alias_calls.append(bool(skip_compat_check))
            return SimpleNamespace(to_dict=lambda: {"alias": alias})

        monkeypatch.setattr(pa, "set_instance_path_alias", fake_alias)
        for bad in ("false", None, 1, "true", []):
            resp = client.patch(
                f"/api/instances/{iid}/path-alias",
                headers=_auth(token),
                json={"alias": "x", "skipCompatCheck": bad},
            )
            assert resp.status_code == 400, (bad, resp.text)
        assert alias_calls == []
        for payload, expected in (
            ({"alias": "x"}, False),
            ({"alias": "x", "skipCompatCheck": False}, False),
            ({"alias": "x", "skipCompatCheck": True}, True),
        ):
            resp = client.patch(
                f"/api/instances/{iid}/path-alias",
                headers=_auth(token),
                json=payload,
            )
            assert resp.status_code == 200, resp.text
            assert alias_calls[-1] is expected

        mpath = ws.app_manifest_path(iid)
        baseline = InstanceManifest.load(mpath).model_dump(
            include={"verificationOverrides"}
        ) if hasattr(InstanceManifest, "model_fields") else None
        before_bytes = mpath.read_bytes()
        for payload in (
            {"reset": "true"},
            {"reset": None},
            {"disableAutoProbes": ""},
            {"disableAutoProbes": "false"},
            {"probes": "not-a-list"},
            {"probes": {"path": "/x"}},
        ):
            resp = client.patch(
                f"/api/instances/{iid}/verification",
                headers=_auth(token),
                json=payload,
            )
            assert resp.status_code == 400, (payload, resp.text)
            assert mpath.read_bytes() == before_bytes
        assert baseline is None or isinstance(baseline, dict)
        resp = client.patch(
            f"/api/instances/{iid}/verification",
            headers=_auth(token),
            json={"disableAutoProbes": True},
        )
        assert resp.status_code == 200
        assert resp.json()["overrides"]["disableAutoProbes"] is True
        resp = client.patch(
            f"/api/instances/{iid}/verification",
            headers=_auth(token),
            json={"disableAutoProbes": False},
        )
        assert resp.status_code == 200
        assert resp.json()["overrides"]["disableAutoProbes"] is False
        resp = client.patch(
            f"/api/instances/{iid}/verification",
            headers=_auth(token),
            json={"reset": True},
        )
        assert resp.status_code == 200
        assert resp.json()["overrides"] == {}
    finally:
        client.close()


@pytest.mark.parametrize(
    "blocked_kind",
    ["permission_denied", "session_refresh", "probe_failed"],
)
def test_m4_update_preflight_blocks_all_entries_before_importer(
    monkeypatch, blocked_kind, mgr_env
) -> None:
    from local_webpage_access import capability
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    ws, cfg, reg, app, token, iid = mgr_env
    cid = f"api-{blocked_kind.replace('_', '-')}"
    manifest = seed_instance_manifest(
        reg,
        ws,
        make_container_manifest(
            cid,
            desiredState=DesiredState.RUNNING,
            status=Status.STOPPED,
        ),
    )
    assert manifest.id == cid
    calls: list[str] = []

    def deny(*args, **kwargs):
        calls.append("importer")
        raise AssertionError("Docker 门禁拒绝后不得写入源码")

    monkeypatch.setattr(Importer, "update_zip", deny)
    monkeypatch.setattr(Importer, "update_from_dir", deny)
    monkeypatch.setattr(Importer, "update_from_git", deny)

    class _Report:
        def to_dict(self):
            if blocked_kind == "permission_denied":
                caps = {"managerDockerAccess": "permission_denied"}
            elif blocked_kind == "session_refresh":
                caps = {"sessionRefreshRequired": True}
            else:
                caps = {}
            return {"capabilities": caps}

    def fake_collect(**kwargs):
        if blocked_kind == "probe_failed":
            raise RuntimeError("probe crashed")
        return _Report()

    monkeypatch.setattr(capability, "collect_capability_report", fake_collect)
    zip_path = _make_static_zip(ws.inbox / "update.zip")
    client = _local_client(app)
    try:
        for endpoint, payload in (
            (f"/api/instances/{cid}/update", {"zipPath": zip_path.name}),
            (f"/api/instances/{cid}/update-from-dir", {}),
            (f"/api/instances/{cid}/update-from-git", {}),
        ):
            resp = client.post(endpoint, headers=_auth(token), json=payload)
            assert resp.status_code == 409, (endpoint, resp.text)
            err = resp.json()["error"]
            assert err["code"] == "capability_denied"
            assert err["detail"]["stage"] == "preflight"
            assert err["detail"]["sourceUpdated"] is False
        assert calls == []
    finally:
        client.close()


def test_m4_update_recheck_after_source_sync_blocks_runtime(monkeypatch, mgr_env) -> None:
    from local_webpage_access import capability
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    ws, cfg, reg, app, token, iid = mgr_env
    cid = "api-recheck"
    seed_instance_manifest(
        reg,
        ws,
        make_container_manifest(
            cid, desiredState=DesiredState.RUNNING, status=Status.STOPPED
        ),
    )
    reports = iter(
        [
            _ReportCaps({}),
            _ReportCaps({"sessionRefreshRequired": True}),
        ]
    )
    monkeypatch.setattr(
        capability, "collect_capability_report", lambda **kwargs: next(reports)
    )

    class _Res:
        skipped = False
        rebuilt = False
        needs_rebuild = True
        needs_restart = False
        prev_hash = "p"
        zip_hash = "z"

    monkeypatch.setattr(Importer, "update_zip", lambda *a, **k: _Res())
    rebuilt: list[str] = []
    monkeypatch.setattr(
        "local_webpage_access.lifecycle.rebuild_instance",
        lambda *a, **k: rebuilt.append("rebuild"),
    )
    zip_path = _make_static_zip(ws.inbox / "recheck.zip")
    client = _local_client(app)
    try:
        resp = client.post(
            f"/api/instances/{cid}/update",
            headers=_auth(token),
            json={"zipPath": zip_path.name},
        )
        assert resp.status_code == 409, resp.text
        err = resp.json()["error"]
        assert err["code"] == "capability_denied"
        assert err["detail"] == {"stage": "pre_execute", "sourceUpdated": True}
        assert rebuilt == []
    finally:
        client.close()


class _ReportCaps:
    def __init__(self, caps: dict[str, Any]) -> None:
        self._caps = caps

    def to_dict(self) -> dict[str, Any]:
        return {"capabilities": self._caps}


def test_m4_static_source_only_update_semantics(monkeypatch, mgr_env) -> None:
    from local_webpage_access.importer import Importer

    ws, cfg, reg, app, token, iid = mgr_env

    class _Res:
        skipped = False
        rebuilt = False
        needs_rebuild = False
        needs_restart = False
        prev_hash = "old"
        zip_hash = "new"

    monkeypatch.setattr(Importer, "update_zip", lambda *a, **k: _Res())
    # 静态实例即使 Docker 能力探测失败也不应被阻断
    monkeypatch.setattr(
        "local_webpage_access.capability.collect_capability_report",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("static must not probe docker")),
    )
    zip_path = _make_static_zip(ws.inbox / "static-update.zip")
    client = _local_client(app)
    try:
        resp = client.post(
            f"/api/instances/{iid}/update",
            headers=_auth(token),
            json={"zipPath": zip_path.name, "restart": True},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["runtimeAction"] == "source_only"
        assert body["sourceOnly"] is True
        assert body["runtimeUpdated"] is False
        assert body["needsRebuild"] is False
    finally:
        client.close()


def test_m5_credentials_serialized_and_agent_separate(
    workspace: Workspace, monkeypatch
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from local_webpage_access import manager_api

    # 并发首次读取必须返回同一管理 token
    with ThreadPoolExecutor(max_workers=8) as pool:
        tokens = list(pool.map(lambda _: manager_api.ensure_token(workspace), range(8)))
    assert len(set(tokens)) == 1
    agent = manager_api.ensure_agent_token(workspace)
    assert agent != tokens[0]
    assert manager_api.read_agent_token(workspace) == agent

    # 自动与手动轮换交错：全部由同一凭据锁串行，最终代次是最后一个返回值
    barrier = threading.Barrier(6)
    results: list[tuple[str, str]] = []
    results_lock = threading.Lock()

    def record(kind: str, token: str) -> None:
        with results_lock:
            results.append((kind, token))

    def manual_rotate(idx: int) -> None:
        barrier.wait(timeout=3)
        record("manual", manager_api.rotate_token(workspace))

    def auto_rotate(idx: int) -> None:
        barrier.wait(timeout=3)
        out = manager_api.maybe_rotate_token(
            workspace, now="2030-01-01T00:00:00+00:00", hours=1
        )
        record("auto", out["token"])

    threads = [
        threading.Thread(target=manual_rotate, args=(i,)) for i in range(3)
    ] + [threading.Thread(target=auto_rotate, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
        assert not t.is_alive()
    final = manager_api.read_token(workspace)
    # 锁外 append 顺序与轮换顺序可能不同，不能假设 results[-1] 就是最后代次；
    # 必须断言最终盘上 token 恰为某一轮换结果、所有结果唯一且旧代次全部失效。
    assert len(results) == 6
    assert final in {tok for _, tok in results}
    assert sum(1 for _, tok in results if tok == final) == 1
    assert len({tok for _, tok in results}) == 6
    assert all(tok != final for _, tok in results if tok != final)
    # 旧代次立即失效，Agent 凭据始终与管理凭据分离
    assert manager_api.read_agent_token(workspace) == agent
    assert final != agent
    previous = {tok for _, tok in results if tok != final}
    for old in previous:
        assert old != final
    # 缺失 token 时 maybe_rotate 在持锁路径生成并确保 Agent 凭据存在
    ws2 = Workspace(workspace.root.parent / "ws-missing-token")
    ws2.ensure_workspace_dirs()
    created = manager_api.maybe_rotate_token(ws2, now="2030-01-01T00:00:00+00:00")
    assert created["rotated"] is True
    assert manager_api.read_token(ws2) == created["token"]
    assert manager_api.read_agent_token(ws2)
    assert manager_api.read_agent_token(ws2) != created["token"]


def test_m9_json_body_limits_middleware_and_handler(monkeypatch, mgr_env) -> None:
    from local_webpage_access.importer import Importer
    from local_webpage_access.request_limits import (
        MANAGER_JSON_BODY_LIMIT,
        RequestBodyLimitMiddleware,
        json_body_limit_for_path,
    )

    assert json_body_limit_for_path("/api/agent/v1/x") == 1024 * 1024
    assert json_body_limit_for_path("/api/visibility/x") == 512 * 1024
    assert json_body_limit_for_path("/api/instances") == MANAGER_JSON_BODY_LIMIT
    assert json_body_limit_for_path("/other") == MANAGER_JSON_BODY_LIMIT

    # 纯 ASGI：临界值、超一字节、无长度/分块、multipart 上传预算
    async def exercise(
        headers: list[tuple[bytes, bytes]], chunks: list[bytes], path: str = "/api/x"
    ) -> tuple[bool, int | None, bytes]:
        downstream: dict[str, Any] = {"called": False, "body": b""}
        sent: list[dict[str, Any]] = []

        async def downstream_app(scope, receive, send):
            downstream["called"] = True
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body") or b""
                if not msg.get("more_body"):
                    break
            downstream["body"] = body
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        received_iter = iter(chunks)

        async def receive():
            return {
                "type": "http.request",
                "body": next(received_iter, b""),
                "more_body": next(received_iter, None) is not None,
            }

        # 重新构造正确 more_body 语义
        def make_receive():
            index = {"i": 0}

            async def recv():
                i = index["i"]
                if i >= len(chunks):
                    return {"type": "http.request", "body": b"", "more_body": False}
                index["i"] = i + 1
                return {
                    "type": "http.request",
                    "body": chunks[i],
                    "more_body": index["i"] < len(chunks),
                }

            return recv

        async def send(msg):
            sent.append(msg)

        scope = {
            "type": "http",
            "method": "POST",
            "path": path,
            "headers": headers,
        }
        mw = RequestBodyLimitMiddleware(downstream_app)
        await mw(scope, make_receive(), send)
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        return bool(downstream["called"]), status, downstream["body"]

    limit = 100
    # 使用独立中间件实例不可改常量，改为用真实 MANAGER limit 生成 body
    big = b"a" * (MANAGER_JSON_BODY_LIMIT + 1)
    exact = b"a" * MANAGER_JSON_BODY_LIMIT
    called, status, _ = asyncio.run(
        exercise(
            [(b"content-length", str(len(big)).encode())],
            [big],
            "/api/instances/update",
        )
    )
    assert called is False and status == 413
    called, status, body_out = asyncio.run(
        exercise(
            [(b"content-length", str(len(exact)).encode())],
            [exact[:500000], exact[500000:]],
            "/api/instances/update",
        )
    )
    assert called is True and status == 200 and len(body_out) == len(exact)
    # 无 Content-Length 分块累计，超出一字节仍 413 且下游未执行
    called, status, _ = asyncio.run(
        exercise(
            [],
            [b"a" * 400000, b"a" * 400000, b"a" * (MANAGER_JSON_BODY_LIMIT - 799999)],
            "/api/instances/update",
        )
    )
    assert called is False and status == 413
    # 非白名单路径即使声明 multipart 也不能获得上传预算，仍按 JSON 限额拒绝
    upload_body = b"x" * (MANAGER_JSON_BODY_LIMIT + 1024 * 1024)
    called, status, body_out = asyncio.run(
        exercise(
            [(b"content-type", b"multipart/form-data; boundary=abc")],
            [upload_body],
            "/api/instances/update",
        )
    )
    assert called is False and status == 413
    assert limit == 100

    # 真实应用：请求体超限在处理器/鉴权前 413，导入处理器不执行
    ws, cfg, reg, app, token, iid = mgr_env

    def deny_import(*args, **kwargs):
        raise AssertionError("超限请求不得进入导入处理器")

    monkeypatch.setattr(Importer, "import_from_dir", deny_import)
    payload = json.dumps({"sourceDir": "/x", "pad": "a" * MANAGER_JSON_BODY_LIMIT}).encode()
    client = _local_client(app)
    try:
        resp = client.post(
            "/api/import-from-dir",
            headers={**_auth(token), "Content-Type": "application/json"},
            content=payload,
        )
        assert resp.status_code == 413, resp.text
        assert resp.json()["error"]["code"] == "payload_too_large"
        monkeypatch.setattr(Importer, "import_from_dir", _REAL_IMPORT_FROM_DIR[0])

        # 精确临界值不因 Content-Length 预判误拒（进入路由后返回应用层错误）
        prefix = b'{"sourceDir":"/x","pad":"'
        suffix = b'"}'
        exact_json = prefix + b"a" * (MANAGER_JSON_BODY_LIMIT - len(prefix) - len(suffix)) + suffix
        assert len(exact_json) == MANAGER_JSON_BODY_LIMIT
        resp = client.post(
            "/api/import-from-dir",
            headers={**_auth(token), "Content-Type": "application/json"},
            content=exact_json,
        )
        assert resp.status_code != 413, resp.text
    finally:
        client.close()


def test_m9_management_caddy_route_declares_body_limit() -> None:
    from local_webpage_access.visibility_routes import _render_group

    entry = _route_entry(
        entry_id="management:local",
        scope="management",
        access_mode="local",
        allowed_sources=(),
        instance_id=None,
        instance_identity=None,
        upstream_host="127.0.0.1",
        upstream_port=17800,
        listen_port=17800,
    )
    lines = _render_group([entry], None)
    text = "\n".join(lines)
    assert "request_body {" in text
    assert "max_size 1MiB" in text


def test_m8_unexpected_error_redacts_response_and_log_with_trace_id(
    monkeypatch, mgr_env
) -> None:
    from local_webpage_access import manager_api

    ws, cfg, reg, app, token, iid = mgr_env
    secret = "SECRET_BATTLE_TRACE_987"
    secret_path = str(ws.root / "private" / "token.txt")
    captured: list[tuple[Any, ...]] = []

    class _Log:
        def error(self, *args, **kwargs):
            captured.append(args)

        def warning(self, *args, **kwargs):
            pass

        def info(self, *args, **kwargs):
            pass

        def debug(self, *args, **kwargs):
            pass

        def exception(self, *args, **kwargs):
            captured.append(args)

    monkeypatch.setattr(manager_api, "log", _Log())

    def boom(*args, **kwargs):
        raise RuntimeError(f"token={secret} path={secret_path}")

    monkeypatch.setattr("local_webpage_access.lifecycle.start_instance", boom)
    client = TestClient(
        app,
        base_url="http://127.0.0.1:17800",
        client=("127.0.0.1", 50000),
        raise_server_exceptions=False,
    )
    try:
        trace = "trace-verify-001"
        resp = client.post(
            f"/api/instances/{iid}/start",
            headers={**_auth(token), "X-LWA-Trace-ID": trace},
        )
        assert resp.status_code == 500, resp.text
        assert resp.headers.get("X-LWA-Trace-ID") == trace
        body = resp.json()
        assert body["error"]["code"] == "internal"
        assert body["error"]["traceId"] == trace
        assert "服务器内部错误" in body["error"]["message"]
        raw = json.dumps(body, ensure_ascii=False)
        assert secret not in raw and str(ws.root) not in raw and secret_path not in raw
        log_text = "\n".join(str(item) for args in captured for item in args)
        assert trace in log_text
        assert secret not in log_text and str(ws.root) not in log_text
    finally:
        client.close()


# =============================================================================
# W11 构建和生命周期状态
# =============================================================================


def _hold_lock_and_bump_revisions(
    ws: Workspace, reg: Registry, iid: str, times: int = 2
) -> threading.Event:
    """持有实例锁并模拟不遵守锁的并发写入递增 revision。"""
    from local_webpage_access.lifecycle import instance_lock

    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        with instance_lock(ws, iid):
            held.set()
            for _ in range(times):
                current = reg.get_revision(iid)
                reg.cas_increment_revision(iid, int(current or 1))
            release.wait(timeout=10)

    threading.Thread(target=holder, daemon=True).start()
    assert held.wait(timeout=5)
    return release


def _patch_rebuild_hooks(monkeypatch, ws: Workspace, builder_calls: list[str]) -> None:
    from local_webpage_access import hosting, lifecycle, path_alias
    from local_webpage_access.models import InstanceManifest

    monkeypatch.setattr(lifecycle, "_sync_alias_port", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle, "check_source_staleness", lambda *a, **k: None)
    monkeypatch.setattr(path_alias, "maybe_verify_alias_after_start", lambda *a, **k: None)
    monkeypatch.setattr(
        path_alias, "maybe_restore_desired_alias_after_start", lambda *a, **k: False
    )

    def fake_host(ws_, cfg_, reg_, iid_, **kwargs):
        builder_calls.append(iid_)
        return InstanceManifest.load(ws_.app_manifest_path(iid_))

    monkeypatch.setattr(hosting, "host_instance", fake_host)

    class _Queue:
        def run(self, iid_, builder):
            return builder(iid_)

    monkeypatch.setattr(
        "local_webpage_access.build_queue.get_build_queue",
        lambda cfg_, reg_: _Queue(),
    )


def test_m18_rebuild_reads_revision_inside_lock_and_bumps_once(
    monkeypatch, workspace: Workspace, registry: Registry, config: Config
) -> None:
    from local_webpage_access.lifecycle import rebuild_instance
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import seed_static_instance

    iid = "demo"
    seed_static_instance(
        registry,
        workspace,
        iid,
        register_visibility=False,
        status=Status.STOPPED,
        desiredState=DesiredState.STOPPED,
    )
    calls: list[str] = []
    _patch_rebuild_hooks(monkeypatch, workspace, calls)
    initial_rev = registry.get_revision(iid)
    assert initial_rev == 1

    # 旧 expected_revision 请求等待锁期间 revision 已变：锁内复核拒绝，无副作用
    release = _hold_lock_and_bump_revisions(workspace, registry, iid, times=2)
    outcome: dict[str, Any] = {}

    def run_expected() -> None:
        try:
            rebuild_instance(
                workspace, config, registry, iid, expected_revision=initial_rev
            )
        except Exception as exc:  # noqa: BLE001
            outcome["exc"] = exc

    t = threading.Thread(target=run_expected, daemon=True)
    t.start()
    time.sleep(0.2)
    assert registry.get_revision(iid) == 3
    release.set()
    t.join(timeout=10)
    assert isinstance(outcome.get("exc"), LifecycleError)
    assert outcome["exc"].code == "revision_conflict"
    assert calls == []
    assert registry.get_revision(iid) == 3

    # 无 expected_revision：基于锁内最新 revision=3 执行，成功只递增一次到 4
    release2 = _hold_lock_and_bump_revisions(workspace, registry, iid, times=1)
    outcome2: dict[str, Any] = {}

    def run_unexpected() -> None:
        try:
            outcome2["manifest"] = rebuild_instance(workspace, config, registry, iid)
        except Exception as exc:  # noqa: BLE001
            outcome2["exc"] = exc

    t2 = threading.Thread(target=run_unexpected, daemon=True)
    t2.start()
    time.sleep(0.2)
    assert registry.get_revision(iid) == 4
    release2.set()
    t2.join(timeout=10)
    assert "exc" not in outcome2, outcome2.get("exc")
    assert calls == [iid]
    assert registry.get_revision(iid) == 5


def _building_setup(
    workspace: Workspace,
    registry: Registry,
    iid: str,
    *,
    started_at: str,
    owner_pid: int,
    owner_identity: str,
    slot_pid: int | None = None,
):
    from local_webpage_access.build_queue import CrossProcessBuildGate, _gate_db_path
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    seed_instance_manifest(
        registry,
        workspace,
        make_container_manifest(
            iid, desiredState=DesiredState.RUNNING, status=Status.BUILDING
        ),
    )
    registry.update_status(iid, Status.BUILDING.value)
    build_id = registry.add_build(iid, status="running", started_at=started_at)
    gate = CrossProcessBuildGate(_gate_db_path(registry), 1)
    gate.upsert_build_task(
        instance_id=iid,
        build_token="token-" + iid,
        status="building",
        owner_pid=owner_pid,
        owner_identity=owner_identity,
    )
    if slot_pid is not None:
        gate._conn.execute("BEGIN IMMEDIATE")
        gate._conn.execute("DELETE FROM build_slots")
        gate._conn.execute(
            "INSERT INTO build_slots(slot, instance_id, pid, acquired_at) VALUES(0,?,?,?)",
            (iid, slot_pid, time.time()),
        )
        gate._conn.execute("COMMIT")
    return gate, build_id


def test_m21_long_active_build_not_reaped_and_orphan_reaped_once(
    monkeypatch, workspace: Workspace, registry: Registry, config: Config
) -> None:
    from datetime import datetime, timedelta, timezone

    from local_webpage_access.build_queue import owner_process_identity
    from local_webpage_access.models import Status
    from local_webpage_access.status import sync_status

    config.buildTimeout = 7200
    old_started = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    gate, build_id = _building_setup(
        workspace,
        registry,
        "api-long",
        started_at=old_started,
        owner_pid=os.getpid(),
        owner_identity=owner_process_identity(),
        slot_pid=os.getpid(),
    )
    try:
        changed = sync_status(workspace, config, registry, "api-long")
        assert changed == {}
        row = registry.get_instance("api-long")
        assert row["status"] == Status.BUILDING.value
        builds = {b["id"]: b for b in registry.list_builds("api-long")}
        assert builds[build_id]["status"] == "running"
    finally:
        gate.close()

    # 已中断任务（owner/slot 进程均不存在）即使未超配置期限也应回收
    dead_pid = 2_000_000_000
    gate2, build_id2 = _building_setup(
        workspace,
        registry,
        "api-dead",
        started_at=old_started,
        owner_pid=dead_pid,
        owner_identity="dead-proc",
        slot_pid=dead_pid,
    )
    try:
        changed = sync_status(workspace, config, registry, "api-dead")
        assert changed == {"api-dead": "failed"}
        row = registry.get_instance("api-dead")
        assert row["status"] == "failed"
        builds = {b["id"]: b for b in registry.list_builds("api-dead")}
        assert builds[build_id2]["status"] == "failed"
        events = registry.list_events("api-dead")
        assert sum(1 for e in events if e.get("event_type") == "build_recover") == 1
        # 后续同步只做正常观测，不得再次产生 build_recover / 改写孤儿构建行
        sync_status(workspace, config, registry, "api-dead")
        events2 = registry.list_events("api-dead")
        assert sum(1 for e in events2 if e.get("event_type") == "build_recover") == 1
        builds_after = {b["id"]: b for b in registry.list_builds("api-dead")}
        assert builds_after[build_id2]["status"] == "failed"
    finally:
        gate2.close()


def test_m21_readonly_uri_special_path_and_read_error(tmp_path: Path) -> None:
    from local_webpage_access import status as status_mod
    from local_webpage_access.build_queue import CrossProcessBuildGate, _gate_db_path
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    ws = Workspace(tmp_path / "路径 空格 # % 特殊" / "ws")
    ws.ensure_workspace_dirs()
    _write_workspace_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    gate = None
    try:
        seed_instance_manifest(
            reg,
            ws,
            make_container_manifest(
                "api-special", desiredState=DesiredState.RUNNING, status=Status.BUILDING
            ),
        )
        reg.update_status("api-special", Status.BUILDING.value)
        reg.add_build(
            "api-special", status="running", started_at="2020-01-01T00:00:00"
        )
        gate_db = _gate_db_path(reg)
        uri = status_mod._gate_db_readonly_uri(gate_db)
        assert "%20" in uri and "%23" in uri and "%25" in uri
        gate = CrossProcessBuildGate(gate_db, 1)
        assert gate.upsert_build_task(
            instance_id="api-special",
            build_token="tok-special",
            status="building",
            owner_pid=os.getpid(),
            owner_identity="cur",
        )
        task = status_mod._read_build_task_readonly(reg, "api-special")
        assert isinstance(task, dict) and task["build_token"] == "tok-special"
        assert task["owner_pid"] == os.getpid()

        # 找不到任务 -> None；读库损坏 -> 专用错误哨兵，保守不回收
        assert status_mod._read_build_task_readonly(reg, "missing") is None
        reg.update_last_operation(
            "api-special",
            {
                "source": "build_queue",
                "status": "building",
                "buildId": "tok-special",
                "startedAt": "2020-01-01T00:00:00",
            },
        )
        gate.close()
        gate = None
        gate_db.write_bytes(b"not a sqlite database at all")
        assert status_mod._read_build_task_readonly(reg, "api-special") is status_mod._BUILD_TASK_READ_ERROR
        assert status_mod._has_active_build_slot_readonly(reg, "api-special") is None
        op = status_mod._parse_last_operation(
            reg.get_instance("api-special")["last_operation_json"]
        )
        assert status_mod._detect_interrupted_operation_recovery(
            ws, reg, "api-special", op
        ) is None
        gate_db.unlink()
        assert status_mod._read_build_task_readonly(reg, "api-special") is None
        assert status_mod._has_active_build_slot_readonly(reg, "api-special") is False
    finally:
        if gate is not None:
            gate.close()
        reg.close()


def test_m22_restart_failure_preserved_across_stopped_observation(
    monkeypatch, workspace: Workspace, registry: Registry, config: Config
) -> None:
    from local_webpage_access import lifecycle
    from local_webpage_access.lifecycle import observe_status, restart_instance
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    iid = "api"
    seed_instance_manifest(
        registry,
        workspace,
        make_container_manifest(
            iid, desiredState=DesiredState.RUNNING, status=Status.STOPPED
        ),
    )

    def boom(*args, **kwargs):
        raise RuntimeError("部署失败：镜像构建失败 SECRET")

    monkeypatch.setattr(lifecycle, "_restart_instance_locked", boom)
    with pytest.raises(RuntimeError, match="部署失败"):
        restart_instance(workspace, config, registry, iid)
    row = registry.get_instance(iid)
    assert "部署失败" in (row.get("last_error") or "")
    assert json.loads(row["last_operation_json"])["status"] == "failed"

    class _FakeRuntime:
        def __init__(self, *a, **k):
            pass

        def is_running(self, iid_):
            return False

    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime", _FakeRuntime
    )
    observed = observe_status(workspace, config, registry, iid)
    assert observed == Status.STOPPED
    row = registry.get_instance(iid)
    assert row["status"] == "stopped"
    # 观测成功不得清掉最近一次操作失败原因
    assert "部署失败" in (row.get("last_error") or "")
    assert row.get("observation_error") is None
    assert row.get("observation_message") is None


def test_m22_stale_observation_dropped_and_success_clears_operation_error(
    monkeypatch, workspace: Workspace, registry: Registry, config: Config
) -> None:
    from local_webpage_access import lifecycle
    from local_webpage_access.lifecycle import observe_status, restart_instance
    from local_webpage_access.models import DesiredState, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    iid = "api"
    seed_instance_manifest(
        registry,
        workspace,
        make_container_manifest(
            iid, desiredState=DesiredState.RUNNING, status=Status.RUNNING
        ),
    )
    registry.update_status(iid, Status.RUNNING.value)

    class _NewOperationRuntime:
        def __init__(self, *a, **k):
            pass

        def is_running(self, iid_):
            # 观测期间另一个操作开始：写入新操作记录并进入过渡态
            registry.update_last_operation(
                iid_,
                {
                    "kind": "restart",
                    "status": "running",
                    "startedAt": "2030-01-01T00:00:00",
                    "source": "restart",
                },
            )
            registry.update_status(iid_, Status.BUILDING.value)
            return False

    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime", _NewOperationRuntime
    )
    observe_status(workspace, config, registry, iid)
    row = registry.get_instance(iid)
    assert row["status"] == "building"
    assert json.loads(row["last_operation_json"])["status"] == "running"
    assert row.get("observed_state") is None
    assert row.get("last_observed_at") is None

    # 后续真正成功重启才清除操作错误，且不清观测错误
    registry.update_status(
        iid,
        Status.STOPPED.value,
        last_error="旧部署错误",
        observation_error="permission_denied",
        observation_message="权限不足提示",
    )
    from local_webpage_access.models import InstanceManifest

    monkeypatch.setattr(
        lifecycle,
        "_restart_instance_locked",
        lambda ws, cfg, reg, iid_, **kw: InstanceManifest.load(
            ws.app_manifest_path(iid_)
        ).model_copy(update={"status": Status.RUNNING}),
    )
    result = restart_instance(workspace, config, registry, iid)
    assert result.lastOperation["status"] == "succeeded"
    row = registry.get_instance(iid)
    assert not row.get("last_error")
    # 观测错误仍保留（重启只清对应操作错误）
    assert row.get("observation_error") == "permission_denied"


@pytest.mark.parametrize("status_value", ["cancelling", "verifying"])
def test_m22_cancelling_and_verifying_observation_never_overwrites_transition(
    monkeypatch, workspace: Workspace, registry: Registry, config: Config, status_value: str
) -> None:
    from local_webpage_access.lifecycle import observe_status
    from local_webpage_access.models import DesiredState, InstanceManifest, Status
    from tests.scripts._helpers import make_container_manifest, seed_instance_manifest

    iid = f"api-{status_value}"
    status = Status(status_value)
    seed_instance_manifest(
        registry,
        workspace,
        make_container_manifest(
            iid,
            desiredState=DesiredState.RUNNING,
            status=status,
        ),
    )
    registry.update_status(iid, status.value)
    registry.update_last_operation(
        iid,
        {
            "kind": "restart",
            "status": "running",
            "startedAt": "2030-01-01T00:00:00",
            "source": "restart",
        },
    )

    class _StoppedRuntime:
        def __init__(self, *args, **kwargs):
            pass

        def is_running(self, instance_id):
            return False

    monkeypatch.setattr(
        "local_webpage_access.docker_runtime.DockerRuntime", _StoppedRuntime
    )
    observe_status(workspace, config, registry, iid)
    assert registry.get_instance(iid)["status"] == status_value
    assert InstanceManifest.load(workspace.app_manifest_path(iid)).status is status


def test_m29_same_instance_enqueue_rejected_and_slots_clean(
    workspace: Workspace, registry: Registry
) -> None:
    from local_webpage_access.build_queue import get_build_queue
    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo-a", register_visibility=False)
    seed_static_instance(registry, workspace, "demo-b", register_visibility=False)
    queue = get_build_queue(Config(buildConcurrency=2), registry)
    started = threading.Event()
    release = threading.Event()
    finished: list[str] = []

    def blocking_builder(iid: str) -> str:
        started.set()
        release.wait(timeout=10)
        finished.append(iid)
        return iid

    t = threading.Thread(target=queue.run, args=("demo-a", blocking_builder))
    t.start()
    assert started.wait(timeout=5)
    first_token = queue._gate.get_build_task("demo-a")["build_token"]

    # 同实例并发第二代必须被拒绝，不覆盖活动任务
    with pytest.raises(LifecycleError) as excinfo:
        queue.run("demo-a", lambda iid: "should-not-run")
    assert excinfo.value.code == "build_in_progress"
    assert queue._gate.get_build_task("demo-a")["build_token"] == first_token
    assert queue._gate.get_build_task("demo-a")["status"] == "building"

    # 无关实例不被阻塞且可用第二并发槽
    assert queue.run("demo-b", lambda iid: "ok-b") == "ok-b"
    release.set()
    t.join(timeout=10)
    assert not t.is_alive()
    assert finished == ["demo-a"]
    assert queue._gate.get_build_task("demo-a")["status"] == "success"
    assert queue._gate._local_users == 0
    slots = queue._gate._conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()[0]
    assert slots == 0
    # 旧代次结束后允许新代次正常入队
    assert queue.run("demo-a", lambda iid: "next") == "next"
    new_token = queue._gate.get_build_task("demo-a")["build_token"]
    assert new_token != first_token


def test_m29_gate_update_transaction_exception_rolls_back(tmp_path: Path) -> None:
    from local_webpage_access.build_queue import CrossProcessBuildGate

    gate = CrossProcessBuildGate(tmp_path / "locks.db", 1)
    real = gate._conn
    assert gate.upsert_build_task(
        instance_id="demo",
        build_token="tok-1",
        status="queued",
        owner_pid=os.getpid(),
        owner_identity="owner",
    )

    class _FailingConn:
        def __init__(self, inner):
            object.__setattr__(self, "_inner", inner)

        def __getattr__(self, name):
            return getattr(object.__getattribute__(self, "_inner"), name)

        def __setattr__(self, name, value):
            setattr(object.__getattribute__(self, "_inner"), name, value)

        def execute(self, sql, *args, **kwargs):
            if str(sql).lstrip().upper().startswith("UPDATE BUILD_TASKS"):
                raise sqlite3.OperationalError("injected update failure")
            return object.__getattribute__(self, "_inner").execute(sql, *args, **kwargs)

    gate._conn = _FailingConn(real)
    try:
        with pytest.raises(sqlite3.OperationalError):
            gate.update_build_task("demo", build_token="tok-1", status="building")
        assert not real.in_transaction
        row = gate.get_build_task("demo")
        assert row["build_token"] == "tok-1"
        assert row["status"] == "queued"
    finally:
        gate._conn = real
        gate.close()


def test_m29_old_gate_retired_waits_for_holder_then_closes(
    workspace: Workspace, registry: Registry
) -> None:
    """B01：生产入口 get_build_queue 调整并发度须走 _retire，不得立即 close 打断在途构建。"""
    from local_webpage_access.build_queue import get_build_queue
    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo-a", register_visibility=False)
    seed_static_instance(registry, workspace, "demo-b", register_visibility=False)
    cfg1 = Config(buildConcurrency=1)
    queue1 = get_build_queue(cfg1, registry)
    gate1 = queue1._gate
    started = threading.Event()
    release = threading.Event()
    outcome: dict[str, Any] = {}

    def builder(iid: str) -> str:
        started.set()
        release.wait(timeout=10)
        return iid

    def run_a() -> None:
        try:
            outcome["result"] = queue1.run("demo-a", builder)
        except Exception as exc:  # noqa: BLE001
            outcome["exc"] = exc

    t = threading.Thread(target=run_a)
    t.start()
    assert started.wait(timeout=5)
    # 在途通过生产入口调整并发度：旧 gate 退役但持有者仍在跑，不能提前关闭
    cfg2 = Config(buildConcurrency=2)
    queue2 = get_build_queue(cfg2, registry)
    assert queue2 is not queue1
    assert queue2._gate is not gate1
    assert gate1._closed is False
    assert queue2.run("demo-b", lambda iid: "ok") == "ok"
    release.set()
    t.join(timeout=10)
    assert not t.is_alive()
    assert outcome.get("result") == "demo-a", outcome
    assert gate1._closed is True
    # 在途构建终态正常写入持久化任务行并释放槽位
    assert queue2._gate.get_build_task("demo-a")["status"] == "success"
    slots = queue2._gate._conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()[0]
    assert slots == 0


def test_m29_b02_crash_dead_task_row_self_heals_via_get_build_queue(
    workspace: Workspace, registry: Registry
) -> None:
    """B02：上次构建进程崩溃遗留死任务行/槽位，生产入口 upsert 必须事务内自愈。"""
    from local_webpage_access.build_queue import _gate_db_path, get_build_queue
    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo-dead", register_visibility=False)
    dead_pid = 2_000_000_000
    gate_db = _gate_db_path(registry)
    import sqlite3

    conn = sqlite3.connect(str(gate_db))
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS build_slots (slot INTEGER PRIMARY KEY, instance_id TEXT NOT NULL, pid INTEGER NOT NULL, acquired_at REAL NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS build_tasks (instance_id TEXT PRIMARY KEY, build_token TEXT NOT NULL, status TEXT NOT NULL, owner_pid INTEGER NOT NULL, owner_identity TEXT, worker_pid INTEGER, worker_pgid INTEGER, worker_identity TEXT, cancel_requested_at REAL, updated_at REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO build_tasks(instance_id, build_token, status, owner_pid, owner_identity, updated_at) "
            "VALUES('demo-dead','dead-token','building',?,'dead-identity',?)",
            (dead_pid, time.time()),
        )
        conn.execute(
            "INSERT INTO build_slots(slot, instance_id, pid, acquired_at) VALUES(0,'demo-dead',?,?)",
            (dead_pid, time.time()),
        )
        conn.commit()
    finally:
        conn.close()
    queue = get_build_queue(Config(buildConcurrency=1), registry)
    assert queue.run("demo-dead", lambda iid: "recovered") == "recovered"
    row = queue._gate.get_build_task("demo-dead")
    assert row is not None and row["status"] == "success"
    assert row["build_token"] != "dead-token"
    slots = queue._gate._conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()[0]
    assert slots == 0


def test_m29_cancel_window_does_not_lose_cancellation_or_run_builder(
    workspace: Workspace, registry: Registry
) -> None:
    """M29：内存登记与 initial_persist 之间到达的取消不得被 queued 覆盖后仍执行构建。"""
    from local_webpage_access.build_queue import get_build_queue
    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo-cancel", register_visibility=False)
    queue = get_build_queue(Config(buildConcurrency=1), registry)
    gate = queue._gate
    entering = threading.Event()
    release_persist = threading.Event()
    original_upsert = gate.upsert_build_task

    def gated_upsert(**kwargs):
        if kwargs.get("status") == "queued":
            entering.set()
            release_persist.wait(timeout=5)
        return original_upsert(**kwargs)

    gate.upsert_build_task = gated_upsert
    builder_called: list[str] = []
    outcome: dict[str, Any] = {}

    def run_fn() -> None:
        try:
            outcome["result"] = queue.run(
                "demo-cancel", lambda iid: builder_called.append(iid) or "ran"
            )
        except Exception as exc:  # noqa: BLE001
            outcome["exc"] = exc

    t_run = threading.Thread(target=run_fn)
    t_run.start()
    assert entering.wait(timeout=5)
    cancel_outcome: dict[str, Any] = {}

    def cancel_fn() -> None:
        cancel_outcome["value"] = queue.cancel("demo-cancel", wait_timeout=5)

    t_cancel = threading.Thread(target=cancel_fn)
    t_cancel.start()
    time.sleep(0.1)
    # 取消线程被 _guard 阻塞在 initial_persist 之外；放行后取消必须看到一致 queued 状态
    assert t_cancel.is_alive()
    release_persist.set()
    t_run.join(timeout=10)
    t_cancel.join(timeout=10)
    assert not t_run.is_alive() and not t_cancel.is_alive()
    assert builder_called == []
    exc = outcome.get("exc")
    assert isinstance(exc, LifecycleError) and "已取消" in str(exc)
    assert cancel_outcome["value"].outcome == "cancelled"
    row = gate.get_build_task("demo-cancel")
    assert row is not None and row["status"] == "cancelled"
    slots = gate._conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()[0]
    assert slots == 0


def test_m29_cancel_wait_does_not_block_unrelated_instance(
    workspace: Workspace, registry: Registry
) -> None:
    from local_webpage_access.build_queue import BuildQueue
    from tests.scripts._helpers import seed_static_instance

    seed_static_instance(registry, workspace, "demo-a", register_visibility=False)
    seed_static_instance(registry, workspace, "demo-b", register_visibility=False)
    queue = BuildQueue(Config(), registry, concurrency=2)
    started = threading.Event()
    release = threading.Event()

    def blocking(iid: str) -> str:
        started.set()
        release.wait(timeout=10)
        return iid

    run_a: dict[str, Any] = {}

    def run_a_fn() -> None:
        try:
            run_a["result"] = queue.run("demo-a", blocking)
        except Exception as exc:  # noqa: BLE001
            run_a["exc"] = exc

    ta = threading.Thread(target=run_a_fn)
    ta.start()
    assert started.wait(timeout=5)
    cancel_result: dict[str, Any] = {}

    def cancel_a() -> None:
        cancel_result["value"] = queue.cancel("demo-a", wait_timeout=5)

    tc = threading.Thread(target=cancel_a)
    tc.start()
    # 取消线程正在锁外等待旧任务退出；无关实例应能立即完成
    deadline = time.time() + 2
    while time.time() < deadline and not tc.is_alive():
        time.sleep(0.02)
    assert tc.is_alive()
    assert queue.run("demo-b", lambda iid: "ok-b") == "ok-b"
    release.set()
    tc.join(timeout=10)
    ta.join(timeout=10)
    assert cancel_result["value"].outcome == "cancelled"
    assert "exc" in run_a
    slots = queue._gate._conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()[0]
    assert slots == 0


# =============================================================================
# W12 游标、事务与导入锁
# =============================================================================


def test_h9_conflict_discards_stale_batch_then_rereads(tmp_path: Path) -> None:
    from local_webpage_access.pageviews import (
        PageviewStore,
        _ingest_builtin,
        _InstanceSource,
        _read_new_lines,
        builtin_cursor_key,
        parse_clf_line,
    )

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    logs = ws.app_logs("demo")
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / "gateway.log"
    line1 = '127.0.0.1 - - [28/Jul/2026 00:30:00] "GET / HTTP/1.1" 200 1\n'
    log.write_text(line1, encoding="utf-8")
    store = PageviewStore.for_workspace(ws)
    try:
        key = builtin_cursor_key("demo")
        batch_a = _read_new_lines(log, key, store)
        batch_b = _read_new_lines(log, key, store)
        hits_a = [h for h in (parse_clf_line(x) for x in batch_a.lines) if h]
        hits_b = [h for h in (parse_clf_line(x) for x in batch_b.lines) if h]
        res_a: dict[str, bool] = {}
        res_b: dict[str, bool] = {}
        assert store.record_file_batch(
            {"demo": hits_a},
            "builtin",
            key,
            batch_a.next_offset,
            last_ts=batch_a.cursor_meta,
            expected_offset=batch_a.expected_offset,
            expected_meta=batch_a.expected_meta,
            expected_file_identity=batch_a.file_identity,
            file_path=log,
            commit_result=res_a,
        ) == 1
        assert res_a["committed"] is True
        # 旧读取者提交同一批：冲突丢弃，不写命中也不推进游标
        assert store.record_file_batch(
            {"demo": hits_b},
            "builtin",
            key,
            batch_b.next_offset,
            last_ts=batch_b.cursor_meta,
            expected_offset=batch_b.expected_offset,
            expected_meta=batch_b.expected_meta,
            expected_file_identity=batch_b.file_identity,
            file_path=log,
            commit_result=res_b,
        ) == 0
        assert res_b["committed"] is False
        assert store.summary()["demo"]["hits"] == 1

        # 文件从读取到提交间增长：身份变化也冲突丢弃；随后重读全部未读行不重复
        line2 = '127.0.0.1 - - [28/Jul/2026 00:31:00] "GET /about HTTP/1.1" 200 2\n'
        batch_c = _read_new_lines(log, key, store)
        log.write_text(line1 + line2, encoding="utf-8")
        res_c: dict[str, bool] = {}
        assert store.record_file_batch(
            {"demo": [h for h in (parse_clf_line(x) for x in batch_c.lines) if h]},
            "builtin",
            key,
            batch_c.next_offset,
            expected_offset=batch_c.expected_offset,
            expected_meta=batch_c.expected_meta,
            expected_file_identity=batch_c.file_identity,
            expected_size=batch_c.expected_size,
            file_path=log,
            commit_result=res_c,
        ) == 0
        assert res_c["committed"] is False
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        assert store.summary()["demo"]["hits"] == 2

        # 原地截断后游标越过 EOF：重置重读新内容，不卡死漏计
        line3 = '127.0.0.1 - - [28/Jul/2026 00:32:00] "GET /contact HTTP/1.1" 200 3\n'
        log.write_text(line3, encoding="utf-8")
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        assert store.summary()["demo"]["hits"] == 3
    finally:
        store.close()


def test_h9_missing_log_recreated_before_empty_commit_does_not_reset_cursor(
    tmp_path: Path,
) -> None:
    from local_webpage_access.pageviews import (
        PageviewStore,
        _ingest_builtin,
        _InstanceSource,
        _read_new_lines,
        builtin_cursor_key,
    )

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    logs = ws.app_logs("demo")
    logs.mkdir(parents=True, exist_ok=True)
    log = logs / "gateway.log"
    line1 = '127.0.0.1 - - [28/Jul/2026 00:30:00] "GET / HTTP/1.1" 200 1\n'
    line2 = '127.0.0.1 - - [28/Jul/2026 00:31:00] "GET /next HTTP/1.1" 200 1\n'
    log.write_text(line1, encoding="utf-8")
    store = PageviewStore.for_workspace(ws)
    try:
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        assert store.summary()["demo"]["hits"] == 1
        key = builtin_cursor_key("demo")
        log.unlink()
        batch = _read_new_lines(log, key, store)
        assert batch.lines == [] and batch.file_identity is None
        log.write_text(line1 + line2, encoding="utf-8")
        commit: dict[str, bool] = {}
        store.record_file_batch(
            {"demo": []},
            "builtin",
            key,
            batch.next_offset,
            last_ts=batch.cursor_meta,
            expected_offset=batch.expected_offset,
            expected_meta=batch.expected_meta,
            expected_file_identity=batch.file_identity,
            file_path=log,
            commit_result=commit,
        )
        assert commit["committed"] is True
        cursor = store.get_cursor_state(key)
        assert cursor[0] == len(line1.encode("utf-8"))
        assert cursor[3] is None
        _ingest_builtin(ws, _InstanceSource("demo", "builtin"), store)
        assert store.summary()["demo"]["hits"] == 2
    finally:
        store.close()


def _insert_plan(tx, plan_id: str, expires_at: str) -> None:
    tx.execute(
        "INSERT INTO agent_plans(plan_id, principal_id, workspace_id, intent, source_json, "
        "source_digest, policy_version, request_hash, created_at, expires_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            plan_id, "p", "ws", "update", "{}", "d", "v1", "h", "2020-01-01T00:00:00", expires_at,
        ),
    )


def _insert_op(
    tx,
    op_id: str,
    *,
    status: str,
    updated_at: str,
    plan_id: str | None = None,
) -> None:
    tx.execute(
        "INSERT INTO agent_operations(operation_id, principal_id, workspace_id, action, "
        "request_hash, idempotency_key, plan_id, status, created_at, updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            op_id, "p", "ws", "update", "rh", f"idem-{op_id}", plan_id, status,
            "2020-01-01T00:00:00", updated_at,
        ),
    )


def test_m23_nested_savepoint_and_cleanup_qualification(registry: Registry) -> None:
    with registry.txn() as tx:
        tx.execute("CREATE TABLE IF NOT EXISTS m23_nested(value TEXT)")
    # 内层异常被捕获后仅回滚内层，外层提交保留外层的写入
    with registry.txn() as outer:
        outer.execute("DELETE FROM m23_nested")
        outer.execute("INSERT INTO m23_nested VALUES ('outer')")
        with pytest.raises(RuntimeError, match="inner boom"):
            with registry.txn() as inner:
                inner.execute("INSERT INTO m23_nested VALUES ('inner')")
                raise RuntimeError("inner boom")
        # 异常后的同一外层事务仍可继续
        outer.execute("INSERT INTO m23_nested VALUES ('after')")
    rows = [r["value"] for r in registry._fetchall("SELECT value FROM m23_nested ORDER BY value")]
    assert rows == ["after", "outer"]
    # 内层成功但外层回滚：全部不落盘
    with pytest.raises(RuntimeError, match="outer boom"):
        with registry.txn() as outer:
            outer.execute("INSERT INTO m23_nested VALUES ('outer2')")
            with registry.txn() as inner:
                inner.execute("INSERT INTO m23_nested VALUES ('inner2')")
            raise RuntimeError("outer boom")
    rows = [r["value"] for r in registry._fetchall("SELECT value FROM m23_nested ORDER BY value")]
    assert rows == ["after", "outer"]

    # 清理：计划过期仍被活动操作引用必须保留；终态引用/无引用可删
    with registry.txn() as tx:
        _insert_plan(tx, "plan-free", "2020-01-01T00:00:00")
        _insert_plan(tx, "plan-active", "2020-01-01T00:00:00")
        _insert_plan(tx, "plan-term", "2020-01-01T00:00:00")
        _insert_plan(tx, "plan-future", "2099-01-01T00:00:00")
        _insert_op(tx, "op-active", status="running", updated_at="2099-01-01T00:00:00", plan_id="plan-active")
        _insert_op(tx, "op-term", status="failed", updated_at="2099-01-01T00:00:00", plan_id="plan-term")
    deleted = registry.delete_expired_agent_plans(now="2030-01-01T00:00:00")
    assert set(deleted) == {"plan-free", "plan-term"}
    async_free = registry.delete_expired_agent_plans(now="2030-01-01T00:00:00")
    assert async_free == []
    remaining = {
        r["plan_id"] for r in registry._fetchall("SELECT plan_id FROM agent_plans")
    }
    assert remaining == {"plan-active", "plan-future"}

    # 终态操作按更新时段条件清理且只返回实际删除数
    with registry.txn() as tx:
        _insert_op(tx, "op-old-terminal", status="succeeded", updated_at="2020-01-01T00:00:00")
        _insert_op(tx, "op-new-terminal", status="succeeded", updated_at="2099-01-01T00:00:00")
        _insert_op(tx, "op-old-active", status="running", updated_at="2020-01-01T00:00:00")
    swept = registry.sweep_terminal_agent_operations(before="2021-01-01T00:00:00")
    # 当前表中满足条件的：op-old-terminal（其余旧 active 不删、new 不删）
    assert swept >= 1
    ids = {r["operation_id"] for r in registry._fetchall("SELECT operation_id FROM agent_operations")}
    assert "op-old-terminal" not in ids
    assert {"op-new-terminal", "op-old-active", "op-active", "op-term"} <= ids
    assert registry.sweep_terminal_agent_operations(before="2021-01-01T00:00:00") == 0

    # DELETE 失败（触发器拒绝）不得误报删除成功，事务回滚保留计划
    with registry.txn() as tx:
        _insert_plan(tx, "plan-trigger", "2020-01-01T00:00:00")
        tx.execute(
            "CREATE TRIGGER IF NOT EXISTS m23_block_delete BEFORE DELETE ON agent_plans "
            "BEGIN SELECT RAISE(ABORT, 'blocked'); END"
        )
    from local_webpage_access.errors import RegistryError

    with pytest.raises((sqlite3.IntegrityError, RegistryError)):
        registry.delete_expired_agent_plans(now="2030-01-01T00:00:00")
    with registry.txn() as tx:
        tx.execute("DROP TRIGGER IF EXISTS m23_block_delete")
    assert registry._fetchall(
        "SELECT plan_id FROM agent_plans WHERE plan_id='plan-trigger'"
    )


def test_m37_import_activity_lock_timeout_parallel_nested_and_recovery(
    tmp_path: Path,
) -> None:
    from local_webpage_access.import_activity import import_activity_lock

    ws1 = Workspace(tmp_path / "ws one")
    ws2 = Workspace(tmp_path / "ws two")
    for ws in (ws1, ws2):
        ws.ensure_workspace_dirs()

    holder_entered = threading.Event()
    holder_release = threading.Event()

    def hold_ws1() -> None:
        with import_activity_lock(ws1, timeout=5):
            holder_entered.set()
            holder_release.wait(timeout=10)

    t = threading.Thread(target=hold_ws1)
    t.start()
    assert holder_entered.wait(timeout=5)
    try:
        # 不同工作区可并行
        t0 = time.monotonic()
        with import_activity_lock(ws2, timeout=1):
            assert time.monotonic() - t0 < 0.5
        # 同工作区线程等待按期超时（从进入函数起统一计时）
        t0 = time.monotonic()
        with pytest.raises(LwaError) as excinfo:
            with import_activity_lock(ws1, timeout=0.2):
                pass
        elapsed = time.monotonic() - t0
        assert excinfo.value.code == "IMPORT_BUSY"
        assert 0.1 <= elapsed < 1.0
    finally:
        holder_release.set()
        t.join(timeout=10)

    # 同线程嵌套可重入，跨工作区嵌套各自取得文件锁
    with import_activity_lock(ws1, timeout=1):
        with import_activity_lock(ws1, timeout=1):
            with import_activity_lock(ws2, timeout=1):
                # 另一线程仍不能进入 ws1
                err: dict[str, Any] = {}

                def contender() -> None:
                    try:
                        with import_activity_lock(ws1, timeout=0.15):
                            pass
                    except Exception as exc:  # noqa: BLE001
                        err["exc"] = exc

                tc = threading.Thread(target=contender)
                tc.start()
                tc.join(timeout=5)
                assert isinstance(err.get("exc"), LwaError)
                assert err["exc"].code == "IMPORT_BUSY"
    # 异常后释放并可重新获取
    with pytest.raises(ValueError, match="boom"):
        with import_activity_lock(ws1, timeout=0.5):
            raise ValueError("boom")
    with import_activity_lock(ws1, timeout=0.5):
        pass


# ---- 独立复核专项反例（M11/M12/M15/M6/M13/M16/M17） -------------------------


def _seed_visibility_manifest(registry: Registry, iid: str) -> None:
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

    manifest = InstanceManifest(
        id=iid,
        name=iid,
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    registry.upsert_from_manifest(manifest)


def _prepare_visibility_instance(
    registry: Registry, iid: str, *, default_private: list[str] | None = None
) -> dict[str, Any]:
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        get_instance_state,
        source_identity_for,
    )

    _seed_visibility_manifest(registry, iid)
    ensure_instance_identity(
        registry,
        iid,
        source_identity=source_identity_for("zip", path=f"/tmp/{iid}.zip"),
        default_private=list(default_private if default_private is not None else ["lan"]),
    )
    state = get_instance_state(registry, iid)
    assert state is not None
    return state


def test_m11_stale_preview_rejected_after_authorization_config_drift(
    registry: Registry, config: Config
) -> None:
    from local_webpage_access.visibility_policy import (
        InstanceVisibilityPolicy,
        VisibilityBlockedError,
    )
    from local_webpage_access.visibility_service import apply_policy_change, preview_instance_policy
    from local_webpage_access.visibility_store import get_instance_state, get_operation
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    _prepare_visibility_instance(registry, "m11", default_private=["lan"])
    gateway = FakeVisibilityGateway()
    target = InstanceVisibilityPolicy(private=["lan", "tailscale"])
    preview = preview_instance_policy(
        registry, "m11", target, config=config, gateway=gateway
    )
    assert preview["blocked"] is False
    changed_config = config.model_copy(update={"managerTlsPort": 27999})

    # M11：授权配置漂移后旧预览摘要必须被拒绝，且不得落操作记录/调用网关。
    with pytest.raises(VisibilityBlockedError) as excinfo:
        apply_policy_change(
            registry,
            "m11",
            target,
            gateway=gateway,
            config=changed_config,
            preview_digest=preview["confirmation_digest"],
            expected_revision=preview["policy_revision"],
            operation_id="op-m11-stale",
        )
    assert getattr(excinfo.value, "code", "") == "stale_preview"
    assert gateway.applied == []
    assert get_operation(registry, "op-m11-stale") is None
    assert get_instance_state(registry, "m11")["private_scope"] == ["lan"]


def test_m12_private_retraction_and_block_reuse_cannot_release(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    from local_webpage_access.visibility_apply import state_path
    from local_webpage_access.visibility_policy import (
        InstanceVisibilityPolicy,
        VisibilityBlockedError,
    )
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_store import (
        begin_private_retraction,
        get_instance_state,
        list_grants,
        set_instance_policy,
    )
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    _prepare_visibility_instance(registry, "m12", default_private=["lan"])
    # 真实 store 链路进入私网撤回阶段：grant=revoking + stage=retracting。
    begin_private_retraction(registry, "m12", ["lan"])
    target = InstanceVisibilityPolicy(private=["lan"])

    preview = preview_instance_policy(
        registry,
        "m12",
        target,
        config=config,
        gateway=FakeVisibilityGateway(),
    )
    assert preview["blocked"] is True
    assert any("撤回" in reason for reason in preview["blocked_reasons"])

    with pytest.raises(VisibilityBlockedError, match="撤回"):
        set_instance_policy(registry, "m12", target)
    grants = list_grants(registry, instance_id="m12")
    assert any(g["scope"] == "lan" and g["status"] == "revoking" for g in grants)
    state = get_instance_state(registry, "m12")
    assert state["operation_stage"] == "retracting"
    assert state["private_scope"] == ["lan"]

    # block_reuse 状态同样在预览与 set_instance_policy 双重阻断（独立实例避免
    # 被上一实例的 revoking 条件先行掩盖）。
    _prepare_visibility_instance(registry, "m12b", default_private=["lan"])
    state_path(workspace).parent.mkdir(parents=True, exist_ok=True)
    state_path(workspace).write_text(
        json.dumps({"status": "unknown", "stage": "rollback_failed", "block_reuse": True}),
        encoding="utf-8",
    )
    blocked_preview = preview_instance_policy(registry, "m12b", target, config=config)
    assert blocked_preview["blocked"] is True
    assert any("block_reuse" in reason for reason in blocked_preview["blocked_reasons"])
    with pytest.raises(VisibilityBlockedError, match="block_reuse"):
        set_instance_policy(registry, "m12b", target, workspace=workspace)
    assert get_instance_state(registry, "m12b")["private_scope"] == ["lan"]


def test_m13_expected_route_version_and_callback_terminal_conflicts(
    registry: Registry,
) -> None:
    from local_webpage_access.visibility_policy import VisibilityConflictError
    from local_webpage_access.visibility_service import complete_visibility_callback
    from local_webpage_access.visibility_store import create_operation, get_operation

    state = _prepare_visibility_instance(registry, "m13", default_private=["lan"])
    revision = int(state["policy_revision"])
    route_version = int(state["route_version"])
    create_operation(
        registry,
        operation_id="op-m13",
        kind="visibility.publish",
        payload={"instance": "m13"},
        instance_id="m13",
        instance_identity=state["identity"],
        expected_revision=revision,
        expected_route_version=route_version,
    )
    created = get_operation(registry, "op-m13")
    assert created is not None
    assert created["expected_route_version"] == route_version

    done = complete_visibility_callback(
        registry,
        "op-m13",
        expected_revision=revision,
        expected_route_version=route_version,
        verified=True,
        result={"route": "verified", "marker": "m13"},
    )
    assert done["status"] == "succeeded"
    before = get_operation(registry, "op-m13")
    assert before is not None

    # M13：终态操作收到错版本/错核实声明只冲突，不改写已持久化的结果。
    with pytest.raises(VisibilityConflictError):
        complete_visibility_callback(
            registry,
            "op-m13",
            expected_revision=revision + 1,
            expected_route_version=route_version,
            verified=True,
            result={"route": "tampered"},
        )
    with pytest.raises(VisibilityConflictError):
        complete_visibility_callback(
            registry,
            "op-m13",
            expected_revision=revision,
            expected_route_version=route_version,
            verified=False,
            result={"route": "tampered"},
        )
    with pytest.raises(VisibilityConflictError):
        complete_visibility_callback(
            registry,
            "op-m13",
            expected_revision=revision,
            expected_route_version=route_version + 1,
            verified=True,
            result={"route": "tampered"},
        )
    after = get_operation(registry, "op-m13")
    assert after is not None
    assert after["status"] == "succeeded"
    assert after["result"] == before["result"]
    assert after["expected_route_version"] == route_version

    # 在途操作遇到乱序/错版本回调不得被终结为 rejected，随后合法回调可成功。
    create_operation(
        registry,
        operation_id="op-m13-pending",
        kind="visibility.publish",
        payload={"instance": "m13", "round": 2},
        instance_id="m13",
        instance_identity=state["identity"],
        expected_revision=revision,
        expected_route_version=route_version,
    )
    for kwargs in (
        {"expected_revision": revision + 1, "expected_route_version": route_version},
        {"expected_revision": revision, "expected_route_version": route_version + 1},
    ):
        with pytest.raises(VisibilityConflictError):
            complete_visibility_callback(
                registry,
                "op-m13-pending",
                verified=True,
                result={"route": "stale"},
                **kwargs,
            )
        pending = get_operation(registry, "op-m13-pending")
        assert pending is not None and pending["status"] == "pending"
    finished = complete_visibility_callback(
        registry,
        "op-m13-pending",
        expected_revision=revision,
        expected_route_version=route_version,
        verified=True,
        result={"route": "verified"},
    )
    assert finished["status"] == "succeeded"


def test_m15_certificate_trust_and_route_backend_probe_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import http.server
    import threading

    from local_webpage_access import static_gateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    ws = Workspace(tmp_path / "ws-m15")
    ws.ensure_workspace_dirs()
    gateway = StaticVisibilityGateway(ws, Config())

    # 根证书路径解析异常/缺失/损坏都必须 fail-closed，不得跳过信任校验。
    def _boom(_ws: Any) -> Path:
        raise RuntimeError("root path boom")

    monkeypatch.setattr(static_gateway, "caddy_root_cert_path", _boom)
    broken = gateway._probe_tls_certificate("127.0.0.1", 1, timeout=0.2, workspace=ws)
    assert broken["ok"] is False
    assert broken["trust"]["checked"] is True and broken["trust"]["ok"] is False
    assert "根证书" in broken["reason"]
    missing = gateway._probe_tls_certificate(
        "127.0.0.1", 1, timeout=0.2, workspace=ws, root_cert_path=tmp_path / "missing.pem"
    )
    assert missing["ok"] is False
    assert missing["trust"]["checked"] is True and missing["trust"]["ok"] is False
    assert "不存在" in missing["reason"]
    bad_cert = tmp_path / "bad-root.pem"
    bad_cert.write_text("not a certificate", encoding="utf-8")
    invalid = gateway._probe_tls_certificate(
        "127.0.0.1", 1, timeout=0.2, workspace=ws, root_cert_path=bad_cert
    )
    assert invalid["ok"] is False and invalid["trust"]["ok"] is False
    assert "无法加载" in invalid["reason"]

    # 路由标记与后端可用性分项：502 缺标记/重复头不得被停机豁免伪判成功。
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/502-ok":
                self.send_response(502)
                self.send_header("X-LWA-Route-Marker", "marker")
                self.end_headers()
            elif self.path == "/502-missing":
                self.send_response(502)
                self.end_headers()
            elif self.path == "/502-dup":
                self.send_response(502)
                self.send_header("X-LWA-Route-Marker", "marker")
                self.send_header("X-LWA-Route-Marker", "marker")
                self.end_headers()
            else:
                self.send_response(200)
                self.send_header("X-LWA-Route-Marker", "marker")
                self.end_headers()
                self.wfile.write(b"ok")

        def log_message(self, *_args: Any) -> None:
            return

    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_port = int(sock.getsockname()[1])

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = int(server.server_address[1])

        def _probe(path: str, *, headers: dict[str, str], allow_stopped: bool = True) -> dict:
            probe = {
                "url": f"http://127.0.0.1:{port}{path}",
                "expected_status": 200,
                "expected_headers": headers,
                "allow_stopped_backend": allow_stopped,
                "backend_upstream_host": "127.0.0.1",
                "backend_upstream_port": dead_port,
            }
            ok = gateway._run_target_probe(probe)
            probe["returnedOk"] = ok
            return probe

        exempted = _probe("/502-ok", headers={"X-LWA-Route-Marker": "marker"})
        assert exempted["returnedOk"] is True
        assert exempted["routeMatched"] is True and exempted["routeVerified"] is True
        assert exempted["backendAvailable"] is False
        assert exempted["backendVerified"] is False
        assert exempted["probeResult"]["reason"] == "backend_stopped_exempted"

        missing_marker = _probe("/502-missing", headers={"X-LWA-Route-Marker": "marker"})
        assert missing_marker["returnedOk"] is False
        assert missing_marker["routeVerified"] is False
        assert missing_marker["probeResult"]["reason"] == "route_marker_mismatch"

        duplicate = _probe("/502-dup", headers={"X-LWA-Route-Marker": "marker"})
        assert duplicate["returnedOk"] is False
        assert duplicate["routeMatched"] is False
        assert duplicate["routeVerified"] is False

        success = _probe("/200-ok", headers={"X-LWA-Route-Marker": "marker"}, allow_stopped=False)
        assert success["returnedOk"] is True
        assert success["routeVerified"] is True
        assert success["backendAvailable"] is True and success["backendVerified"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_m15_manager_app_consumes_management_certificates_and_observation() -> None:
    root = Path(__file__).resolve().parents[2]
    app_js = (root / "src/local_webpage_access/manager_static/app.js").read_text(encoding="utf-8")
    assert "visibilityCertificates" in app_js
    assert "visibilityCertificateText" in app_js
    assert "data-management-certificate-list" in app_js
    assert '["observationMessage", "观测说明"]' in app_js


def test_m6_update_zip_identity_fail_closed_and_git_source_revalidation(
    mgr_env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import git_source
    from local_webpage_access.agent.contracts import GitSource
    from local_webpage_access.agent.service import AgentService, AgentServiceError
    from local_webpage_access.errors import GitSourceError, ZipImportError
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import InstanceManifest

    ws, cfg, reg, _app, _token, iid = mgr_env
    manifest_path = ws.app_manifest_path(iid)
    before = InstanceManifest.load(manifest_path)
    zip2 = _make_static_zip(ws.inbox / "m6-update.zip", "<h1>v2</h1>")
    importer = Importer(ws, cfg, reg)
    for bad_identity in ("wrong-created-identity", ""):
        with pytest.raises(ZipImportError) as excinfo:
            importer.update_zip(
                zip2, iid, restart=False, expected_identity=bad_identity
            )
        assert excinfo.value.code == "revision_conflict"
        unchanged = InstanceManifest.load(manifest_path)
        assert unchanged.createdAt == before.createdAt
        assert unchanged.sourceZipHash == before.sourceZipHash
    updated = importer.update_zip(
        zip2, iid, restart=False, expected_identity=str(before.createdAt)
    )
    assert updated.skipped is False
    assert InstanceManifest.load(manifest_path).createdAt == before.createdAt

    svc = object.__new__(AgentService)
    svc.config = Config()
    svc.current_instance_identity = lambda _iid: None  # type: ignore[method-assign]
    missing_created = SimpleNamespace(
        intent="update",
        targetInstanceId="demo",
        targetInstanceCreatedAt="",
        planId="plan-m6-a",
    )
    with pytest.raises(AgentServiceError) as excinfo:
        svc.assert_plan_target_identity(missing_created)
    assert excinfo.value.code == "revision_conflict"
    stale_created = SimpleNamespace(
        intent="update",
        targetInstanceId="demo",
        targetInstanceCreatedAt="2027-01-01T00:00:00Z",
        planId="plan-m6-b",
    )
    with pytest.raises(AgentServiceError) as excinfo:
        svc.assert_plan_target_identity(stale_created)
    assert excinfo.value.code == "revision_conflict"
    svc.current_instance_identity = lambda _iid: "2027-01-01T00:00:00Z"  # type: ignore[method-assign]
    svc.assert_plan_target_identity(stale_created)

    valid_git_plan = SimpleNamespace(
        planId="plan-m6-git",
        source=GitSource(type="git", url="https://github.com/owner/repo", ref="main"),
    )
    svc.assert_plan_source_authorized(valid_git_plan)
    bad_host_plan = SimpleNamespace(
        planId="plan-m6-git-bad",
        source=GitSource(type="git", url="https://evil.example/owner/repo.git"),
    )
    with pytest.raises(AgentServiceError) as excinfo:
        svc.assert_plan_source_authorized(bad_host_plan)
    assert excinfo.value.code == "source_not_allowed"

    def _revoked(_url: str, **_kwargs: Any) -> Any:
        raise GitSourceError("GitHub 源已撤权", code="GIT_SOURCE_ERROR")

    monkeypatch.setattr(git_source, "parse_github_url", _revoked)
    with pytest.raises(AgentServiceError) as excinfo:
        svc.assert_plan_source_authorized(valid_git_plan)
    assert excinfo.value.code == "source_not_allowed"


def test_m16_preview_grant_one_shot_failure_replay_and_concurrency(
    workspace: Workspace, registry: Registry, config: Config
) -> None:
    from local_webpage_access import visibility_agent as va
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from tests.scripts._fixtures_visibility import FakeVisibilityGateway

    _prepare_visibility_instance(registry, "m16a", default_private=["lan"])
    _prepare_visibility_instance(registry, "m16b", default_private=["lan"])
    trusted = va.ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        request_source="127.0.0.1",
        loopback=True,
    )

    # 空 request_digest 拒绝签发；禁止覆盖 consumed / 复活已消费摘要。
    with pytest.raises(va.AgentVisibilityConfirmationError) as excinfo:
        va._register_preview_grant(
            str(workspace.root),
            "digest-empty-request",
            workspace=workspace,
            action="set-private",
            target="m16a",
            request_digest="",
        )
    assert excinfo.value.code == "stale_preview"

    # 写阶段异常后不得退回 issued：同一摘要重放必须被 stale_preview 拒绝。
    failed_preview = va.agent_visibility_preview(
        workspace,
        config,
        registry,
        action="set-private",
        instance_id="m16b",
        private=["lan", "tailscale"],
        gateway=FakeVisibilityGateway(),
    )
    failed_digest = failed_preview["preview"]["confirmation_digest"]
    with pytest.raises((VisibilityBlockedError, RuntimeError, va.AgentVisibilityConfirmationError)):
        va.agent_visibility_apply(
            workspace,
            config,
            registry,
            action="set-private",
            instance_id="m16b",
            private=["lan", "tailscale"],
            confirmation=trusted,
            confirmed=True,
            preview_digest=failed_digest,
            gateway=FakeVisibilityGateway(fail=True),
            operation_id="op-m16-fail",
        )
    with pytest.raises(va.AgentVisibilityConfirmationError) as excinfo:
        va.agent_visibility_apply(
            workspace,
            config,
            registry,
            action="set-private",
            instance_id="m16b",
            private=["lan", "tailscale"],
            confirmation=trusted,
            confirmed=True,
            preview_digest=failed_digest,
            gateway=FakeVisibilityGateway(),
            operation_id="op-m16-fail-replay",
        )
    assert excinfo.value.code == "stale_preview"
    store_path = va._preview_store_path(workspace)
    assert store_path is not None
    conn = sqlite3.connect(str(store_path))
    try:
        row = conn.execute(
            "SELECT status FROM preview_grants WHERE digest = ?", (failed_digest,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] == "consumed"

    # 并发应用由跨线程/跨进程锁串行化，仅一个请求可进入写入并消费摘要。
    entered = threading.Event()
    release = threading.Event()

    class _SlowGateway(FakeVisibilityGateway):
        def apply_visibility(self, plan: dict) -> dict:
            entered.set()
            assert release.wait(timeout=10)
            return super().apply_visibility(plan)

    slow_gateway = _SlowGateway()
    concurrent_preview = va.agent_visibility_preview(
        workspace,
        config,
        registry,
        action="set-private",
        instance_id="m16a",
        private=["lan", "tailscale"],
        gateway=slow_gateway,
    )
    concurrent_digest = concurrent_preview["preview"]["confirmation_digest"]
    results: list[Any] = []
    errors: list[BaseException] = []

    def _apply(op_id: str) -> None:
        try:
            results.append(
                va.agent_visibility_apply(
                    workspace,
                    config,
                    registry,
                    action="set-private",
                    instance_id="m16a",
                    private=["lan", "tailscale"],
                    confirmation=trusted,
                    confirmed=True,
                    preview_digest=concurrent_digest,
                    gateway=slow_gateway,
                    operation_id=op_id,
                )
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_apply, args=("op-m16-first",))
    t2 = threading.Thread(target=_apply, args=("op-m16-second",))
    t1.start()
    assert entered.wait(timeout=5)
    t2.start()
    t2.join(timeout=5)
    assert len(errors) == 1
    assert getattr(errors[0], "code", "") == "stale_preview"
    release.set()
    t1.join(timeout=10)
    assert len(results) == 1
    assert len(slow_gateway.applied) == 1

    # 已消费摘要再次登记不得复活为 issued，二次领取仍被拒。
    re_registered = va._register_preview_grant(
        str(workspace.root),
        concurrent_digest,
        workspace=workspace,
        action="set-private",
        target="m16a",
        request_digest="ignored-for-consumed",
    )
    assert re_registered is not None
    conn = sqlite3.connect(str(store_path))
    try:
        row = conn.execute(
            "SELECT status FROM preview_grants WHERE digest = ?", (concurrent_digest,)
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row[0] == "consumed"
    with pytest.raises(va.AgentVisibilityConfirmationError) as excinfo:
        va._claim_preview_grant(
            str(workspace.root),
            concurrent_digest,
            workspace=workspace,
            action="set-private",
            target="m16a",
            request_digest="ignored-for-consumed",
            operation_id="op-m16-revive",
        )
    assert excinfo.value.code == "stale_preview"


def test_m17_process_identity_and_migration_window_permissions(
    workspace: Workspace, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import stat
    import sys

    from local_webpage_access import visibility_runtime as runtime
    from local_webpage_access.visibility_policy import VisibilityBlockedError

    identity = runtime._process_start_identity(os.getpid())
    assert identity is not None and identity
    assert runtime._process_start_identity(os.getpid()) == identity
    if sys.platform == "darwin":
        # macOS libproc 启动时间（秒 + 微秒），避免 ps 秒级/locale 抖动。
        assert identity.startswith("darwin-proc:")
        sec, usec = identity.split(":")[1:]
        assert int(sec) > 1_000_000_000 and 0 <= int(usec) < 1_000_000

    window_path = runtime._migration_window_path(workspace)
    assert runtime.migration_start_allowed(workspace) is False
    with runtime.migration_start_window(workspace):
        assert window_path.is_file()
        assert stat.S_IMODE(window_path.stat().st_mode) == 0o600
        assert runtime.migration_start_allowed(workspace) is True
        payload = json.loads(window_path.read_text(encoding="utf-8"))
        assert payload["ownerStartIdentity"] == identity
    assert not window_path.exists()
    assert runtime.migration_start_allowed(workspace) is False

    # 窗口路径被替换为符号链接时必须拒绝创建，且不覆盖/删除链接目标。
    target = tmp_path / "symlink-target.json"
    target.write_text('{"keep": true}', encoding="utf-8")
    window_path.parent.mkdir(parents=True, exist_ok=True)
    window_path.symlink_to(target)
    try:
        assert runtime.migration_start_allowed(workspace) is False
        with pytest.raises(VisibilityBlockedError, match="符号链接"):
            with runtime.migration_start_window(workspace):
                pass
        assert target.read_text(encoding="utf-8") == '{"keep": true}'
    finally:
        if window_path.is_symlink():
            window_path.unlink()

    # Linux boot_id 缺失或为空时 fail-closed 返回 None，不得降级到 starttime。
    class _FakeProcPath:
        def __init__(self, raw: Any) -> None:
            self._raw = str(raw)

        def is_dir(self) -> bool:
            return self._raw == "/proc"

        def read_text(self, **_kwargs: Any) -> str:
            if self._raw == "/proc/sys/kernel/random/boot_id":
                raise FileNotFoundError("boot_id unavailable")
            if self._raw.endswith("/stat"):
                return "123 (python) " + " ".join(["S"] + ["1"] * 30)
            raise OSError("unexpected path")

    monkeypatch.setattr(runtime, "_darwin_proc_start_identity", lambda _pid: None)
    monkeypatch.setattr(runtime, "Path", _FakeProcPath)
    assert runtime._process_start_identity(os.getpid()) is None

    class _FakeProcPathWithBootId(_FakeProcPath):
        def read_text(self, **_kwargs: Any) -> str:
            if self._raw == "/proc/sys/kernel/random/boot_id":
                return "boot-id-m17\n"
            return super().read_text(**_kwargs)

    monkeypatch.setattr(runtime, "Path", _FakeProcPathWithBootId)
    linux_identity = runtime._process_start_identity(os.getpid())
    assert linux_identity is not None and linux_identity.startswith("linux-proc:boot-id-m17:")
