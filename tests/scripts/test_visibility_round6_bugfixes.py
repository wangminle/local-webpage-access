"""第六轮 W06/W07 报告回归：网络证据、私网端口/别名、公网撤回与探针核实。"""

from __future__ import annotations

import json
import shutil
import socket
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest

from local_webpage_access import lan_network
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_service as service_mod
from local_webpage_access.config import (
    Config,
    PortPool,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.errors import LifecycleError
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
    _runtime_listener_present,
    runtime_config_matches,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    VisibilityBlockedError,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_publish import (
    _outlet_dependency_list,
    apply_outlet_change,
    apply_publish,
    preflight_public_checks,
    preview_outlet_change,
    preview_publish,
    preview_revoke_public,
    revoke_public_instance,
)
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RoutePlan,
    compile_route_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
)
from local_webpage_access.visibility_sources import (
    evidence_fingerprint,
    reconcile_private_routes,
    tailscale_path_evidence,
)
from local_webpage_access.visibility_status import _recommended_urls
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_grants,
    list_operations,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))
    lan_network._discover.cache_clear()
    yield
    lan_network._discover.cache_clear()


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str,
    *,
    host_port: int | None = 21001,
    private: list[str] | None = None,
    static_enabled: bool = True,
    alias: str | None = None,
) -> None:
    manifest = InstanceManifest(
        id=iid,
        name=iid.title(),
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(
            hostPort=host_port,
            enabled=static_enabled,
            routeMode="name" if alias else "port",
            routeHost=alias,
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(
        reg, iid, default_private=list(private) if private is not None else ["lan"]
    )


def _workspace(tmp_path: Path, name: str = "ws"):
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _candidate(address: str = "192.168.1.10", interface: str = "eth0", network: str = "192.168.1.0/24") -> dict[str, Any]:
    return {
        "interface": interface,
        "address": address,
        "prefixlen": 24,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _cfg(**overrides: Any) -> Config:
    visibility = overrides.pop(
        "visibility",
        WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="local"),
            applicationDefault={"private": []},
        ),
    )
    return Config(
        staticGateway="caddy",
        gatewayTls=overrides.pop("gatewayTls", "off"),
        portPool=overrides.pop("portPool", PortPool(start=22500, end=22530)),
        visibility=visibility,
        **overrides,
    )


def test_round6_lan_app_networks_independent_of_management_policy(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        # 管理面 local + 应用默认无网段：按本机可信物理 LAN 推导，不受管理范围影响。
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                applicationDefault={"private": []},
            )
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "192.168.1.10"
        assert route.allowed_sources == ("192.168.1.0/24",)
        assert all(r.scope != "management" for r in plan.routes)

        # 管理面 lan=10.x 时不得把应用 LAN 入口绑到管理网段。
        cfg_mgmt = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="lan", networks=["10.9.0.0/24"]),
                applicationDefault={"private": []},
            )
        )
        plan2 = compile_workspace_routes_from_state(ws, cfg_mgmt, reg, lan_evidence=[_candidate()])
        route2 = next(r for r in plan2.by_scope("private") if r.instance_id == "demo")
        assert route2.listen_host == "192.168.1.10"
        assert "10.9.0.0/24" not in route2.allowed_sources
    finally:
        reg.close()


def test_round6_virtual_bridge_veth_vlan_rejected_as_trusted_lan(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [
        {
            "ifname": name,
            "link_type": "ether",
            "flags": ["UP", "BROADCAST", "LOWER_UP"],
            "operstate": "UP",
            "linkinfo": {"info_kind": kind},
            "addr_info": [
                {
                    "family": "inet",
                    "scope": "global",
                    "local": addr,
                    "prefixlen": 24,
                }
            ],
        }
        for name, kind, addr in (
            ("br0", "bridge", "192.168.1.2"),
            ("veth0", "", "192.168.1.3"),
            ("eth0.100", "vlan", "192.168.1.4"),
            ("bond0", "bond", "192.168.1.5"),
        )
    ]
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *a, **kw: subprocess.CompletedProcess(a, 0, json.dumps(rows)),
    )
    candidates = lan_network.lan_candidates() or []
    assert not candidates
    assert lan_network.is_virtual_interface("br0", "")
    assert lan_network.is_virtual_interface("eth0.100", "vlan")


def test_round6_tailscale_interface_ownership_and_runtime_path_fail_closed() -> None:
    unverified = {"available": True, "state": "Running", "ipv4": "100.64.0.8"}
    denied = tailscale_path_evidence(unverified, platform="linux")
    assert denied.allowed is False
    assert denied.code == "tailscale_path_unverified"
    assert denied.invalid_reason == "interface_evidence_missing"

    both = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": "fd7a:115c:a1e0::8",
        "interfaceChecks": {
            "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"},
            "ipv6": {"address": "fd7a:115c:a1e0::8", "owned": False, "interface": None},
        },
    }
    assert tailscale_path_evidence(both, platform="linux").allowed is False

    ok = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "interfaceChecks": {
            "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"},
            "ipv6": {"address": None, "owned": None, "interface": None},
        },
    }
    assert tailscale_path_evidence(ok, platform="linux").allowed is True
    # 生产快照运行形态（userSpace/runtimePath）必须传入并 fail-closed。
    user_space = {**ok, "userSpace": True, "runtimePath": "user_space"}
    assert tailscale_path_evidence(user_space, platform="linux").allowed is False


def test_round6_private_ports_stable_across_other_instance_delete_and_identity_binding(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo741", private=["lan"])
        _seed(reg, ws, "demo", private=["lan"])
        cfg = _cfg()
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        port_before = next(
            r for r in plan.by_scope("private") if r.instance_id == "demo741"
        ).listen_port
        old_demo_port = next(
            r for r in plan.by_scope("private") if r.instance_id == "demo"
        ).listen_port
        # 删除 demo 后重新编译，demo741 端口不得漂移，旧端口保留。
        reg.delete_instance("demo")
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        port_after = next(
            r for r in plan2.by_scope("private") if r.instance_id == "demo741"
        ).listen_port
        assert port_after == port_before
        # 同一 ID 以新身份重建时不得静默复用旧身份端口。
        _seed(reg, ws, "demo", private=["lan"])
        plan3 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        new_demo = next(
            r for r in plan3.by_scope("private") if r.instance_id == "demo"
        )
        assert new_demo.listen_port != old_demo_port
        old_demo_res = [
            r for r in reg._fetchall("SELECT * FROM visibility_reservations WHERE state='reserved'")
            if r["purpose"] == "private_dedicated" and r["port"] == old_demo_port
        ]
        assert old_demo_res
    finally:
        reg.close()


def test_round6_tailscale_dual_stack_probe_timeout_split_and_cert_subjects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        ],
    )
    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        probes = adapter._target_probes(plan)
        by_url = {p["url"]: p for p in probes}
        assert "allow_timeout" not in by_url["https://100.64.0.8:8443/demo/"]
        assert "allow_timeout" not in by_url["https://[fd7a:115c:a1e0::8]:8443/demo/"]

        # 超时不得视为核实通过：Tailscale IPv6 超时同样进入隔离剪枝路径。
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
        assert set(apply_mod._check_loopback_listeners(plan)) == {
            "100.64.0.8:8443",
            "[fd7a:115c:a1e0::8]:8443",
        }

        text = render_plan_config(plan, admin_port=20199, global_options=["auto_https disable_redirects", "skip_install_trust"])
        assert "https://100.64.0.8:8443" in text
        assert "https://[fd7a:115c:a1e0::8]:8443" in text
        if shutil.which("caddy"):
            result = subprocess.run(
                ["caddy", "adapt", "--config", str(ws.static_gateway / "Caddyfile"), "--adapter", "caddyfile", "--validate=false"],
                input=text,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            # caddy adapt 从 stdin 仅在 config - 时读取；用临时文件保证稳定。
            tmp = tmp_path / "Caddyfile"
            tmp.write_text(text, encoding="utf-8")
            result = subprocess.run(
                ["caddy", "adapt", "--config", str(tmp), "--adapter", "caddyfile"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            assert result.returncode == 0, result.stderr
            adapted = json.loads(result.stdout)
            policies = adapted["apps"]["tls"]["automation"]["policies"]
            subjects = {
                str(s) for policy in policies for s in (policy.get("subjects") or [])
            }
            assert "100.64.0.8" in subjects and "fd7a:115c:a1e0::8" in subjects
    finally:
        reg.close()


def test_round6_alias_preview_apply_consistency_and_revision_digest(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"], alias="demo")
        cfg = load_config(ws)
        # 未持久化别名在预览阶段即阻止，不允许临时覆盖。
        target = InstanceVisibilityPolicy(private=["lan"])
        preview = service_mod.preview_instance_policy(
            reg, "demo", target, config=cfg, alias="other"
        )
        assert preview["blocked"] is True
        assert any("未持久化" in r for r in preview["blocked_reasons"])

        # 编译期同样拒绝临时别名覆盖。
        with pytest.raises(RouteConflictError, match="未持久化"):
            compile_workspace_routes_from_state(
                ws, cfg, reg, override_instance_id="demo", override_alias="other"
            )

        # 实例内容 revision 变化后确认摘要必须失效。
        p1 = service_mod.preview_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]), config=cfg
        )
        reg.cas_increment_revision("demo", reg.get_revision("demo"))
        p2 = service_mod.preview_instance_policy(
            reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]), config=cfg
        )
        assert p1["confirmation_digest"] != p2["confirmation_digest"]
    finally:
        reg.close()


def _gateway_fake():
    class _GW:
        requires_caddy_binary = True
        supports_visibility_gateway = True
        is_test_double = True

        def __init__(self) -> None:
            self.fail = False
            self.rollback_ok = True
            self.listener_ok = True
            self.applied: list[dict[str, Any]] = []
            self.rolled_back: list[dict[str, Any]] = []
            self.sync_calls = 0

        def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
            if self.fail:
                raise RuntimeError("gateway apply failed")
            self.applied.append(dict(plan))
            return {"applied": True, "operation_id": plan.get("operation_id")}

        def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
            return {"ok": True}

        def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
            self.rolled_back.append(dict(plan))
            if not self.rollback_ok:
                raise RuntimeError("rollback failed")
            return {"ok": True, "verified": True, "rolledBack": True}

        def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
            return self.listener_ok

        def sync_workspace_routes(self) -> dict[str, Any]:
            self.sync_calls += 1
            return {"ok": True}

    return _GW()


def _enable_outlet(ws: Workspace, reg: Registry, gateway: Any) -> None:
    cfg = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gateway
    )


def test_round6_outlet_residual_identity_refuses_false_success(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42500, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42500, preview_digest=p["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        # 模拟残留：公网授权被误置 revoked 但身份 public_mode 仍指向旧入口。
        with reg.txn() as tx:
            tx.execute("UPDATE visibility_grants SET status='revoked' WHERE scope='public'")
        deps = _outlet_dependency_list(reg)
        assert any(d["instance_id"] == "demo" and d.get("residual") for d in deps)
        off = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gateway)
        assert any(d["instance_id"] == "demo" for d in off["dependencies"])
        # 旧监听核实未关闭时，停用不得报告成功。
        gateway.listener_ok = False
        result = apply_outlet_change(
            ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gateway,
        )
        assert result["possiblyPublic"] is True
        assert "demo" in result["failed"]
        # 旧监听关闭后重试必须清理残留身份 public_mode，不得永久卡死。
        gateway.listener_ok = True
        off2 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gateway)
        result2 = apply_outlet_change(
            ws, reg, False, preview_digest=off2["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gateway,
        )
        assert result2["possiblyPublic"] is False, result2
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert _outlet_dependency_list(reg) == []
    finally:
        reg.close()


def test_round6_post_gateway_persistence_failure_rolls_back_and_terminal_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42510, config=cfg, gateway=gateway,
        )

        def boom(*a: Any, **k: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(service_mod, "set_instance_policy", boom)
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42510, preview_digest=p["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        assert gateway.rolled_back, "网关已成功但持久化失败必须补偿回滚"
        ops = list_operations(reg, instance_id="demo")
        assert ops and all(op["status"] not in ("pending", "running") for op in ops)
        assert get_instance_state(reg, "demo")["public_mode"] is None

        # 回滚无法核实必须标记未知/可能公开，且操作不得停留 running。
        monkeypatch.setattr(service_mod, "set_instance_policy", boom)
        gateway.rollback_ok = False
        p2 = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42511, config=cfg, gateway=gateway,
        )
        with pytest.raises(VisibilityBlockedError, match="可能|未知"):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42511, preview_digest=p2["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        ops2 = list_operations(reg, instance_id="demo")
        assert all(op["status"] not in ("pending", "running") for op in ops2)
        assert apply_mod.read_apply_state(ws) and apply_mod.read_apply_state(ws)["block_reuse"] is True
    finally:
        reg.close()


def test_round6_missing_target_manifest_or_static_disabled_blocks_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        _seed(reg, ws, "blog", host_port=21002, private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        ws.app_manifest_path("demo").unlink()
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42520, config=cfg, gateway=gateway,
        )
        assert p["blocked"] is True
        assert any("manifest" in reason for reason in p["blocked_reasons"])
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42520, preview_digest=p["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        assert not gateway.applied

        # static.enabled=false 且无容器：不得编译出公网/私网路由。
        _seed(reg, ws, "offapp", host_port=21003, private=["lan"], static_enabled=False)
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert all(
            r.instance_id != "offapp" for r in plan.routes if r.instance_id is not None
        )
        p2 = preview_publish(
            ws, reg, "offapp", mode="loopback", listen_host="127.0.0.1",
            listen_port=42521, config=cfg, gateway=gateway,
        )
        assert p2["blocked"] is True
        assert any("停用" in reason or "后端" in reason for reason in p2["blocked_reasons"])
    finally:
        reg.close()


def test_round6_empty_admin_only_runtime_config_and_retracted_listener_runtime_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = RoutePlan(workspace_id="ws", routes=())
    assert runtime_config_matches({"admin": {"listen": "127.0.0.1:2019"}}, empty)[0] is True
    assert _runtime_listener_present({"admin": {"listen": "127.0.0.1:2019"}}, "127.0.0.1", 42000) is False
    assert runtime_config_matches({"stale": {"listen": ["127.0.0.1:42000"]}}, empty)[0] is False

    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        monkeypatch.setattr(adapter, "_listener_closed", lambda *a, **k: False)
        monkeypatch.setattr(socket, "create_connection", lambda *a, **k: (_ for _ in ()).throw(TimeoutError()))
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: {"apps": {"http": {"servers": {"s": {"listen": ["100.64.0.8:8443"]}}}}},
        )
        # 运行配置仍保留旧监听：超时也不能判为已撤回。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is False
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: {"apps": {"http": {"servers": {}}}},
        )
        # 运行配置已移除旧监听：超时不再误报未关闭。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is True
        monkeypatch.setattr(
            adapter,
            "_load_runtime_configuration",
            lambda: (_ for _ in ()).throw(OSError("admin unreachable")),
        )
        # 无运行配置证明时，超时仍按未核实处理（不伪报成功）。
        assert adapter.verify_retracted_listener({"listen_host": "100.64.0.8", "listen_port": 8443}, attempts=1) is False
    finally:
        reg.close()


def test_round6_gateway_start_and_config_generation_respect_host_identity_and_migration_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        p = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42530, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42530, preview_digest=p["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )

        # 迁移未完成：配置生成不得再产出旧公网 42530 路由。
        from local_webpage_access.visibility_store import MIGRATION_STATE_KEY

        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (MIGRATION_STATE_KEY, "in_progress"),
            )
        from local_webpage_access.static_gateway import StaticGateway

        text = StaticGateway(ws, cfg)._assemble_visibility_config()
        assert "42530" not in text

        # 手工 gateway on 同样被守卫拒绝启动。
        from local_webpage_access import gateway_service

        class _FakeGateway:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

        monkeypatch.setattr(gateway_service, "StaticGateway", _FakeGateway)
        with pytest.raises(LifecycleError, match="迁移"):
            gateway_service.start_gateway(ws, cfg, registry=reg)
    finally:
        reg.close()


def test_round6_route_probe_identity_header_and_preflight_actual_public_root(tmp_path: Path) -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "loopback",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42540,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    from local_webpage_access.visibility_routes import route_response_marker

    marker = route_response_marker(plan.routes[0])
    assert marker in render_plan_config(plan)
    ws, reg = _workspace(tmp_path)
    try:
        adapter = StaticVisibilityGateway(ws, load_config(ws))
        probe = adapter._target_probes(plan)[0]
        assert probe["expected_headers"]["X-LWA-Route-Marker"] == marker
        assert probe["accept_any_status"] is True
        assert apply_mod._default_probe({**probe, "url": "http://127.0.0.1:1/", "allow_timeout": True}) is False

        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "unknown"
        assert "扫描不完整" in checks["sensitive_files"]["message"]
        ws.app_public("demo").mkdir(parents=True, exist_ok=True)
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "pass"
        ws.app_public("demo").joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "fail"
        assert "public:.env" in checks["sensitive_files"]["message"]
    finally:
        reg.close()


def test_round6_recommended_urls_include_private_alias_path() -> None:
    urls = _recommended_urls(
        {
            "loopbackUrl": "http://127.0.0.1:21001/",
            "routes": [
                {
                    "scope": "private",
                    "accessMode": "lan",
                    "listenHost": "192.168.1.10",
                    "listenPort": 22501,
                    "protocol": "https",
                    "aliases": ["demo"],
                }
            ],
        }
    )
    by_kind = {u["kind"]: u for u in urls}
    assert by_kind["private-lan"]["url"] == "https://192.168.1.10:22501/demo/"
    assert by_kind["private-lan"]["authorized"] is True
    assert by_kind["private-lan"]["internet"] is False
    assert "仅别名路径" in by_kind["private-lan"]["note"]


def test_round6_network_change_reconciliation_excludes_stale_lan_routes(tmp_path: Path) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            )
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert plan.by_scope("private")
        moved = [_candidate("192.168.9.10", network="192.168.9.0/24")]
        result = reconcile_private_routes(
            ["lan"],
            networks=["192.168.1.0/24"],
            previous_fingerprint=evidence_fingerprint(lan_candidates=[_candidate()]),
            lan_candidates=moved,
        )
        assert result["revokedScopes"] == ["lan"]
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=moved)
        assert plan2.by_scope("private") == []
    finally:
        reg.close()


def test_round6_review_old_preview_cannot_reactivate_revoking_public_grant(
    tmp_path: Path,
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        first = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, preview_digest=first["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        # 撤回前取得一份“现有公网配置”预览（与当前绑定相同，原本无需确认）。
        old_preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42550, config=cfg, gateway=gateway,
        )
        assert old_preview["blocked"] is False

        revoke_preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
        gateway.fail = True
        with pytest.raises(VisibilityBlockedError):
            revoke_public_instance(
                reg, "demo",
                preview_digest=revoke_preview["confirmation_digest"],
                confirmed=True, config=cfg, gateway=gateway,
            )
        gateway.fail = False
        grant = next(
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public"
        )
        assert grant["status"] == "revoking"

        # 旧预览摘要不得再匹配，且即使 confirmed=False 也不能复活授权。
        with pytest.raises(VisibilityBlockedError) as exc:
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42550, preview_digest=old_preview["confirmation_digest"],
                confirmed=False, config=cfg, gateway=gateway,
            )
        assert "预览已过期" in str(exc.value) or "撤回" in str(exc.value)
        assert any(
            g["scope"] == "public" and g["status"] == "revoking"
            for g in list_grants(reg, instance_id="demo")
        )

        # 重新预览必须重新确认；未确认不得在待撤回期间重新公开。
        fresh = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42551, config=cfg, gateway=gateway,
        )
        assert fresh["blocked"] is False, fresh["blocked_reasons"]
        assert fresh["requires_confirmation"] is True
        assert fresh["confirmation_digest"] != old_preview["confirmation_digest"]
        with pytest.raises(VisibilityBlockedError, match="确认"):
            apply_publish(
                ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=42551, preview_digest=fresh["confirmation_digest"],
                confirmed=False, config=cfg, gateway=gateway,
            )
        assert compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public") == []
    finally:
        reg.close()


def test_round6_review_set_instance_policy_post_commit_read_failure_keeps_db_consistent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import visibility_store as visibility_store_mod

    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        gateway = _gateway_fake()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42560, config=cfg, gateway=gateway,
        )
        # 模拟旧实现：事务提交后回读 get_instance_state 抛 OperationalError。
        # 新实现应在事务内完成回读，不再触发提交后失败，也不能回滚网关/释放端口。
        def failing_post_commit_read(*_a: Any, **_k: Any) -> Any:
            raise sqlite3.OperationalError("database is locked")

        real_get_instance_state = visibility_store_mod.get_instance_state
        monkeypatch.setattr(visibility_store_mod, "get_instance_state", failing_post_commit_read)
        result = apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=42560, preview_digest=preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        assert result["verified"] is True
        assert not gateway.rolled_back
        grants = [g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"]
        assert grants and grants[0]["status"] == "active"
        assert grants[0]["listen_port"] == 42560
        monkeypatch.setattr(visibility_store_mod, "get_instance_state", real_get_instance_state)
        routes = compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public")
        assert any(route.listen_port == 42560 for route in routes)
    finally:
        reg.close()


def test_round6_review_multi_lan_conflict_does_not_block_stale_tailscale_retraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.access as access_mod

    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan", "tailscale"])
        cfg = _cfg(
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "10.0.0.0/24"],
                applicationDefault={"private": []},
            )
        )
        evidence = [
            _candidate(),
            _candidate("10.0.0.10", interface="eth1", network="10.0.0.0/24"),
        ]
        offline_snapshot = {"available": False, "state": "Stopped", "reason": "offline"}
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: evidence)
        monkeypatch.setattr(
            "local_webpage_access.tailscale_network.cached_tls_snapshot",
            lambda: offline_snapshot,
        )
        monkeypatch.setattr("local_webpage_access.config.load_config", lambda _ws: cfg)

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)

        # 普通编译仍必须因 LAN 多候选阻断（但同步链路需先收缩失效入口）。
        with pytest.raises(RouteConflictError, match="多个"):
            compile_workspace_routes_from_state(
                ws, cfg, reg, lan_evidence=evidence, tailscale_snapshot=offline_snapshot
            )
        fallback = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            lan_evidence=evidence,
            tailscale_snapshot=offline_snapshot,
            defer_ambiguous_lan=True,
        )
        assert any("多个匹配地址" in warning for warning in fallback.warnings)
        assert fallback.by_scope("private") == []

        sync_calls: list[int] = []
        monkeypatch.setattr(
            apply_mod,
            "apply_route_plan",
            lambda _gateway, _plan: sync_calls.append(1) or {"ok": True, "status": "verified"},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert sync_calls == [1]
    finally:
        reg.close()


def test_round6_review_tailscale_ipv6_self_connect_refused_prunes_only_ipv6(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _ApplyGateway:
        def __init__(self, root: Path) -> None:
            self.ws = Workspace(root)
            self.ws.ensure_workspace_dirs()
            self.config = _cfg()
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

    def fake_connect(address: Any, *_a: Any, **_k: Any) -> _ReadySocket:
        host = address[0] if isinstance(address, tuple) else str(address)
        if host == "fd7a:115c:a1e0::8":
            raise ConnectionRefusedError("simulated IPv6 self-connect refusal")
        return _ReadySocket()

    monkeypatch.setattr(socket, "create_connection", fake_connect)
    # W08：监听核实现要求确认归属本工作区 Caddy；本测试只验证 IPv6 自连失败
    # 时仅裁剪 IPv6 路由，因此模拟其余地址归属本工作区网关。
    monkeypatch.setattr(
        "local_webpage_access.visibility_apply.gateway_listener_owned",
        lambda *_a, **_k: True,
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
        validator=lambda _path, _text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime,
    )
    assert result["ok"] is True
    state = apply_mod.read_apply_state(gw.ws) or {}
    applied = RoutePlan.from_dict(state["applied_plan"])
    hosts = {(route.access_mode, route.listen_host) for route in applied.routes}
    assert ("tailscale", "100.64.0.8") in hosts
    assert ("lan", "192.168.1.10") in hosts
    assert all(route.listen_host != "fd7a:115c:a1e0::8" for route in applied.routes)
    assert any("Tailscale IPv6" in warning for warning in applied.warnings)

    # 目标探针阶段 IPv6 自连被拒同样只移除该 IPv6 路由，不整体回滚健康入口。
    gw2 = _ApplyGateway(tmp_path / "gw2")
    monkeypatch.setattr(socket, "create_connection", lambda *_a, **_k: _ReadySocket())

    def current_runtime2() -> dict[str, str]:
        text = gw2._main.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("# visibility-plan:"):
                return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
        return {}

    probes = [
        {"url": "https://100.64.0.8:8443/demo/"},
        {"url": "https://[fd7a:115c:a1e0::8]:8443/demo/"},
        {"url": "http://192.168.1.10:8080/demo/"},
    ]
    result2 = apply_mod.apply_route_plan(
        gw2,
        plan,
        validator=lambda _path, _text: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=current_runtime2,
        target_probes=probes,
        probe_runner=lambda probe: "fd7a:115c:a1e0::8" not in str(probe.get("url")),
    )
    assert result2["ok"] is True
    state2 = apply_mod.read_apply_state(gw2.ws) or {}
    applied2 = RoutePlan.from_dict(state2["applied_plan"])
    assert all(route.listen_host != "fd7a:115c:a1e0::8" for route in applied2.routes)
    assert {route.access_mode for route in applied2.routes} == {"tailscale", "lan"}


def test_round6_review_preflight_unreadable_static_dir_is_incomplete_not_pass(
    tmp_path: Path,
) -> None:
    import os

    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受目录权限 000 限制")
    ws, reg = _workspace(tmp_path)
    public_dir = ws.app_public("demo")
    try:
        _seed(reg, ws, "demo", private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        public_dir.mkdir(parents=True, exist_ok=True)
        public_dir.joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert checks["sensitive_files"]["status"] == "fail"

        public_dir.chmod(0o000)
        try:
            checks_locked = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
            assert checks_locked["sensitive_files"]["status"] != "pass"
            assert checks_locked["sensitive_files"]["status"] == "unknown"
            assert "扫描不完整" in checks_locked["sensitive_files"]["message"]
        finally:
            public_dir.chmod(0o755)
    finally:
        if public_dir.exists():
            public_dir.chmod(0o755)
        reg.close()

