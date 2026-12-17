"""第九轮 W06/W07 复查残留：双栈私网端口映射与特殊权限敏感文件扫描。"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from local_webpage_access import access as access_mod
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_routes as routes_mod
from local_webpage_access.config import (
    Config,
    PortPool,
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
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_publish import preflight_public_checks
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    set_instance_policy,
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


def _candidate() -> dict[str, Any]:
    return {
        "interface": "eth0",
        "address": "192.168.1.10",
        "prefixlen": 24,
        "network": "192.168.1.10/24",
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _dual_stack_snapshot() -> dict[str, Any]:
    return {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": "fd7a:115c:a1e0::8",
        "interfaceChecks": {
            "ipv4": {
                "address": "100.64.0.8",
                "owned": True,
                "interface": "tailscale0",
            },
            "ipv6": {
                "address": "fd7a:115c:a1e0::8",
                "owned": True,
                "interface": "tailscale0",
            },
        },
    }


def test_w06_b05_dual_stack_repeated_compile_is_idempotent_and_reuses_legacy_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        routes_mod, "is_port_in_use", lambda *_a, **_k: False
    )
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["tailscale"])
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=19100, end=19110),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        # 兼容旧版 instance:scope key：同一地址族应复用旧端口并收敛到新 key。
        legacy = {
            "demo:tailscale": {
                "port": 19102,
                "instance_id": "demo",
                "instance_identity": identity,
                "scope": "tailscale",
                "listen_host": "100.64.0.8",
            }
        }
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                ("visibility_private_gateway_ports", json.dumps(legacy)),
            )
        snapshot = _dual_stack_snapshot()
        first: list[tuple[str, int]] = []
        expected: list[tuple[str, int]] | None = None
        reservation_counts: list[int] = []
        for round_index in range(12):
            if round_index:
                reg.close()
                reg = Registry(ws.db_path)
                reg.open()
            plan = compile_workspace_routes_from_state(
                ws, cfg, reg, tailscale_snapshot=snapshot
            )
            routes = sorted(
                (r.address_family, int(r.listen_port))
                for r in plan.by_scope("private")
                if r.instance_id == "demo" and r.access_mode == "tailscale"
            )
            assert len(routes) == 2, routes
            assert len({port for _family, port in routes}) == 2
            if round_index == 0:
                first = routes
                by_family = dict(routes)
                assert by_family["ipv4"] == 19102, "旧版映射的 IPv4 端口应被复用"
                mapping = routes_mod._load_private_gateway_ports(reg)
                assert "demo:tailscale" not in mapping
                assert mapping["demo:tailscale:ipv4"]["port"] == 19102
                assert "demo:tailscale:ipv6" in mapping
                expected = routes
            assert routes == expected, f"第 {round_index + 1} 次编译端口漂移：{routes}"
            reserved = reg._fetchall(
                "SELECT * FROM visibility_reservations WHERE state = 'reserved' "
                "AND purpose = 'private_dedicated'"
            )
            reservation_counts.append(len(reserved))
        assert first == expected
        assert set(reservation_counts) == {2}, reservation_counts
    finally:
        reg.close()


@pytest.mark.parametrize("perm", [0o400, 0o444])
@pytest.mark.parametrize("nested", [False, True])
def test_w07_b10_unreadable_directory_metadata_reports_incomplete_not_pass(
    tmp_path: Path, perm: int, nested: bool
) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root 用户不受目录权限限制")
    ws, reg = _workspace(tmp_path / f"{perm}-{nested}")
    public_dir = ws.app_public("demo")
    target_dir = public_dir / "nested" if nested else public_dir
    try:
        _seed(reg, ws, "demo", private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        public_dir.mkdir(parents=True, exist_ok=True)
        target_dir.mkdir(parents=True, exist_ok=True)
        target_dir.joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        normal = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
        assert normal["sensitive_files"]["status"] == "fail"

        target_dir.chmod(perm)
        try:
            checks = {c["name"]: c for c in preflight_public_checks(ws, "demo")}
            assert checks["sensitive_files"]["status"] == "unknown", checks
            assert "扫描不完整" in checks["sensitive_files"]["message"]
        finally:
            target_dir.chmod(0o755)
    finally:
        for directory in (target_dir, public_dir):
            if directory.exists():
                directory.chmod(0o755)
        reg.close()


def test_p2_sync_visibility_model_routes_keeps_instance_lan_override_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg = _workspace(tmp_path)
    try:
        _seed(reg, ws, "demo", private=["lan"])
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], lanNetworks=["192.168.1.0/24"]
            ),
        )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22600, end=22620),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["10.9.0.0/24"],
                applicationDefault={"private": []},
            ),
        )
        evidence = [_candidate()]
        # 工作区级 10.9.0.0/24 与本机网卡不匹配，但实例级覆盖 192.168.1.0/24 匹配。
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: evidence)
        monkeypatch.setattr(
            "local_webpage_access.tailscale_network.cached_tls_snapshot",
            lambda: {"available": False, "state": "Stopped", "reason": "offline"},
        )
        monkeypatch.setattr("local_webpage_access.config.load_config", lambda _ws: cfg)
        monkeypatch.setattr(
            routes_mod, "is_port_in_use", lambda *_a, **_k: False
        )

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)
        captured: list[Any] = []
        monkeypatch.setattr(
            apply_mod,
            "apply_route_plan",
            lambda _gateway, plan: captured.append(plan)
            or {"ok": True, "status": "verified"},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert captured, "应生成并应用包含合法实例 LAN 覆盖的路由清单"
        lan_routes = [
            route
            for route in captured[0].routes
            if route.scope == "private"
            and route.instance_id == "demo"
            and route.access_mode == "lan"
        ]
        assert lan_routes, captured[0].warnings
        assert lan_routes[0].allowed_sources == ("192.168.1.0/24",)
    finally:
        reg.close()
