"""第三轮评审 12 项缺陷回归：公开 Host、平台/网卡、出口停用、切换回滚、运行核实、管理与恢复。"""

from __future__ import annotations

import copy
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from local_webpage_access.config import Config, PortPool, load_config, new_workspace_config_text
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
from local_webpage_access.visibility_apply import (
    GatewayApplyError,
    _withdrawn_listeners_still_open,
    apply_route_plan,
    read_apply_state,
    runtime_config_matches,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_manager import (
    ManagerRequestContext,
    evaluate_manager_request,
    preview_management_change,
)
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    VisibilityBlockedError,
    WorkspaceVisibilityPolicy,
    default_workspace_visibility,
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
    compile_workspace_plan,
    compile_workspace_routes_from_state,
    render_plan_config,
    render_public_routes,
    write_route_manifest,
)
from local_webpage_access.visibility_service import apply_policy_change
from local_webpage_access.visibility_sources import (
    source_interfaces_for_networks,
    tailscale_path_evidence,
)
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_grants,
    reserved_ports,
)
from local_webpage_access.visibility_apply import state_path


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed(
    reg: Registry,
    _ws: Workspace,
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
    manifest.save(_ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private or ["lan"]))


class _RecordingGateway:
    """可控制失败/回滚结果/旧监听关闭核实的网关替身。"""

    def __init__(
        self,
        *,
        fail_on: Any = None,
        rollback_result: Any = None,
        listener_closed: bool = True,
    ) -> None:
        self.fail_on = fail_on
        self.rollback_result = rollback_result
        self.listener_closed = listener_closed
        self.calls: list[dict[str, Any]] = []
        self.rolled_back: list[dict[str, Any]] = []

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(dict(plan))
        if self.fail_on is not None and self.fail_on(plan):
            raise RuntimeError("injected gateway failure")
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> Any:
        self.rolled_back.append(dict(plan))
        return self.rollback_result

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_closed


def _enable_outlet(ws: Workspace, reg: Registry, gateway: Any) -> None:
    cfg = load_config(ws)
    preview = preview_outlet_change(ws, reg, True, config=cfg, gateway=gateway)
    apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=preview["confirmationDigest"],
        config=cfg,
        gateway=gateway,
    )


# ---- W03 --------------------------------------------------------------------


def test_round3_bug04_public_site_is_hostless_but_bind_stays_specific() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "192.0.2.10",
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    # 外部域名 Host 必须命中站点，因此不能再把监听 IP 写成 Host 匹配器。
    assert "http://:42000 {" in text
    assert "http://192.0.2.10:42000" not in text
    assert "bind 192.0.2.10" in text


def test_round3_bug06_macos_platform_and_dual_stack_tailscale_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.platform_detect as pd

    monkeypatch.setattr(pd, "detect_platform", lambda: "macos")
    online = {"available": True, "state": "Running", "ipv4": "100.64.0.8", "ipv6": "fd7a:115c:a1e0::8", "interfaceVerified": True}
    decision = tailscale_path_evidence(online)
    assert decision.allowed is True and decision.code == "ok"
    assert tailscale_path_evidence(online, platform="wsl").allowed is False

    plan = compile_workspace_plan(
        "ws",
        apps=[
            {
                "instance_id": "demo",
                "instance_identity": "id-demo",
                "policy_revision": 1,
                "route_version": 1,
                "host_port": 21001,
                "alias": "demo",
                "private_routes": [
                    {
                        "scope": "tailscale",
                        "listenHost": "100.64.0.8",
                        "listenPort": 8443,
                        "addressFamily": "ipv4",
                        "protocol": "http",
                        "allowed_sources": ("100.64.0.0/10",),
                        "alias": "demo",
                    },
                    {
                        "scope": "tailscale",
                        "listenHost": "fd7a:115c:a1e0::8",
                        "listenPort": 8443,
                        "addressFamily": "ipv6",
                        "protocol": "http",
                        "allowed_sources": ("fd7a:115c:a1e0::/48",),
                        "alias": "demo",
                    },
                ],
            }
        ],
    )
    ids = [route.entry_id for route in plan.by_scope("private")]
    assert len(ids) == 2 and len(set(ids)) == 2


def test_round3_bug07_single_client_cidr_matches_interface_but_keeps_source_restriction(
    tmp_path: Path,
) -> None:
    candidate = {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.0/24",
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }
    info = source_interfaces_for_networks(["192.168.1.50/32"], [candidate])
    assert info["hasTrustedPath"] is True
    assert info["matchingInterfaces"]
    disjoint = source_interfaces_for_networks(["10.0.0.5/32"], [candidate])
    assert disjoint["hasTrustedPath"] is False

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22000, end=22020),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="lan", networks=["192.168.1.50/32"]),
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[candidate])
        entry = [r for r in plan.by_scope("private") if r.instance_id == "demo"][0]
        assert entry.listen_host == "192.168.1.10"
        # 来源许可仍严格限制为单个客户端 /32，不能扩成 /24。
        assert entry.allowed_sources == ("192.168.1.50/32",)
    finally:
        reg.close()


# ---- W04 --------------------------------------------------------------------


def test_round3_bug09_outlet_disabled_compiler_suppresses_and_retry_revokes(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42000,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42000,
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=cfg,
        )
        stale_cfg = load_config(ws)
        assert len(compile_workspace_routes_from_state(ws, stale_cfg, reg).by_scope("public")) == 1

        # 停用写盘后故障注入导致逐实例撤回失败：库中仍有活动公网授权。
        off = preview_outlet_change(ws, reg, False, config=stale_cfg, gateway=gateway)
        failing = _RecordingGateway(fail_on=lambda plan: True)
        result = apply_outlet_change(
            ws,
            reg,
            False,
            preview_digest=off["confirmationDigest"],
            confirmed=True,
            config=stale_cfg,
            gateway=failing,
        )
        assert result["enabled"] is False and result["possiblyPublic"] is True
        assert load_config(ws).visibility.outlet.enabled is False
        assert any(
            g["scope"] == "public" and g["status"] == "revoking"
            for g in list_grants(reg, instance_id="demo")
        )
        # 即使拿着旧 config（outlet=true），按磁盘新配置编译也不得再出现 42000。
        stale_plan = compile_workspace_routes_from_state(ws, stale_cfg, reg)
        assert stale_plan.by_scope("public") == []
        assert "42000" not in render_plan_config(stale_plan)

        reopen = preview_outlet_change(ws, reg, True, gateway=gateway)
        assert reopen["blocked"] and reopen["dependencies"]
        with pytest.raises(VisibilityBlockedError):
            apply_outlet_change(ws, reg, True, preview_digest=reopen["confirmationDigest"],
                                confirmed=True, gateway=gateway)
        # 重试停用必须发现并清理残留授权，而不是因 current==target 提前 no-op。
        retry_preview = preview_outlet_change(
            ws, reg, False, config=load_config(ws), gateway=gateway
        )
        assert retry_preview["changed"] is True
        assert retry_preview["needsRevocation"] is True
        assert retry_preview["requiresConfirmation"] is True
        assert [d["instance_id"] for d in retry_preview["dependencies"]] == ["demo"]
        retry = apply_outlet_change(
            ws,
            reg,
            False,
            preview_digest=retry_preview["confirmationDigest"],
            confirmed=True,
            config=load_config(ws),
            gateway=gateway,
        )
        assert retry["revoked"] == ["demo"] and retry["possiblyPublic"] is False
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert not [
            g
            for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public" and g["status"] in ("pending", "active", "revoking")
        ]
    finally:
        reg.close()


def test_round3_bug10_switch_retracts_first_and_unknown_rollback_keeps_new_reservation(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway(rollback_result={"ok": True, "verified": True, "rolledBack": True})
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        first = preview_publish(
            ws,
            reg,
            "demo",
            mode="direct",
            listen_host="203.0.113.10",
            listen_port=42000,
            config=cfg,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            "demo",
            mode="direct",
            listen_host="203.0.113.10",
            listen_port=42000,
            preview_digest=first["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=cfg,
        )

        switch_cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42001,
            config=switch_cfg,
            gateway=gateway,
        )
        assert preview["requires_confirmation"] is True

        class SwitchFaultGateway(_RecordingGateway):
            def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
                self.calls.append(dict(plan))
                if plan.get("phase") == "retract":
                    return {"applied": True, "operation_id": plan.get("operation_id")}
                raise RuntimeError("new target probe failed")

            def rollback_visibility(self, plan: dict[str, Any]) -> Any:
                self.rolled_back.append(dict(plan))
                return None  # 未知回滚结果

        fault = SwitchFaultGateway()
        with pytest.raises(VisibilityBlockedError, match="回滚结果未知|网关应用失败"):
            apply_policy_change(
                reg,
                "demo",
                InstanceVisibilityPolicy(
                    private=["lan"], public={"mode": "loopback", "protocol": "http"}
                ),
                gateway=fault,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42001},
                config=switch_cfg,
            )

        # 撤旧先下发：第一次调用必须是 phase=retract 且不含旧公网绑定。
        assert len(fault.calls) >= 2
        retract_plan, main_plan = fault.calls[0], fault.calls[1]
        assert retract_plan.get("phase") == "retract"
        assert retract_plan.get("target_binding") is None
        assert retract_plan["target_policy"]["public"] is None
        assert main_plan.get("phase") != "retract"
        assert main_plan["target_binding"]["listen_port"] == 42001
        # 新目标失败且回滚未知：新端口保留不释放；旧公网已持久化撤回，重编译不复活 42000。
        assert 42000 in reserved_ports(reg)
        assert 42001 in reserved_ports(reg)
        assert get_instance_state(reg, "demo")["public_mode"] is None
        recompiled = compile_workspace_routes_from_state(ws, load_config(ws), reg)
        assert recompiled.by_scope("public") == []
        assert "42000" not in render_plan_config(recompiled)
    finally:
        reg.close()


def test_round3_bug10_verified_rollback_releases_new_reservation(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42005,
            config=cfg,
            gateway=gateway,
        )
        failing = _RecordingGateway(
            fail_on=lambda plan: True,
            rollback_result={"ok": True, "verified": True, "rolledBack": True},
        )
        with pytest.raises(VisibilityBlockedError):
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42005,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                gateway=failing,
                config=cfg,
            )
        assert 42005 not in reserved_ports(reg)
    finally:
        reg.close()


def test_apply_publish_rechecks_outlet_from_disk_after_preview(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=[])
        gateway = _RecordingGateway()
        _enable_outlet(ws, reg, gateway)
        cfg = load_config(ws)
        preview = preview_publish(
            ws,
            reg,
            "demo",
            mode="loopback",
            listen_host="127.0.0.1",
            listen_port=42009,
            config=cfg,
            gateway=gateway,
        )
        disabled = cfg.visibility.model_copy(
            update={"outlet": cfg.visibility.outlet.model_copy(update={"enabled": False})}
        )
        save_workspace_visibility(ws, disabled)
        with pytest.raises(VisibilityBlockedError, match="出口未激活"):
            apply_publish(
                ws,
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=42009,
                preview_digest=preview["confirmation_digest"],
                confirmed=True,
                gateway=gateway,
                config=cfg,
            )
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert gateway.calls == []
    finally:
        reg.close()


class _FakeStatic:
    def __init__(self, root: Path) -> None:
        self.ws = Workspace(root)
        self.ws.ensure_workspace_dirs()
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict[str, Any]:
        return {"owner": "lwa_service_user", "workspace_match": True, "admin_alive": True, "pid": None}


def _digest_from_main(gw: _FakeStatic) -> dict[str, str]:
    for line in gw._main.read_text(encoding="utf-8").splitlines():
        if line.startswith("# visibility-plan:"):
            return {"digest": line.removeprefix("# visibility-plan:").strip()}
    return {}


def _route_entry(entry_id: str, alias: str, port: int, upstream: int) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": port,
        "protocol": "http",
        "upstream_port": upstream,
        "instance_id": entry_id,
        "instance_identity": f"id-{entry_id}",
        "aliases": (alias,),
    }


def test_round3_bug10_rollback_probes_use_rollback_plan_not_withdrawn_port(
    tmp_path: Path,
) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    keep = _route_entry("keep", "keep", 28081, 21001)
    new = _route_entry("new", "new", 28082, 21002)
    previous = compile_route_plan("ws", [keep])
    target = compile_route_plan("ws", [keep, new])
    apply_route_plan(
        gw,
        previous,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: _digest_from_main(gw),
        listener_verifier=lambda p: True,
    )
    calls: list[str] = []

    def probe_runner(probe: dict[str, Any]) -> bool:
        url = str(probe.get("url") or "")
        calls.append(url)
        # 新端口在回滚时已关闭：只允许原目标探测阶段失败，回滚不得再探测它。
        return ":28082/" not in url

    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            target,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: _digest_from_main(gw),
            listener_verifier=lambda p: True,
            target_probes=[
                {"url": "http://127.0.0.1:28081/keep/"},
                {"url": "http://127.0.0.1:28082/new/"},
            ],
            probe_runner=probe_runner,
        )
    assert exc.value.stage == "probe" and exc.value.rolled_back is True
    assert sum(":28082/" in url for url in calls) == 1
    assert sum(":28081/" in url for url in calls) >= 2
    state = read_apply_state(gw.ws)
    assert state is not None and state["status"] == "rolled_back"
    assert [r.entry_id for r in RoutePlan.from_dict(state["applied_plan"]).routes] == ["keep"]


def test_round3_bug10_withdrawn_listener_verification_detects_open_socket(tmp_path: Path) -> None:
    plan = compile_route_plan("ws", [_route_entry("new", "new", 28083, 21002)])
    empty = RoutePlan(workspace_id="ws", routes=())
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", 28083))
        server.listen(1)
        open_ports = _withdrawn_listeners_still_open(None, plan, empty, timeout=0.2)
        assert "127.0.0.1:28083" in open_ports
    finally:
        server.close()
    assert _withdrawn_listeners_still_open(None, plan, empty, timeout=0.2) == []


def test_round3_bug10_adapter_rollback_never_claims_unknown_success(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    state_path(ws).write_text(
        json.dumps({"status": "unknown", "stage": "rollback_failed", "block_reuse": True}),
        encoding="utf-8",
    )
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = ws
    adapter.static = _FakeStatic(tmp_path / "ws")
    adapter.config = load_config(ws)
    adapter._previous = {"op": None}
    adapter._applied = {}
    adapter._apply_errors = {"op": GatewayApplyError("probe failed", stage="probe", rolled_back=False)}
    with pytest.raises(GatewayApplyError, match="回滚结果未知|无法|缺少"):
        adapter.rollback_visibility({"operation_id": "op"})

    # 无 _applied 且无显式已核实结果也不得返回空操作冒充成功。
    adapter._previous = {"op2": None}
    adapter._applied = {}
    adapter._apply_errors = {}
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": "old"}),
        encoding="utf-8",
    )
    with pytest.raises(GatewayApplyError):
        adapter.rollback_visibility({"operation_id": "op2"})


def test_round3_bug11_runtime_verification_rejects_swapped_alias_upstreams(tmp_path: Path) -> None:
    if shutil.which("caddy") is None:
        pytest.skip("caddy not installed")
    plan = compile_route_plan(
        "ws",
        [
            _route_entry("abc", "abc", 28090, 21001),
            {**_route_entry("xyz", "xyz", 28090, 21002)},
        ],
    )
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(render_plan_config(plan, admin_port=2019), encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    actual = json.loads(adapted.stdout)
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is True, detail

    swapped = copy.deepcopy(actual)
    holders: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("handler") == "reverse_proxy":
                holders.append(node)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(swapped["apps"]["http"]["servers"])
    assert len(holders) == 2
    first = holders[0]["upstreams"][0]["dial"]
    second = holders[1]["upstreams"][0]["dial"]
    assert {first, second} == {"127.0.0.1:21001", "127.0.0.1:21002"}
    holders[0]["upstreams"][0]["dial"] = second
    holders[1]["upstreams"][0]["dial"] = first
    ok, detail = runtime_config_matches(swapped, plan)
    assert ok is False and "上游不匹配" in detail


# ---- W05 --------------------------------------------------------------------


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = b'{"ok": true}' if self.path == "/api/health" else b"UPSTREAM_OK"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:
        return


def _start_http(handler: type[BaseHTTPRequestHandler]) -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


@pytest.fixture()
def isolated_management_caddy(tmp_path, monkeypatch):
    if shutil.which("caddy") is None:
        pytest.skip("caddy not installed")
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    chosen: set[int] = set()
    while len(chosen) < 3:
        chosen.add(_free_port())
    mgmt_port, upstream_port, admin_port = sorted(chosen)
    route_plan = compile_route_plan(
        "ws-real",
        [
            {
                "entry_id": "management",
                "workspace_id": "ws-real",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": mgmt_port,
                "protocol": "https",
                "tls": "internal",
                "upstream_port": upstream_port,
                "allowed_sources": ("192.168.1.50/32",),
                "hosts": ("127.0.0.1",),
                "tls_names": ("127.0.0.1",),
            }
        ],
    )
    mgmt_port = int(route_plan.routes[0].listen_port)
    ws.run.mkdir(parents=True, exist_ok=True)
    (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
    main = ws.static_gateway / "Caddyfile"
    main.parent.mkdir(parents=True, exist_ok=True)
    main.write_text(
        render_plan_config(
            route_plan,
            admin_port=admin_port,
            global_options=["auto_https disable_redirects", "skip_install_trust"],
        ),
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(ws.run / "caddy-data"),
            "XDG_CONFIG_HOME": str(ws.run / "caddy-config"),
        }
    )
    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            ["caddy", "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode("utf-8", "replace") if proc.stderr else ""
                pytest.fail(f"isolated caddy exited early: {err[-800:]}")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        # 触发内部证书签发并等待根证书落在工作区路径下供 HTTPS 探测信任。
        from local_webpage_access.static_gateway import caddy_root_cert_path

        root_cert = caddy_root_cert_path(ws)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and not root_cert.is_file():
            try:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
                with socket.create_connection(("127.0.0.1", mgmt_port), timeout=0.5) as raw:
                    with ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                        pass
            except OSError:
                pass
            time.sleep(0.05)
        assert root_cert.is_file()

        class AdapterStatic(_FakeStatic):
            def __init__(self) -> None:
                super().__init__(tmp_path / "ws")
                self._main = main
                self.main_config_path = lambda: main

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def inspect_caddy_owner(self) -> dict[str, Any]:
                return {
                    "owner": "lwa_service_user",
                    "workspace_match": True,
                    "admin_alive": True,
                    "pid": proc.pid,
                }

            def _reload_with_self_heal(self) -> tuple[bool, str]:
                result = subprocess.run(
                    [
                        "caddy",
                        "reload",
                        "--config",
                        str(main),
                        "--adapter",
                        "caddyfile",
                        "--address",
                        f"127.0.0.1:{admin_port}",
                    ],
                    capture_output=True,
                    env=env,
                    timeout=15,
                    check=False,
                )
                return result.returncode == 0, result.stderr.decode("utf-8", "replace")

        static = AdapterStatic()
        static.config.gatewayTls = "internal"
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter.config = load_config(ws)
        adapter.static = static
        adapter._previous = {}
        adapter._applied = {}
        adapter._apply_errors = {}
        import local_webpage_access.visibility_gateway_adapter as adapter_mod

        monkeypatch.setattr(adapter_mod, "compile_workspace_routes_from_state",
                            lambda *args, **kwargs: route_plan)
        yield adapter, route_plan
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def test_round3_bug13_management_probe_fails_when_backend_returns_502(isolated_management_caddy):
    adapter, route_plan = isolated_management_caddy
    probes = adapter._target_probes(route_plan)
    assert any("/api/health" in p["url"] and p.get("expect_json_ok") for p in probes)
    assert adapter._run_target_probe(probes[0]) is False
    with pytest.raises(GatewayApplyError) as exc:
        adapter._apply_with_probes(route_plan)
    assert exc.value.stage == "probe", (exc.value.stage, exc.value.detail, exc.value.diagnostics)
    assert (exc.value.diagnostics or {}).get("probesRun") == 1
    result = adapter.apply_management_route()
    assert result["newEntryVerified"] is False
    assert result["newEntryVerification"] == "failed"
    assert result["applied"] is False


@pytest.mark.parametrize("entry", ["api", "cli"])
def test_first_management_apply_through_real_api_and_caddy(isolated_management_caddy, monkeypatch, entry):
    """实际管理后端必须能在同一次 API 提交中完成 HTTPS 回源探活。"""
    import uvicorn
    import httpx

    from local_webpage_access import manager_visibility_routes
    from local_webpage_access.manager_api import create_app, ensure_token

    adapter, plan = isolated_management_caddy
    ws = adapter.ws
    route = plan.routes[0]
    cfg = load_config(ws)
    cfg.managerPort, cfg.managerTlsPort = route.upstream_port, route.listen_port
    cfg.staticGateway = "caddy"
    cfg.gatewayTls = "internal"
    cfg.save(ws.config_path)
    monkeypatch.setattr(manager_visibility_routes, "_api_gateway", lambda *args: adapter)
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=cfg.managerPort, log_level="error", lifespan="off",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 8
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        base = f"http://127.0.0.1:{cfg.managerPort}"
        with httpx.Client(base_url=base, timeout=18, trust_env=False,
                          headers={"Origin": base, "Authorization": f"Bearer {token}"}) as client:
            if entry == "cli":
                from typer.testing import CliRunner
                from local_webpage_access.cli import app as cli
                from local_webpage_access.cli import manager as manager_cli

                monkeypatch.setattr(manager_cli, "_management_gateway", lambda *args: adapter)
                args = ["--workspace", str(ws.root), "manager", "visibility", "set",
                        "lan", "--network", "192.168.1.50/32", "--json"]
                runner = CliRunner()
                preview = runner.invoke(cli, [*args, "--preview"])
                assert preview.exit_code == 0, preview.output
                digest = json.loads(preview.stdout)["preview"]["confirmationDigest"]
                result = runner.invoke(cli, [*args, "--preview-digest", digest, "--confirm"])
                assert result.exit_code == 0, result.output
                assert json.loads(result.stdout)["newEntryVerified"] is True
            else:
                body = {"target": {"scope": "lan", "networks": ["192.168.1.50/32"]}}
                url = "/api/visibility/management"
                preview = client.post(url + "/preview", json=body)
                assert preview.status_code == 200, preview.text
                digest = preview.json()["preview"]["confirmationDigest"]
                result = client.post(url + "/apply", json={
                    **body, "previewDigest": digest, "confirmed": True,
                })
                assert result.status_code == 200, result.text
                assert result.json()["newEntryVerified"] is True
            assert client.get("/api/health").json()["ok"] is True
            from local_webpage_access.static_gateway import caddy_root_cert_path

            tls = ssl.create_default_context(cafile=str(caddy_root_cert_path(ws)))
            with httpx.Client(base_url=f"https://127.0.0.1:{cfg.managerTlsPort}",
                              verify=tls, trust_env=False) as remote:
                forged = {"Authorization": "LwaProbe " + "0" * 64}
                assert remote.get("/api/health").status_code == 403
                assert remote.get("/api/health", headers=forged).status_code == 403
                assert remote.get("/api/visibility", headers=forged).status_code == 403
            assert not list(ws.run.glob("management-probe-*"))
    finally:
        server.should_exit = True
        thread.join(timeout=8)
        reg.close()


def test_round3_bug14_local_loopback_recovery_bypasses_remote_host_and_route(
    tmp_path: Path,
) -> None:
    policy = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    ctx = ManagerRequestContext(client_host="127.0.0.1", host_header="127.0.0.1:17800")
    decision = evaluate_manager_request(
        policy,
        ctx,
        allowed_hosts=["192.168.1.10"],
        manage_route_ready=False,
    )
    assert decision.allowed is True and decision.local_session is True

    # 真实中间件：远程管理启用且 manifest 不含 localhost 时，本机回环恢复仍可用。
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    _enable_management_tls(ws)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
        ),
    )
    cfg = load_config(ws)
    plan = compile_workspace_plan(
        "ws",
        apps=[],
        management={
            "scope": "lan",
            "listenHost": "192.168.1.10",
            "listenPort": cfg.managerTlsPort,
            "protocol": "https",
            "tls": "internal",
            "hosts": ("192.168.1.10",),
            "allowed_sources": ("192.168.1.0/24",),
            "upstreamPort": cfg.managerPort,
        },
    )
    write_route_manifest(ws, plan)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
        ) as client:
            assert client.get("/api/health").status_code == 200
            assert client.get("/").status_code == 200
            agent_url = "/api/agent/v1/capabilities"
            assert client.get(agent_url).status_code == 401
            local_agent = client.get(agent_url, headers={"Authorization": f"Bearer {token}"})
            assert local_agent.status_code == 200, local_agent.text
            remote_agent = client.get(
                agent_url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "X-Forwarded-For": "192.168.1.50",
                    "X-Forwarded-Proto": "https",
                },
            )
            assert remote_agent.status_code == 403
    finally:
        reg.close()


def _enable_management_tls(ws: Workspace) -> None:
    import re

    text = ws.config_path.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^gatewayTls:\s*\S+", "gatewayTls: internal", text, count=1)
    text = re.sub(r"(?m)^staticGateway:\s*\S+", "staticGateway: caddy", text, count=1)
    ws.config_path.write_text(text, encoding="utf-8")
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root = caddy_root_cert_path(ws)
    root.parent.mkdir(parents=True, exist_ok=True)
    root.write_text("test CA presence marker", encoding="utf-8")


def test_round3_bug14_session_loss_preview_includes_current_entry_host(tmp_path: Path) -> None:
    current = ManagementPolicy(scope="lan", networks=["192.168.1.0/24", "192.168.2.0/24"])
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    losing = preview_management_change(
        current,
        target,
        session_source="192.168.1.50",
        session_kind="lan",
        entry_host="192.168.2.10:9443",
    )
    assert losing["losesSessionAccess"] is True
    assert losing["requiresConfirmation"] is True
    kept = preview_management_change(
        current,
        target,
        session_source="192.168.1.50",
        session_kind="lan",
        entry_host="192.168.1.10",
    )
    assert kept["losesSessionAccess"] is False
    assert kept["confirmationDigest"] != losing["confirmationDigest"]

    # API 路径：服务端从 Host 核实入口地址并纳入摘要。
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    _enable_management_tls(ws)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={
                "management": ManagementPolicy(
                    scope="lan", networks=["192.168.1.0/24", "192.168.2.0/24"]
                )
            }
        ),
    )
    cfg = load_config(ws)
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "management",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "lan",
                "address_family": "ipv4",
                "listen_host": "192.168.1.10",
                "listen_port": cfg.managerTlsPort,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("192.168.1.10", "192.168.2.10"),
                "tls_names": ("192.168.1.10", "192.168.2.10"),
                "allowed_sources": (
                    "192.168.1.0/24",
                    "192.168.2.0/24",
                ),
                "upstream_port": cfg.managerPort,
            }
        ],
    )
    write_route_manifest(ws, plan)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)
    headers = {
        "X-Forwarded-For": "192.168.1.50",
        "X-Forwarded-Proto": "https",
        "Authorization": f"Bearer {token}",
    }
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="https://192.168.2.10:9443",
        ) as client:
            res = client.post(
                "/api/visibility/management/preview",
                headers=headers,
                json={"target": {"scope": "lan", "networks": ["192.168.1.0/24"]}},
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["entryHost"] == "192.168.2.10"
            assert preview["losesSessionAccess"] is True
            assert preview["requiresConfirmation"] is True
    finally:
        reg.close()


def test_management_health_requires_explicit_success(tmp_path: Path) -> None:
    responses = [
        (b"<html>maintenance</html>", False), (b"", False), (b"{}", False),
        (b'{"ok":null}', False), (b'{"ok":"false"}', False), (b'{"ok":1}', False),
        (b'{"ok":false}', False), (b'{"ok":true}' + b' ' * 4096 + b'junk', False),
        (b'{"ok":true,"more":"' + b'x' * 5000 + b'"}', True),
        (b'{"ok":true}', True),
    ]

    class Handler(_HealthHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/9")
                self.end_headers()
                return
            body = responses[int(self.path[1:])][0]
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    adapter = StaticVisibilityGateway(ws, Config())
    server, port = _start_http(Handler)
    try:
        def probe(path):
            return adapter._run_target_probe(
                {"url": f"http://127.0.0.1:{port}/{path}", "expect_json_ok": True}
            )
        assert [probe(i) for i in range(len(responses))] == [ok for _, ok in responses]
        assert not probe("redirect")
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_socket_status_does_not_prove_withdrawal(monkeypatch) -> None:
    def unreachable(*args, **kwargs):
        raise TimeoutError()

    monkeypatch.setattr(socket, "create_connection", unreachable)
    assert not StaticVisibilityGateway._listener_closed("127.0.0.1", 41999)
    plan = compile_route_plan("ws", [_route_entry("abc", "abc", 28090, 21001)])
    assert _withdrawn_listeners_still_open(None, plan, compile_route_plan("ws", []))


def test_management_probe_ticket_is_single_use_and_bound_to_entry(tmp_path):
    from dataclasses import replace
    from local_webpage_access.visibility_manager import management_probe, consume_management_probe

    ws = Workspace(tmp_path)
    ws.ensure_workspace_dirs()
    host = "192.168.1.10:9443"
    ctx = ManagerRequestContext(
        client_host="127.0.0.1", host_header=host, method="GET", path="/api/health",
        forwarded_for="192.168.1.10", forwarded_proto="https",
    )
    with management_probe(ws, host) as auth:
        for bad in (replace(ctx, method="POST"), replace(ctx, path="/api/visibility"),
                    replace(ctx, host_header="192.168.1.20:9443"), replace(ctx, forwarded_proto="http"),
                    replace(ctx, forwarded_for="192.168.1.51")):
            assert not consume_management_probe(ws, bad, auth, 9443)
        assert consume_management_probe(ws, ctx, auth, 9443)
        assert not consume_management_probe(ws, ctx, auth, 9443)


def test_rollback_excludes_broader_sources_and_never_creates_management_on_first_failure():
    from local_webpage_access.visibility_apply import rollback_intersection, _probes_for_plan

    initial = _route_entry("app", "demo", 28090, 21001)
    old = compile_route_plan("ws", [{**initial, "allowed_sources": ("192.168.1.0/24",)}])
    narrow = compile_route_plan("ws", [{**initial, "allowed_sources": ("192.168.1.50/32",)}])
    assert not rollback_intersection(old, narrow, "ws").routes
    assert not _probes_for_plan(old, [{"url": "http://127.0.0.2:28090/demo/"}])
    manager = compile_route_plan("ws", [{
        "entry_id": "manager", "workspace_id": "ws", "scope": "management",
        "access_mode": "lan", "address_family": "ipv4", "listen_host": "192.168.1.10",
        "listen_port": 9443, "protocol": "https", "tls": "internal",
        "allowed_sources": ("192.168.1.0/24",), "upstream_port": 17800,
    }])
    assert not rollback_intersection(None, manager, "ws").routes
