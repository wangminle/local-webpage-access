"""私网 HTTP 分享二次核查缺陷回归（网关状态、残留清理、Agent、地址标签）。"""

from __future__ import annotations

from pathlib import Path

import pytest

from local_webpage_access.gateway_service import GatewayState, read_state, write_state
from local_webpage_access.service_failures import clear_start_failures
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
from local_webpage_access.visibility_routes import (
    compile_workspace_routes_from_state,
    write_route_manifest,
)
from local_webpage_access.visibility_service import preview_instance_policy
from local_webpage_access.visibility_status import (
    collect_visibility_snapshot,
    format_visibility_snapshot_text,
)
from local_webpage_access.visibility_store import set_instance_policy
from tests.scripts.test_visibility_http_share_p04_p05 import _alias_ws


@pytest.mark.parametrize(
    ("fields", "running", "expected"),
    [
        (
            {"recovery_attempts": 3, "recovery_stopped_reason": "config_invalid: x",
             "last_failure_category": "config_invalid"},
            False,
            "unavailable",
        ),
        ({"last_failure_category": "tls_error"}, False, "unavailable"),
        (
            {"recovery_attempts": 1, "recovery_next_retry_at": "2026-12-28T18:00:00+08:00",
             "last_failure_category": "process_exit"},
            False,
            "recovering",
        ),
        ({}, False, "not_running"),
    ],
)
def test_gateway_state_reflects_stopped_and_failed_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    fields: dict, running: bool, expected: str,
) -> None:
    import local_webpage_access.visibility_runtime as runtime

    monkeypatch.setattr(runtime, "caddy_available", lambda: True)
    ws, reg, cfg, _evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        write_state(ws, GatewayState(enabled=True, port=17843, admin_port=2019, **fields))
        snap = collect_visibility_snapshot(ws, config=cfg, registry=reg, gateway_running=running)
        assert snap["gateway"]["state"] == expected, snap["gateway"]
    finally:
        reg.close()


def test_clearing_failures_also_clears_recovery_observation() -> None:
    state = GatewayState(
        enabled=False, port=17843, admin_port=2019, recovery_attempts=5,
        recovery_next_retry_at="2026-12-28T18:00:00+08:00", recovery_stopped_reason="x",
    )
    clear_start_failures(state)
    assert (state.recovery_attempts, state.recovery_next_retry_at, state.recovery_stopped_reason) == (
        0, None, None,
    )


def test_residual_http_share_is_listed_and_needs_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        set_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])
        )
        write_route_manifest(
            ws, compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        )
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
        preview = preview_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan"]), config=cfg,
            gateway=type("G", (), {"ws": ws})(),
        )
        residual = [item for item in preview["removed"] if item.get("residual")]
        assert residual and residual[0]["scope"] == "lan", preview["removed"]
        assert residual[0]["protocol"] == "http"
        assert preview["changed"] is True
        assert preview["requires_confirmation"] is True
        assert any("实际路由与已保存授权不一致" in item for item in preview["repair_actions"])
    finally:
        reg.close()


@pytest.mark.parametrize(
    ("url", "label"),
    [
        ("http://192.168.1.20:8080/a/", "HTTP 主地址（明文） lan"),
        ("https://192.168.1.20:8443/a/", "HTTPS 主地址 lan"),
    ],
)
def test_snapshot_text_labels_primary_address_by_real_scheme(url: str, label: str) -> None:
    text = format_visibility_snapshot_text(
        {
            "model": "visibility-v1",
            "management": {},
            "applicationDefault": {},
            "instances": {"a": {"recommendedUrls": [{"kind": "private-lan", "url": url}]}},
        }
    )
    assert f"可用地址（{label}）：{url}" in text


def test_supervisor_survives_non_lifecycle_start_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路由冲突等异常走有界重试并记录原因，不得让监管进程崩溃。"""
    import local_webpage_access.gateway_service as gs
    from local_webpage_access.config import Config
    from local_webpage_access.paths import Workspace
    from local_webpage_access.visibility_routes import RouteConflictError

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    write_state(ws, GatewayState(enabled=True, port=17843, admin_port=2019))
    calls: list[int] = []

    def conflict(*_args, **_kwargs):
        calls.append(1)
        raise RouteConflictError("多个网卡/地址同时匹配已授权 LAN")

    monkeypatch.setattr(gs, "start_gateway", conflict)
    monkeypatch.setattr(gs, "_load_recovery_config", lambda _ws, current: current)
    code = gs.run_gateway_foreground(
        ws, Config(staticGateway="caddy"), poll_interval=0.001,
        max_recovery_attempts=2, recovery_backoff=0.0, recovery_max_backoff=0.0,
    )
    state = read_state(ws)
    assert code == 1 and len(calls) == 2
    assert state is not None and state.enabled is True
    assert "多个网卡" in (state.recovery_stopped_reason or "")
    assert state.last_start_error is not None


def test_http_share_preview_is_strictly_readonly_for_dedicated_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """只读预览绑定根路径候选专口，但不得写入 ports/workspace_meta/两级保留账本。"""
    import sqlite3

    import local_webpage_access.lan_network as ln
    import local_webpage_access.visibility_routes as vr
    from local_webpage_access.config import load_config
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
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_routes import _load_private_gateway_ports
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_store import ensure_instance_identity, host_ledger_path

    ws = Workspace(tmp_path / "ws")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    ws.config_path.write_text(
        ws.config_path.read_text(encoding="utf-8").replace(
            "visibility:\n", 'visibility:\n  lanNetworks: ["192.168.1.0/24"]\n'
        ),
        encoding="utf-8",
    )
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        pub = ws.app_public("rootapp")
        pub.mkdir(parents=True, exist_ok=True)
        (pub / "index.html").write_text("ok", encoding="utf-8")
        m = InstanceManifest(
            id="rootapp",
            name="rootapp",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=18510, routeMode="port", routeHost=""),
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        m.save(ws.app_manifest_path("rootapp"))
        reg.upsert_from_manifest(m)
        reg.allocate_port("rootapp", 18510)
        ensure_instance_identity(reg, "rootapp", default_private=["lan"])
        gw = StaticGateway(ws, cfg)

        cand = ln.LanCandidate(
            address="192.168.1.20",
            interface="en0",
            medium="wired",
            trusted=True,
            prefixlen=24,
        )
        busy_ports: set[int] = set()
        monkeypatch.setattr(ln, "lan_candidates", lambda *_a, **_k: [cand])
        monkeypatch.setattr(
            vr, "_private_gateway_port_in_use", lambda port, _host: port in busy_ports
        )

        ports_before = set(reg.allocated_ports())
        meta_before = dict(_load_private_gateway_ports(reg))
        res_before = reg._fetchall("SELECT port, state FROM visibility_reservations")

        pv1 = preview_instance_policy(
            reg,
            "rootapp",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
            config=cfg,
            gateway=gw,
        )
        # 预览必须产出具体候选端口，同时对本地与主机账本零写入。
        share_added = [item for item in pv1["added"] if item.get("kind") == "http_share"]
        assert share_added and share_added[0]["routes"]
        first_port = int(share_added[0]["routes"][0]["listen_port"])
        assert set(reg.allocated_ports()) == ports_before
        assert dict(_load_private_gateway_ports(reg)) == meta_before
        assert reg._fetchall("SELECT port, state FROM visibility_reservations") == res_before
        hpath = host_ledger_path()
        if hpath.is_file():
            conn = sqlite3.connect(str(hpath))
            try:
                assert conn.execute(
                    "SELECT port FROM host_visibility_reservations WHERE state = 'reserved'"
                ).fetchall() == []
            finally:
                conn.close()

        # 首个候选端口被占后再次预览：候选端口漂移且确认摘要同步变化，仍零写入。
        busy_ports.add(first_port)
        pv2 = preview_instance_policy(
            reg,
            "rootapp",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
            config=cfg,
            gateway=gw,
        )
        second_port = int(
            [item for item in pv2["added"] if item.get("kind") == "http_share"][0]["routes"][0][
                "listen_port"
            ]
        )
        assert second_port != first_port
        assert pv2["confirmation_digest"] != pv1["confirmation_digest"]
        assert set(reg.allocated_ports()) == ports_before
    finally:
        reg.close()


def test_plain_lan_narrowing_residual_without_http_share_triggers_repair(
    tmp_path: Path,
) -> None:
    """未开启 HTTP 分享的普通 LAN 实例，策略收窄为 /32 而清单残留 /24 必须触发修复。"""
    from local_webpage_access.config import load_config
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
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan, write_route_manifest
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_store import ensure_instance_identity, set_instance_policy

    ws = Workspace(tmp_path / "ws")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    cfg = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        pub = ws.app_public("demo")
        pub.mkdir(parents=True, exist_ok=True)
        (pub / "index.html").write_text("ok", encoding="utf-8")
        m = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=18520, routeMode="name", routeHost="demo"),
            desiredState=DesiredState.RUNNING,
            status=Status.RUNNING,
        )
        m.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(m)
        ensure_instance_identity(reg, "demo", default_private=["lan"])
        state = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], lanNetworks=["192.168.1.20/32"], httpShareScopes=[]
            ),
        )
        stale_route = RouteEntry(
            entry_id="lan-https",
            scope="private",
            access_mode="lan",
            address_family="ipv4",
            listen_host="192.168.1.20",
            listen_port=17843,
            protocol="https",
            tls="internal",
            serve="proxy",
            upstream_host="127.0.0.1",
            upstream_port=18520,
            instance_id="demo",
            instance_identity=state["identity"],
            aliases=("demo",),
            allowed_sources=("192.168.1.0/24",),
            policy_revision=state["policy_revision"],
            route_version=state["route_version"],
            workspace_id=state["workspace_id"],
        )
        write_route_manifest(ws, RoutePlan(workspace_id=state["workspace_id"], routes=(stale_route,)))
        pv = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], lanNetworks=["192.168.1.20/32"], httpShareScopes=[]
            ),
            config=cfg,
            gateway=StaticGateway(ws, cfg),
        )
        assert pv["effectiveMismatch"] is True
        assert pv["changed"] is True
        assert pv["repair_actions"]
    finally:
        reg.close()


def test_migration_rollback_keeps_stricter_lan_networks_in_both_directions(
    tmp_path: Path,
) -> None:
    """回滚既保留迁移期间收窄（/24->/32），也不保留迁移期间放宽（/32->/24 或删覆盖）。"""
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.paths import Workspace
    from local_webpage_access.port_migration import _capture_live_auth_state, _preserve_live_revocations
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_store import (
        ensure_instance_identity,
        get_instance_state,
        set_instance_policy,
    )

    # 1) 快照是严格 /32，迁移期间被误放宽为 /24 -> 回滚保留快照 /32，且修订号不倒退
    ws = Workspace(tmp_path / "ws")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        ensure_instance_identity(reg, "demo", default_private=["lan"])
        snap_state = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], lanNetworks=["192.168.1.20/32"]),
        )
        # 模拟迁移期间放宽为 /24（修订号更高）
        live_state = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], lanNetworks=["192.168.1.0/24"]),
        )
        assert live_state["policy_revision"] > snap_state["policy_revision"]
    finally:
        reg.close()

    live = _capture_live_auth_state(ws)
    # 模拟恢复快照（回写 /32 与旧修订）
    reg = Registry(ws.db_path)
    reg.open()
    try:
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_identities SET policy_revision = ? WHERE instance_id = 'demo'",
                (snap_state["policy_revision"],),
            )
            from local_webpage_access.visibility_store import _lan_networks_meta_key

            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (_lan_networks_meta_key(snap_state["identity"]), '["192.168.1.20/32"]'),
            )
    finally:
        reg.close()

    _preserve_live_revocations(ws, live)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        after = get_instance_state(reg, "demo")
        assert after is not None
        assert after["lan_networks"] == ["192.168.1.20/32"]
        assert after["policy_revision"] >= live_state["policy_revision"]
    finally:
        reg.close()


@pytest.mark.parametrize("live_extra", [[], ["192.168.2.0/24"]])
def test_rollback_lan_sources_keep_only_common_networks_and_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, live_extra: list[str]
) -> None:
    """BUG-1584：同时收窄和新增来源时不能恢复双方任一侧的额外访问权。"""
    from local_webpage_access.port_migration import _capture_live_auth_state, _preserve_live_revocations
    from local_webpage_access.visibility_store import get_instance_state

    import sqlite3
    from contextlib import closing

    ws, reg, _, _ = _alias_ws(tmp_path, monkeypatch)
    try:
        target = dict(private=["lan"], httpShareScopes=["lan"])
        set_instance_policy(reg, "demo", {**target, "lanNetworks": ["192.168.1.0/24"]})
        snapshot = tmp_path / "snapshot.db"
        with closing(sqlite3.connect(snapshot)) as backup:
            reg.conn.backup(backup)
            live = set_instance_policy(
                reg, "demo", {**target, "lanNetworks": ["192.168.1.20/32", *live_extra]}
            )
            captured = _capture_live_auth_state(ws)
            backup.backup(reg.conn)
        _preserve_live_revocations(ws, captured)
        final = get_instance_state(reg, "demo")
        assert final["lan_networks"] == ["192.168.1.20/32"]
        assert final["policy_revision"] >= live["policy_revision"]
        assert final["route_version"] >= live["route_version"]
    finally:
        reg.close()


def test_confirmed_share_port_cannot_change_during_gateway_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1586：持锁重算通过后、实际登记前被其他程序抢占也不能换号发布。"""
    from local_webpage_access import lan_network, visibility_routes, visibility_service
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_policy import VisibilityPolicyError

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch, alias=False)
    monkeypatch.setattr(lan_network, "lan_candidates", lambda: evidence)
    gw = StaticVisibilityGateway(ws, cfg)
    try:
        primary = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        write_route_manifest(ws, primary)
        target = InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])
        pv = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gw)
        candidate = pv["http_share_candidates"][0]["listen_port"]
        original = gw._build_plan
        initial = set(reg.allocated_ports())
        published = []

        def race(plan):
            monkeypatch.setattr(visibility_routes, "is_port_in_use", lambda p, **kw: p == candidate)
            return original(plan)

        def record(plan, **kwargs):
            published.append(plan)
            return {"ok": True, "verified": True}

        monkeypatch.setattr(gw, "_build_plan", race)
        monkeypatch.setattr(gw, "_apply_with_probes", record)
        monkeypatch.setattr(gw, "verify_visibility", lambda *a: True)
        monkeypatch.setattr(gw, "rollback_visibility", lambda *a: True)
        with pytest.raises(VisibilityPolicyError) as error:
            visibility_service.apply_policy_change(
                reg, "demo", target, config=cfg, gateway=gw, confirmed=True,
                preview_digest=pv["previewDigest"], expected_revision=pv["policy_revision"],
            )
        assert getattr(error.value, "code", None) == "stale_preview"
        assert not published
        assert set(reg.allocated_ports()) == initial
    finally:
        reg.close()
