"""W01–W05 评审缺陷回归：BUG-01..BUG-14 修复验证。"""

from __future__ import annotations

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
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from tests.scripts._helpers import free_loopback_ports

from local_webpage_access.config import Config, PortPool, load_config, new_workspace_config_text
from local_webpage_access.config_edit import save_workspace_visibility
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.lifecycle import remove_instance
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
    apply_route_plan,
    read_apply_state,
    runtime_config_matches,
)
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_manager import (
    apply_management_change,
    preview_management_change,
)
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    InstanceVisibilityPolicy,
    ManagementPolicy,
    VisibilityBlockedError,
    VisibilityPolicyError,
    WorkspaceVisibilityPolicy,
    default_workspace_visibility,
)
from local_webpage_access.visibility_publish import (
    outlet_capability,
)
from local_webpage_access.visibility_routes import (
    RouteConflictError,
    RoutePlan,
    compile_route_plan,
    compile_workspace_plan,
    compile_workspace_routes_from_state,
    load_route_manifest,
    render_plan_config,
    render_private_routes,
    render_public_routes,
    write_route_manifest,
)
from local_webpage_access.visibility_service import (
    VisibilityServiceCode,
    precheck_update_visibility,
)
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_operations,
    set_instance_policy,
    source_identity_for,
)


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _seed(
    reg: Registry,
    ws: Workspace,
    iid: str,
    *,
    host_port: int,
    source_identity: str | None = "src",
    private: list[str] | None = None,
) -> InstanceManifest:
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
    ensure_instance_identity(
        reg, iid, source_identity=source_identity, default_private=list(private or [])
    )
    return manifest


# ---- BUG-03 / BUG-06 / BUG-07：路由编译与渲染 --------------------------------


def test_bug03_local_management_not_self_proxy_and_remote_is_distinct(tmp_path: Path) -> None:
    plan = compile_workspace_plan(
        "ws",
        management={
            "scope": "local",
            "listenHost": "127.0.0.1",
            "listenPort": 17800,
            "upstreamPort": 17800,
        },
        apps=[],
    )
    assert plan.by_scope("management") == []
    with pytest.raises(RouteConflictError, match="自反代"):
        compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "management",
                    "workspace_id": "ws",
                    "scope": "management",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 17800,
                    "protocol": "http",
                    "upstream_port": 17800,
                }
            ],
        )
    remote = compile_workspace_plan(
        "ws",
        management=[
            {
                "scope": "lan",
                "listenHost": "192.168.1.10",
                "listenPort": 9443,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("192.168.1.10",),
                "tls_names": ("192.168.1.10",),
                "allowed_sources": ("192.168.1.0/24",),
                "upstreamPort": 17800,
            }
        ],
        apps=[],
    )
    entry = remote.by_scope("management")[0]
    assert entry.listen_host == "192.168.1.10" and entry.listen_port == 9443
    assert entry.upstream_port == 17800
    text = render_plan_config(remote)
    assert "https://192.168.1.10:9443" in text
    assert "reverse_proxy 127.0.0.1:17800" in text
    assert "192.168.1.0/24" in text
    assert text.count("skip_install_trust") == 1
    assert text.count("auto_https disable_redirects") == 1
    deduplicated = render_plan_config(
        remote,
        global_options=["skip_install_trust", "auto_https disable_redirects"],
    )
    assert deduplicated.count("skip_install_trust") == 1
    assert deduplicated.count("auto_https disable_redirects") == 1


def _install_network_evidence(monkeypatch: pytest.MonkeyPatch) -> None:
    from local_webpage_access import visibility_sources

    class _Cand:
        def evidence(self) -> dict[str, Any]:
            return {
                "interface": "eth0",
                "address": "192.168.1.10",
                "medium": "ethernet",
                "prefixlen": 24,
                "network": "192.168.1.0/24",
                "source": "test",
                "trusted": True,
                "unavailableReason": None,
            }

    monkeypatch.setattr(visibility_sources, "lan_candidate_evidence", lambda candidates=None: [_Cand().evidence()])
    monkeypatch.setattr(
        visibility_sources,
        "source_interfaces_for_networks",
        lambda networks, candidates=None: {
            "authorizedNetworks": list(networks),
            "trustedInterfaces": ["192.168.1.0/24"],
            "matchingInterfaces": [
                {
                    "interface": "eth0",
                    "address": "192.168.1.10",
                    "network": "192.168.1.0/24",
                    "trusted": True,
                }
            ],
            "hasTrustedPath": True,
            "evidence": [],
            "unavailableReasons": [],
        },
    )
    monkeypatch.setattr(
        visibility_sources,
        "tailscale_path_evidence",
        lambda snapshot=None, **kw: visibility_sources.SourceDecision(
            allowed=True,
            scope="tailscale",
            reason="test",
            code="ok",
            evidence_source="test",
        ),
    )


def _tls_workspace(tmp_path: Path, scope: str = "lan") -> tuple[Workspace, Registry, Config]:
    root = tmp_path / f"ws-{scope}"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    policy = WorkspaceVisibilityPolicy(
        management=ManagementPolicy(scope=scope, networks=["192.168.1.0/24"] if scope == "lan" else []),
        applicationDefault=ApplicationDefaultPolicy(private=[]),
    )
    cfg = Config(
        staticGateway="caddy",
        gatewayTls="internal",
        portPool=PortPool(start=21000, end=21050),
        visibility=policy,
    )
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg, cfg


def test_bug06_private_routes_use_real_interface_source_restriction_and_dedicated_ports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_network_evidence(monkeypatch)
    from local_webpage_access.visibility_policy import ManagementPolicy as MP

    ws, reg, _cfg = _tls_workspace(tmp_path, "local")
    try:
        _seed(reg, ws, "alpha", host_port=21001, private=["lan", "tailscale"])
        _seed(reg, ws, "plain", host_port=21002, private=["lan"])
        # 同一实例同一别名同时授权 LAN+Tailscale，不得自身冲突
        policy = InstanceVisibilityPolicy(private=["lan", "tailscale"])
        reg_manifest = ws.app_manifest_path("alpha")
        manifest = InstanceManifest.load(reg_manifest)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "alpha"
        manifest.save(reg_manifest)
        reg.upsert_from_manifest(manifest)
        set_instance_policy(reg, "alpha", policy, expected_revision=1)
        set_instance_policy(
            reg, "plain", InstanceVisibilityPolicy(private=["lan"]), expected_revision=1
        )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=21100, end=21150),
            visibility=WorkspaceVisibilityPolicy(
                management=MP(scope="lan", networks=["192.168.1.0/24"]),
                applicationDefault=ApplicationDefaultPolicy(private=[]),
            ),
        )
        plan = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            tailscale_snapshot={"available": True, "state": "Running", "ipv4": "100.64.0.8"},
        )
        private = plan.by_scope("private")
        alpha = [r for r in private if r.instance_id == "alpha" and r.access_mode == "lan"][0]
        alpha_ts = [r for r in private if r.instance_id == "alpha" and r.access_mode == "tailscale"][0]
        assert alpha.listen_host == "192.168.1.10"
        assert alpha_ts.listen_host == "100.64.0.8"
        assert alpha.allowed_sources == ("192.168.1.0/24",)
        assert "100.64.0.0/10" in alpha_ts.allowed_sources
        plain = [r for r in private if r.instance_id == "plain"][0]
        assert plain.listen_host == "192.168.1.10"
        assert plain.listen_port != 21002
        assert plain.listen_port != alpha.listen_port
        assert plain.allowed_sources == ("192.168.1.0/24",)
        rendered = "\n".join(render_private_routes(plan))
        assert "remote_ip 192.168.1.0/24" in rendered
        assert "remote_ip 100.64.0.0/10" in rendered
        assert "reverse_proxy 127.0.0.1:21002" in rendered
        # 无别名私网入口不应只有 404 兜底
        plain_text = "\n".join(
            render_private_routes(
                compile_route_plan(plan.workspace_id, [plain])
            )
        )
        assert "reverse_proxy 127.0.0.1:21002" in plain_text
        assert "respond 403" in plain_text
    finally:
        reg.close()


def test_bug07_remote_management_uses_interface_ip_not_cidr_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_network_evidence(monkeypatch)
    ws, reg, cfg = _tls_workspace(tmp_path, "lan")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        entries = plan.by_scope("management")
        assert len(entries) == 1
        entry = entries[0]
        assert entry.listen_host == "192.168.1.10"
        assert entry.listen_port == cfg.managerTlsPort
        assert entry.upstream_port == cfg.managerPort
        assert entry.protocol == "https" and entry.tls == "internal"
        assert entry.allowed_sources == ("192.168.1.0/24",)
        assert entry.hosts == ("192.168.1.10",)
        assert "192.168.1.0/24" not in entry.hosts
        text = render_plan_config(plan)
        assert "https://192.168.1.10:9443" in text
        assert "bind 192.168.1.10" in text
        assert "remote_ip 192.168.1.0/24" in text
        assert "respond 403" in text
        # 明文远程管理被拒绝生成
        plain_cfg = cfg.model_copy(update={"gatewayTls": "off"})
        plain_plan = compile_workspace_routes_from_state(ws, plain_cfg, reg)
        assert plain_plan.by_scope("management") == []
        assert any("gatewayTls=internal" in warn for warn in plain_plan.warnings)
    finally:
        reg.close()


def test_bug04_public_render_uses_exclusive_handles_no_404_shadowing() -> None:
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
                "listen_port": 42000,
                "protocol": "http",
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    assert "http://:42000" in text
    assert "bind 127.0.0.1" in text
    # 反代必须在 handle 互斥块内，不能是顶层指令后跟无条件 handle 404
    assert "handle {\n\t\tvars lwa_instance_id `demo`\n\t\tvars lwa_instance_identity `id-demo`\n" in text
    handle_idx = text.index("handle {\n\t\tvars lwa_instance_id `demo`")
    assert "reverse_proxy 127.0.0.1:21001" in text[handle_idx:]
    assert "X-LWA-Route-Marker" in text[handle_idx:]
    assert "\n\treverse_proxy" not in text
    assert "respond 404" in text


def test_bug05_explicit_public_revoke_is_not_treated_as_keep(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(static_gateway="builtin"), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001, private=["lan"])
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        cfg = load_config(ws)
        cfg.visibility.outlet.enabled = True
        cfg.save(ws.config_path)
        cfg = load_config(ws)
        kept = compile_workspace_routes_from_state(ws, cfg, reg)
        assert len(kept.by_scope("public")) == 1
        cleared = compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            override_instance_id="demo",
            override_private=[],
            override_public=None,
            override_route_version=2,
        )
        assert cleared.by_scope("public") == []
        # 适配器目标策略无 public 也必须清空旧公网授权
        adapter = StaticVisibilityGateway(ws, cfg)
        route_plan = adapter._build_plan(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "route_version": 3,
                "target_policy": {"version": 1, "private": [], "public": None},
                "target_binding": None,
            }
        )
        assert route_plan.by_scope("public") == []
    finally:
        reg.close()


# ---- BUG-08 / BUG-09：静态站点与冷启动重算 ----------------------------------


def test_bug08_and_bug09_static_file_service_included_and_stale_manifest_ignored(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    public = ws.app_public("demo")
    public.mkdir(parents=True, exist_ok=True)
    (public / "index.html").write_text("<h1>static-ok</h1>", encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        from local_webpage_access.static_gateway import StaticGateway

        gw = StaticGateway(ws, cfg)
        # 旧残留清单声称存在别的公开/私有路由
        stale = compile_route_plan(
            "stale",
            [
                {
                    "entry_id": "private:lan:demo:stale",
                    "workspace_id": "stale",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 8080,
                    "protocol": "http",
                    "upstream_port": 21001,
                    "instance_id": "demo",
                    "instance_identity": "x",
                    "aliases": ("stale",),
                }
            ],
        )
        write_route_manifest(ws, stale)
        text = gw._assemble_main_config()
        assert "file_server" in text
        assert str(public) in text
        # 无显式 Host 的 local 静态站也使用无主机名站点地址，localhost 与
        # 127.0.0.1 均可命中；socket 仍由 bind 收敛到回环地址。
        assert "http://:21001" in text
        assert "bind 127.0.0.1" in text
        assert "/stale/" not in text
        assert "127.0.0.1:8080" not in text
        assert stale.digest_marker() not in text
    finally:
        reg.close()


# ---- 新模型别名与静态停用收敛 ------------------------------------------------


def test_visibility_alias_saves_before_apply_and_restores_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.path_alias import set_instance_path_alias

    root = tmp_path / "alias-ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        manifest.static.routeMode = "name"
        manifest.static.routeHost = "old"
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        ws.app_gateway_config("demo").write_text("old\n", encoding="utf-8")
        observed: list[str | None] = []

        def apply_latest(self: Any) -> dict[str, Any]:
            current = InstanceManifest.load(ws.app_manifest_path("demo"))
            observed.append(current.static.routeHost if current.static else None)
            return {"applied": True}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", apply_latest)
        result = set_instance_path_alias(
            ws, load_config(ws), reg, "demo", "new", skip_compat_check=True
        )
        assert result.alias == "new" and result.gateway_reloaded is True
        assert observed == ["new"]

        def fail_new_then_restore(self: Any) -> dict[str, Any]:
            current = InstanceManifest.load(ws.app_manifest_path("demo"))
            value = current.static.routeHost if current.static else None
            observed.append(value)
            if value == "next":
                raise RuntimeError("injected alias apply failure")
            return {"applied": True}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", fail_new_then_restore)
        with pytest.raises(RuntimeError, match="injected alias apply failure"):
            set_instance_path_alias(
                ws, load_config(ws), reg, "demo", "next", skip_compat_check=True
            )
        restored = InstanceManifest.load(ws.app_manifest_path("demo"))
        assert restored.static is not None and restored.static.routeHost == "new"
        assert reg.get_static_site("demo")["route_host"] == "new"  # type: ignore[index]
        assert observed[-2:] == ["next", "new"]

        from local_webpage_access.errors import RecognitionError
        import local_webpage_access.path_alias as alias_mod

        def fail_live(*args: Any, **kwargs: Any) -> Any:
            raise RecognitionError("injected live verification failure", kind="content")

        monkeypatch.setattr(alias_mod, "verify_alias_live", fail_live)
        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", apply_latest)
        with pytest.raises(RecognitionError, match="injected live verification failure"):
            set_instance_path_alias(ws, load_config(ws), reg, "demo", "live-fail")
        restored_live = InstanceManifest.load(ws.app_manifest_path("demo"))
        assert restored_live.static is not None and restored_live.static.routeHost == "new"
        assert restored_live.desiredAlias == "live-fail"
        assert reg.get_static_site("demo")["route_host"] == "new"  # type: ignore[index]
        assert observed[-2:] == ["live-fail", "new"]
    finally:
        reg.close()


def test_disabled_static_instance_is_not_compiled_back_into_routes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = Workspace(tmp_path / "disabled-ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        manifest.static.enabled = False
        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        plan = compile_workspace_routes_from_state(ws, load_config(ws), reg)
        assert plan.by_scope("local") == []
        assert "21001" not in render_plan_config(plan)

        from local_webpage_access.static_gateway import StaticGateway

        gateway = StaticGateway(ws, load_config(ws))
        gateway.generate_site_config("demo", 21001, ws.app_public("demo"))

        def sync_without_disabled(self: Any) -> dict[str, Any]:
            latest = compile_workspace_routes_from_state(ws, load_config(ws), reg)
            assert latest.by_scope("local") == []
            write_route_manifest(ws, latest)
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", sync_without_disabled)
        gateway.disable("demo")
        assert load_route_manifest(ws).by_scope("local") == []  # type: ignore[union-attr]
    finally:
        reg.close()


# ---- BUG-10 / BUG-11：回滚交集与运行配置核实 ---------------------------------


class _FakeStatic:
    def __init__(self, root: Path) -> None:
        self.ws = Workspace(root)
        self.config = Config(
            staticGateway="caddy",
            portPool=PortPool(start=22000, end=22050),
            visibility=default_workspace_visibility(),
        )
        self.main_config_path = lambda: self.ws.static_gateway / "Caddyfile"
        self._main = self.main_config_path()
        self.reloads = 0

    def detect_backend(self) -> str:
        return "caddy"

    def inspect_caddy_owner(self) -> dict:
        return {
            "owner": "lwa_service_user",
            "workspace_match": True,
            "admin_alive": True,
            "pid": None,
        }

    def _admin_base_url(self) -> str:
        return "http://127.0.0.1:19999"


def _current_runtime(gw: Any) -> dict[str, str]:
    text = gw._main.read_text(encoding="utf-8")
    marker = "# visibility-plan:"
    for line in text.splitlines():
        if line.startswith(marker):
            return {"digest": line.removeprefix(marker).strip()}
    return {}


def _route_plan(entries: list[dict[str, Any]]) -> RoutePlan:
    return compile_route_plan("ws", entries)


def _private_entry(entry_id: str, alias: str, upstream: int = 21001, **kw: Any) -> dict[str, Any]:
    return {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": "private",
        "access_mode": "lan",
        "address_family": "ipv4",
        "listen_host": "127.0.0.1",
        "listen_port": 8080,
        "protocol": "http",
        "upstream_port": upstream,
        "instance_id": entry_id,
        "instance_identity": f"id-{entry_id}",
        "aliases": (alias,),
        **kw,
    }


def test_bug10_validation_failure_removes_revoked_route_and_adapter_rollback_never_resurrects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    prev = _route_plan(
        [_private_entry("keep", "keepa"), _private_entry("old", "revoked", upstream=21002)]
    )
    apply_route_plan(
        gw,
        prev,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": prev.digest()},
        listener_verifier=lambda p: True,
    )
    new = _route_plan([_private_entry("keep", "keepa")])

    calls = {"n": 0}

    def validator(path: Path, text: str) -> bool:
        calls["n"] += 1
        return calls["n"] != 1  # 仅让新候选校验失败；回滚子集应可通过并移除旧授权路由

    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            new,
            validator=validator,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: _current_runtime(gw),
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "validate" and exc.value.rolled_back is True
    text = gw._main.read_text(encoding="utf-8")
    assert "/keepa/" in text and "/revoked/" not in text
    state = read_apply_state(gw.ws)
    assert state["status"] == "rolled_back"
    assert "/revoked/" not in json.dumps(state.get("applied_plan") or {})

    # 适配器 rollback 只应回滚授权交集，不能整份重放旧清单
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    applied: list[RoutePlan] = []
    monkeypatch.setattr(
        adapter_mod,
        "apply_route_plan",
        lambda static, plan, **kw: applied.append(plan) or {"ok": True},
    )
    adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    adapter.ws = gw.ws
    adapter.static = gw
    adapter.config = gw.config
    adapter._previous = {"op": prev}
    adapter._applied = {"op": new}
    adapter.rollback_visibility({"operation_id": "op"})
    assert len(applied) == 1
    assert [r.entry_id for r in applied[-1].routes] == ["keep"]
    assert "/revoked/" not in render_plan_config(applied[-1])


def test_bug11_structured_runtime_verification_rejects_extra_listener_and_reports_probe_truth(
    tmp_path: Path,
) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    plan = _route_plan([_private_entry("app", "alpha")])
    result = apply_route_plan(
        gw,
        plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: True,
    )
    assert result["targetsVerified"] is False
    assert result["probesRun"] == 0

    result2 = apply_route_plan(
        _FakeStatic(tmp_path / "ws2"),
        plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"_lwa_plan_digest": plan.digest()},
        listener_verifier=lambda p: True,
        target_probes=[{"url": "http://127.0.0.1:8080/other/"}],
        probe_runner=lambda probe: True,
    )
    assert result2["targetsVerified"] is False
    assert result2["unverifiedRoutes"]

    # 真实 Caddy JSON 结构：额外监听/错误上游/缺失别名都必须拒绝
    actual = {
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": ["127.0.0.1:8080", "127.0.0.1:22123"],
                        "routes": [
                            {
                                "match": [{"path": ["/alpha/*"]}, {"path": ["/alpha"]}],
                                "handle": [
                                    {
                                        "handler": "vars",
                                        "lwa_instance_id": "app",
                                        "lwa_instance_identity": "id-app",
                                    },
                                    {
                                        "handler": "reverse_proxy",
                                        "upstreams": [{"dial": "127.0.0.1:21001"}],
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        }
    }
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is False and "多余监听" in detail
    bad_upstream = json.loads(json.dumps(actual))
    bad_upstream["apps"]["http"]["servers"]["srv0"]["listen"] = ["127.0.0.1:8080"]
    bad_upstream["apps"]["http"]["servers"]["srv0"]["routes"][0]["handle"][1]["upstreams"][0]["dial"] = "127.0.0.1:9999"
    ok, detail = runtime_config_matches(bad_upstream, plan)
    assert ok is False and "上游不匹配" in detail
    # 摘要匹配但结构化内容错误不得走捷径
    bad_upstream["_lwa_plan_digest"] = plan.digest()
    ok, _ = runtime_config_matches(bad_upstream, plan)
    assert ok is False


# ---- BUG-12：builtin 能力误判 ------------------------------------------------


def test_bug12_builtin_and_production_gateway_capability_fail_closed() -> None:
    vis = default_workspace_visibility()
    builtin = Config(staticGateway="builtin", visibility=vis)
    prod_gw = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
    cap = outlet_capability(builtin, gateway=prod_gw, caddy_bin=False)
    assert cap["ready"] is False
    assert cap["caddyAvailable"] is False
    assert cap["restricted"] is True
    assert any("gateway switch caddy" in reason for reason in cap["reasons"])
    assert cap["steps"]
    caddy_cfg = Config(staticGateway="caddy", visibility=vis)
    cap2 = outlet_capability(caddy_cfg, gateway=prod_gw, caddy_bin=False)
    assert cap2["ready"] is False and cap2["caddyAvailable"] is False

    class Fake:
        def apply_visibility(self, plan: dict) -> dict:
            return {"applied": True}

    cap3 = outlet_capability(caddy_cfg, gateway=Fake(), caddy_bin=False)
    assert cap3["ready"] is True


# ---- BUG-01：daemon 每次导入读取最新可见范围策略 ------------------------------


def test_bug01_daemon_reloads_latest_policy_and_fails_closed_on_bad_config(tmp_path: Path) -> None:
    from local_webpage_access import daemon as daemon_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    base_text = new_workspace_config_text(static_gateway="builtin")
    ws.config_path.write_text(base_text, encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        stale_cfg = load_config(ws)
        z1 = tmp_path / "one.zip"
        with zipfile.ZipFile(z1, "w") as zf:
            zf.writestr("readme.txt", "unknown1")
        s1 = daemon_mod.process_zip(ws, stale_cfg, reg, z1)
        assert s1["instance_id"]
        assert get_instance_state(reg, s1["instance_id"])["private_scope"] == []
        # 修改磁盘配置为默认私网 lan；继续用旧 config 对象调用也必须读到新策略
        new_text = base_text.replace(
            "  applicationDefault:\n    private: []",
            "  applicationDefault:\n    private:\n      - lan",
        )
        ws.config_path.write_text(new_text, encoding="utf-8")
        z2 = tmp_path / "two.zip"
        with zipfile.ZipFile(z2, "w") as zf:
            zf.writestr("readme.txt", "unknown2")
        s2 = daemon_mod.process_zip(ws, stale_cfg, reg, z2)
        assert s2["instance_id"]
        assert get_instance_state(reg, s2["instance_id"])["private_scope"] == ["lan"]
        # 配置损坏 fail-closed：拒绝导入、不新增实例
        ws.config_path.write_text("visibility: [unclosed\n", encoding="utf-8")
        before = len(reg.list_instances())
        z3 = tmp_path / "three.zip"
        with zipfile.ZipFile(z3, "w") as zf:
            zf.writestr("readme.txt", "unknown3")
        s3 = daemon_mod.process_zip(ws, stale_cfg, reg, z3)
        assert s3["action"] == "failed" and s3["instance_id"] is None
        assert len(reg.list_instances()) == before
    finally:
        reg.close()


def test_daemon_caddy_import_applies_routes_and_surfaces_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import daemon as daemon_mod
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    calls = 0

    def sync(self: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"ok": True, "status": "verified"}

    monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
    monkeypatch.setattr(StaticVisibilityGateway, "sync_workspace_routes", sync)
    archive = tmp_path / "pending.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("readme.txt", "unknown")
    try:
        summary = daemon_mod.process_zip(ws, load_config(ws), reg, archive)
        assert summary["action"] == "pending"
        assert calls == 1

        monkeypatch.setattr(
            StaticVisibilityGateway,
            "sync_workspace_routes",
            lambda self: (_ for _ in ()).throw(RuntimeError("injected inbox sync failure")),
        )
        second = tmp_path / "pending-2.zip"
        with zipfile.ZipFile(second, "w") as zf:
            zf.writestr("readme.txt", "unknown-2")
        failed = daemon_mod.process_zip(ws, load_config(ws), reg, second)
        assert failed["action"] == "imported"
        assert "路由应用失败" in failed["note"]
    finally:
        reg.close()


# ---- BUG-02：迁移记录来源身份，缺身份暂停公开复核 ---------------------------


def test_bug02_migration_records_source_identity_and_missing_source_requires_review(
    tmp_path: Path,
) -> None:
    from local_webpage_access.visibility_migration import execute_migration, preview_migration

    ws = Workspace(tmp_path / "legacy")
    ws.ensure_workspace_dirs()
    album_port, mystery_port, manager_port = free_loopback_ports(3)
    ws.config_path.write_text(
        "staticGateway: builtin\n"
        f"managerPort: {manager_port}\n"
        "managerHost: 0.0.0.0\n"
        "instanceBindHost: 0.0.0.0\n",
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        original = ws.app_original_zip("album")
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(b"zipdata")
        known = InstanceManifest(
            id="album",
            name="Album",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=album_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
            sourceKind="zip",
            sourceZipPath=str(original),
        )
        known.save(ws.app_manifest_path("album"))
        reg.upsert_from_manifest(known)
        unknown = InstanceManifest(
            id="mystery",
            name="Mystery",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=mystery_port),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
            sourceKind="zip",
        )
        unknown.save(ws.app_manifest_path("mystery"))
        reg.upsert_from_manifest(unknown)
    finally:
        reg.close()
    preview = preview_migration(ws)
    by_id = {p["instanceId"]: p for p in preview["projects"]}
    assert by_id["album"]["sourceIdentityKnown"] is True
    assert by_id["mystery"]["sourceIdentityKnown"] is False
    execute_migration(
        ws,
        preview_digest=preview["confirmationDigest"],
        stop_old=lambda info: True,
        migrate_project=lambda project: None,
        rebuild_project=lambda project: None,
        start_new=lambda info: True,
        verify_project=lambda project: True,
        confirm_source_review=True,
    )
    reg = Registry(ws.db_path)
    reg.open()
    try:
        expected = source_identity_for("zip", path=str(original))
        album_state = get_instance_state(reg, "album")
        assert album_state["source_identity"] == expected
        assert album_state["public_mode"] is None
        mystery_state = get_instance_state(reg, "mystery")
        assert mystery_state["source_identity"] is None
        assert mystery_state["operation_stage"] == "review_required"
        assert any(
            op["kind"] == "visibility.review" and op["instance_id"] == "mystery"
            for op in list_operations(reg, instance_id="mystery")
        )
        # 迁移后首次换源仍需两次确认；同源更新不触发换源确认
        set_instance_policy(
            reg,
            "album",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 20050},
        )
        same = precheck_update_visibility(reg, "album", expected)
        assert same["public"] is True and same["source_changed"] is False
        with pytest.raises(VisibilityBlockedError) as exc:
            precheck_update_visibility(reg, "album", "new-source")
        assert exc.value.code == VisibilityServiceCode.SOURCE_CHANGE_CONFIRM
        changed = precheck_update_visibility(
            reg,
            "album",
            "new-source",
            source_change_confirmed=True,
            continue_public_confirmed=True,
        )
        assert changed["source_changed"] is True
        # 缺少来源身份的公开实例：更新时暂停公网并要求复核
        set_instance_policy(
            reg,
            "mystery",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            expected_revision=1,
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 20051},
        )
        with pytest.raises(VisibilityBlockedError) as exc2:
            precheck_update_visibility(reg, "mystery", "new-source")
        assert exc2.value.code == VisibilityServiceCode.REVIEW_REQUIRED
        assert get_instance_state(reg, "mystery")["public_mode"] is None
    finally:
        reg.close()


# ---- BUG-13：管理面实际应用/核实/回滚 ---------------------------------------


def test_bug13_management_apply_uses_gateway_and_rolls_back_config_on_failure(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    cfg.gatewayTls = "internal"
    cfg.staticGateway = "caddy"
    cfg.save(ws.config_path)
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root_cert = caddy_root_cert_path(ws)
    root_cert.parent.mkdir(parents=True, exist_ok=True)
    root_cert.write_text("test CA presence marker", encoding="utf-8")
    cfg = load_config(ws)
    target = {"scope": "lan", "networks": ["192.168.1.0/24"]}
    digest = preview_management_change(cfg.visibility.management, target)["confirmationDigest"]

    class GoodGateway:
        calls: list[Any]

        def __init__(self) -> None:
            self.calls = []

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls.append(target_policy)
            return {
                "applied": True,
                "newEntryVerified": True,
                "oldEntryCleanup": "verified_removed",
                "planDigest": "digest",
            }

    good = GoodGateway()
    result = apply_management_change(
        ws, target, preview_digest=digest, confirmed=True, gateway=good
    )
    assert result["newEntryVerified"] is True and result["gatewayApplied"] is True
    assert result["oldEntryCleanup"] == "verified_removed"
    assert load_config(ws).visibility.management.scope == "lan"
    assert len(good.calls) == 1

    # 失败：回滚配置并尽力恢复旧路由
    digest2 = preview_management_change(
        load_config(ws).visibility.management, {"scope": "local"}
    )["confirmationDigest"]

    class BadGateway:
        def __init__(self) -> None:
            self.calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("simulated apply failure")
            return {"applied": True, "newEntryVerified": True}

    bad = BadGateway()
    with pytest.raises(VisibilityPolicyError, match="回滚"):
        apply_management_change(
            ws, {"scope": "local"}, preview_digest=digest2, confirmed=True, gateway=bad
        )
    assert load_config(ws).visibility.management.scope == "lan"
    assert bad.calls == 2  # 新应用失败后尝试恢复旧管理路由
    # 低层无网关调用仍不得谎报已核实
    direct = apply_management_change(
        ws,
        {"scope": "local"},
        preview_digest=digest2,
        confirmed=True,
    )
    assert direct["newEntryVerified"] is False
    assert direct["gatewayApplied"] is False


# ---- BUG-14：服务端核验会话与前端不自报身份 --------------------------------


def test_bug14_ui_payload_has_no_self_declared_session_and_remote_apply_uses_server_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 前端：预览与确认请求体不得携带 sessionSource/sessionKind
    node_script = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert');
const appBody = fs.readFileSync(process.argv[1], 'utf8');
const calls = [];
const context = { window: { __LWA_TEST_HOOKS__: {} }, console, navigator: {} };
vm.runInNewContext(appBody, context);
let root;
context.window.LWA.createManagerApp(
  { createApp: c => { root = c; return {}; } },
  { fetch: (path, opts) => {
      calls.push({ path, body: opts && opts.body ? JSON.parse(opts.body) : null });
      if (path.endsWith('/preview')) {
        return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, preview: {
          confirmationDigest: 'd', target: { scope: 'lan', networks: ['192.168.1.0/24'] },
          losesSessionAccess: true, requiresConfirmation: true,
        }})});
      }
      return Promise.resolve({ ok: true, json: () => Promise.resolve({ ok: true, sessionLost: true }) });
  }}
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = () => {};
state.loadVisibility = () => Promise.resolve();
(async () => {
  state.visibility.management.scope = 'lan';
  state.visibility.management.networksText = '192.168.1.0/24';
  await root.methods.visibilityPreviewManagement.call(state);
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.length, 2);
  for (const c of calls) {
    assert.ok(c.body);
    assert.strictEqual(c.body.sessionSource, undefined);
    assert.strictEqual(c.body.sessionKind, undefined);
  }
})().catch(e => { console.error(e); process.exitCode = 1; });
"""
    app_js = Path(__file__).resolve().parents[2] / "src" / "local_webpage_access" / "manager_static" / "app.js"
    subprocess.run(["node", "-e", node_script, str(app_js)], check=True)

    # 后端：远程会话请求体自报 local 无效，预览/确认使用同一服务端身份
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token

    root = tmp_path / "remote-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    save_workspace_visibility(
        ws,
        cfg.visibility.model_copy(
            update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
        ),
    )
    cfg = load_config(ws)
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
    from local_webpage_access.visibility_apply import state_path

    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": ready_plan.digest()}),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    app = create_app(ws, cfg, reg, token=token)

    class _Fake:
        def __init__(self) -> None:
            self.calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            return {
                "applied": True,
                "newEntryVerified": True,
                "oldEntryCleanup": "verified_removed",
            }

    fake = _Fake()
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: fake)
    headers = {
        "X-Forwarded-For": "192.168.1.50",
        "X-Forwarded-Proto": "https",
        "Authorization": f"Bearer {token}",
    }
    try:
        with TestClient(
            app, client=("127.0.0.1", 45678), base_url="https://192.168.1.10:9443"
        ) as client:
            res = client.post(
                "/api/visibility/management/preview",
                headers=headers,
                json={
                    "target": {"scope": "local"},
                    "sessionSource": "127.0.0.1",
                    "sessionKind": "local",
                },
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["losesSessionAccess"] is True
            res2 = client.post(
                "/api/visibility/management/apply",
                headers=headers,
                json={
                    "target": {"scope": "local"},
                    "previewDigest": preview["confirmationDigest"],
                    "confirmed": True,
                    "sessionSource": "127.0.0.1",
                    "sessionKind": "local",
                },
            )
            assert res2.status_code == 200, res2.text
            body = res2.json()
            assert body["sessionLost"] is True and body["gatewayApplied"] is True
            assert fake.calls == 1
    finally:
        reg.close()


# ---- 真实隔离 Caddy：公网/静态/管理 HTTPS 渲染与结构化核实 ------------------


class _Handler(BaseHTTPRequestHandler):
    marker = "UPSTREAM_OK"

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/api/health":
            body = b'{"ok": true}'
        else:
            body = f"{self.marker}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A002
        return


def _start_upstream() -> tuple[ThreadingHTTPServer, int]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = int(server.server_address[1])
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, port


def _get(url: str, *, insecure: bool = False) -> tuple[int, str]:
    ctx = None
    if insecure:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(url, timeout=3, context=ctx) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_real_isolated_caddy_public_static_and_management_tls(tmp_path: Path) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    upstream, upstream_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        admin_port = _free_port()
        static_port = _free_port()
        pub_port = _free_port()
        mgmt_port = _free_port()
        while len({admin_port, static_port, pub_port, mgmt_port}) < 4:
            admin_port = _free_port()
        root = tmp_path / "site"
        root.mkdir()
        (root / "index.html").write_text("STATIC_FILE_OK", encoding="utf-8")
        ws = Workspace(tmp_path / "caddy-ws")
        ws.ensure_workspace_dirs()
        plan = compile_route_plan(
            "ws-real",
            [
                {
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
                    "instance_identity": "id",
                    "serve": "static",
                    "root": str(root),
                },
                {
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
                    "instance_identity": "id",
                },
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
                    "allowed_sources": ("127.0.0.0/8",),
                    "tls_names": ("127.0.0.1",),
                },
            ],
        )
        main = ws.static_gateway / "Caddyfile"
        main.parent.mkdir(parents=True, exist_ok=True)
        main.write_text(
            render_plan_config(plan, admin_port=admin_port),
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
        proc = subprocess.Popen(
            ["caddy", "run", "--config", str(main), "--adapter", "caddyfile"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=env,
        )
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                time.sleep(0.1)
        else:
            pytest.fail("isolated caddy admin did not start")
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        class AdapterStatic:
            def __init__(self) -> None:
                self.ws = ws
                self.config = load_config(ws)

            def detect_backend(self) -> str:
                return "caddy"

            def main_config_path(self) -> Path:
                return main

            def _admin_base_url(self) -> str:
                return f"http://127.0.0.1:{admin_port}"

            def inspect_caddy_owner(self) -> dict:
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

        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        ws.run.mkdir(parents=True, exist_ok=True)
        (ws.run / "admin-port").write_text(f"{admin_port}\n", encoding="utf-8")
        adapter.ws = ws
        adapter.config = load_config(ws)
        adapter.config.gatewayTls = "internal"
        adapter.static = AdapterStatic()
        adapter.static.config.gatewayTls = "internal"
        applied = adapter._apply_with_probes(plan)
        assert applied["ok"] is True
        assert applied["probesRun"] == 3, applied["probesRun"]
        assert applied["unverifiedRoutes"] == [], applied["unverifiedRoutes"]
        assert applied["targetsVerified"] is True, applied["targetsVerified"]
        ok, detail = runtime_config_matches(loaded, plan)
        assert ok is True, detail
        status, body = _get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "STATIC_FILE_OK" in body
        status, body = _get(f"http://127.0.0.1:{pub_port}/anything")
        assert status == 200 and "UPSTREAM_OK" in body
        request = urllib.request.Request(
            f"http://127.0.0.1:{pub_port}/anything",
            headers={"Host": "public.example"},
        )
        with urllib.request.urlopen(request, timeout=3) as public_response:
            public_body = public_response.read().decode("utf-8", "replace")
            assert public_response.status == 200
        assert "UPSTREAM_OK" in public_body
        # 管理入口 HTTPS + 来源限制 + 证书 SAN 含监听 IP（内部证书签发需短暂等待）
        deadline = time.monotonic() + 5
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                status, body = _get(f"https://127.0.0.1:{mgmt_port}/", insecure=True)
                break
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                time.sleep(0.15)
        else:
            pytest.fail(f"management TLS endpoint not ready: {last_error}")
        assert status == 200 and "UPSTREAM_OK" in body
        cert = StaticVisibilityGateway._probe_tls_certificate("127.0.0.1", mgmt_port)
        assert cert["ok"] is True, cert
        assert "127.0.0.1" in cert["sans"]
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        upstream.shutdown()
        upstream.server_close()


# ---- 定时审查补漏：核实失败、回滚与真实入口守卫 -----------------------------


def test_apply_policy_fails_closed_when_gateway_has_no_verify_capability(tmp_path: Path) -> None:
    from local_webpage_access.visibility_service import apply_policy_change, preview_instance_policy

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)

        class ApplyOnlyGateway:
            def apply_visibility(self, plan: dict) -> dict:
                return {"ok": True, "applied": True}

        gateway = ApplyOnlyGateway()
        target = InstanceVisibilityPolicy(private=["lan"])
        preview = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
        with pytest.raises(VisibilityBlockedError, match="核实"):
            apply_policy_change(
                reg,
                "demo",
                target,
                gateway=gateway,
                config=cfg,
                preview_digest=preview["confirmation_digest"],
                operation_id="op-no-verify",
            )
        assert get_instance_state(reg, "demo")["private_scope"] == []
        operations = list_operations(reg, instance_id="demo")
        operation = next(op for op in operations if op["operation_id"] == "op-no-verify")
        assert operation["status"] in {"failed", "rejected", "rolled_back"}
    finally:
        reg.close()


def test_runtime_generic_and_text_configs_fail_closed_for_empty_plan() -> None:
    empty = RoutePlan(workspace_id="ws", routes=())
    ok, _ = runtime_config_matches({"stale": {"listen": ["127.0.0.1:41000"]}}, empty)
    assert ok is False
    ok, _ = runtime_config_matches(f"# {empty.digest_marker()}\n:41000 {{ respond `old` }}", empty)
    assert ok is False
    ok, detail = runtime_config_matches({"apps": {"http": {"servers": {}}}}, empty)
    assert ok is True, detail


def test_real_adapter_builds_target_probes_and_requires_target_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        cfg = load_config(ws)
        adapter = StaticVisibilityGateway(ws, cfg)
        captured: dict[str, Any] = {}

        def fake_apply(static: Any, route_plan: RoutePlan, **kwargs: Any) -> dict:
            probes = list(kwargs.get("target_probes") or [])
            captured["probes"] = probes
            from local_webpage_access.visibility_apply import state_path

            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": route_plan.digest()}),
                encoding="utf-8",
            )
            return {"ok": True, "targetsVerified": bool(probes)}

        monkeypatch.setattr(adapter_mod, "apply_route_plan", fake_apply)
        result = adapter.apply_visibility(
            {
                "operation_id": "op-probes",
                "instance_id": "demo",
                "route_version": 2,
                "target_policy": {
                    "version": 1,
                    "private": [],
                    "public": {"mode": "loopback", "protocol": "http"},
                },
                "target_binding": {
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 42000,
                },
            }
        )
        assert captured["probes"]
        assert all(probe.get("url") for probe in captured["probes"])
        result["targetsVerified"] = False
        assert adapter.verify_visibility({"operation_id": "op-probes"}, result)["ok"] is False
        result["targetsVerified"] = True
        assert adapter.verify_visibility({"operation_id": "op-probes"}, result)["ok"] is True
    finally:
        reg.close()


def test_rollback_rechecks_runtime_and_marks_unknown_on_mismatch(tmp_path: Path) -> None:
    gw = _FakeStatic(tmp_path / "ws")
    gw.ws.ensure_workspace_dirs()
    previous = _route_plan([_private_entry("app", "alpha")])
    apply_route_plan(
        gw,
        previous,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"digest": previous.digest()},
        listener_verifier=lambda p: True,
    )
    target = _route_plan([_private_entry("app", "beta")])
    with pytest.raises(GatewayApplyError) as exc:
        apply_route_plan(
            gw,
            target,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"digest": "stale-runtime"},
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "rollback_failed"
    state = read_apply_state(gw.ws)
    assert state is not None
    assert state["status"] == "unknown"
    assert state["block_reuse"] is True


def test_management_change_requires_tls_readiness_before_writing(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    digest = preview_management_change(cfg.visibility.management, target)["confirmationDigest"]

    class Gateway:
        calls = 0

        def apply_management_route(self, *, target_policy=None) -> dict:
            self.calls += 1
            return {"applied": True, "newEntryVerified": True}

    gateway = Gateway()
    with pytest.raises(VisibilityPolicyError, match="HTTPS|TLS|内部 CA"):
        apply_management_change(
            ws, target, preview_digest=digest, confirmed=True, gateway=gateway
        )
    assert load_config(ws).visibility.management.scope == "local"
    assert gateway.calls == 0


def test_remote_manager_guard_requires_ready_route_and_authorized_host(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.visibility_apply import state_path

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    cfg = load_config(ws)
    cfg.visibility = cfg.visibility.model_copy(
        update={"management": ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])}
    )
    cfg.gatewayTls = "internal"
    cfg.save(ws.config_path)
    cfg = load_config(ws)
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
            app, client=("127.0.0.1", 45678), base_url="https://192.168.1.10:9443"
        ) as client:
            response = client.get("/api/visibility", headers=headers)
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "management_route_not_ready"

            plan = compile_workspace_plan(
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
            write_route_manifest(ws, plan)
            state_path(ws).write_text(
                json.dumps({"status": "verified", "applied_digest": plan.digest()}),
                encoding="utf-8",
            )
            response = client.get("/api/visibility", headers=headers)
            assert response.status_code == 200, response.text
            response = client.get(
                "/api/visibility", headers={**headers, "Host": "evil.example:9443"}
            )
            assert response.status_code == 403
            assert response.json()["error"]["code"] == "host_mismatch"
    finally:
        reg.close()


def test_host_change_withdraw_failure_marks_unknown_and_blocks_reuse(tmp_path: Path) -> None:
    from local_webpage_access.visibility_service import verify_workspace_host
    from local_webpage_access.visibility_store import bind_workspace_host

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        bind_workspace_host(reg, "host-a")

        class FailingGateway:
            def __init__(self) -> None:
                self.calls = 0

            def sync_workspace_routes(self) -> dict:
                self.calls += 1
                if self.calls == 1:
                    raise RuntimeError("simulated withdraw failure")
                return {"applied": True}

        gateway = FailingGateway()
        result = verify_workspace_host(
            reg,
            host_identity="host-b",
            workspace=ws,
            config=load_config(ws),
            gateway=gateway,
        )
        assert result["restored"] is True
        assert result["routesWithdrawn"] is False
        state = read_apply_state(ws)
        assert state is not None
        assert state["status"] == "unknown"
        assert state["block_reuse"] is True

        retried = verify_workspace_host(
            reg,
            host_identity="host-b",
            workspace=ws,
            config=load_config(ws),
            gateway=gateway,
        )
        assert gateway.calls == 2
        assert retried["withdrawRetried"] is True
        assert retried["routesWithdrawn"] is True
        assert read_apply_state(ws)["stage"] == "withdraw_retry"  # type: ignore[index]
    finally:
        reg.close()


def test_workspace_restore_replaces_identity_and_discards_public_on_host_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.workspace_migrate import MigrateSnapshot, restore_instances

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(static_gateway="builtin"), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        old = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        bind = reg.get_or_create_workspace_id()
        assert bind
        from local_webpage_access.visibility_store import WORKSPACE_HOST_KEY

        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (WORKSPACE_HOST_KEY, "host-a"),
            )
        monkeypatch.setattr(
            "local_webpage_access.visibility_store.current_host_identity", lambda: "host-b"
        )
        started = restore_instances(ws, load_config(ws), reg, MigrateSnapshot())
        assert started == []
        current = get_instance_state(reg, "demo")
        assert current is not None
        assert current["identity"] != old["identity"]
        assert current["public_mode"] is None
        assert current["operation_stage"] == "review_required"
        assert [g["scope"] for g in __import__(
            "local_webpage_access.visibility_store", fromlist=["list_grants"]
        ).list_grants(reg, instance_id="demo")] == ["lan"]
    finally:
        reg.close()


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_runtime_verification_detects_instance_identity_mismatch(tmp_path: Path) -> None:
    plan = _route_plan([_private_entry("app", "alpha")])
    config = tmp_path / "Caddyfile"
    config.write_text(render_plan_config(plan, admin_port=48765), encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(config), "--adapter", "caddyfile"],
        check=True,
        capture_output=True,
        text=True,
    )
    actual = json.loads(adapted.stdout)
    ok, detail = runtime_config_matches(actual, plan)
    assert ok is True, detail
    other = _route_plan(
        [
            _private_entry(
                "app",
                "alpha",
                instance_identity="different-instance-identity",
            )
        ]
    )
    ok, detail = runtime_config_matches(actual, other)
    assert ok is False
    assert "身份" in detail


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_real_default_manager_and_caddy_coexist_without_port_conflict(tmp_path: Path) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    manager, manager_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        root = tmp_path / "ws"
        init_workspace(root, start_manager=False)
        ws = Workspace(root)
        static_port = _free_port()
        public = ws.app_public("demo")
        public.mkdir(parents=True, exist_ok=True)
        (public / "index.html").write_text("DEFAULT_STATIC_OK", encoding="utf-8")
        reg = Registry(ws.db_path)
        reg.open()
        try:
            _seed(reg, ws, "demo", host_port=static_port)
            cfg = load_config(ws)
            cfg.managerPort = manager_port
            plan = compile_workspace_routes_from_state(ws, cfg, reg)
        finally:
            reg.close()
        assert plan.by_scope("management") == []
        admin_port = _free_port()
        main = ws.static_gateway / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            XDG_DATA_HOME=str(tmp_path / "caddy-data"),
            XDG_CONFIG_HOME=str(tmp_path / "caddy-config"),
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
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    pytest.fail("default isolated Caddy exited while manager was listening")
                time.sleep(0.1)
        else:
            pytest.fail("default isolated Caddy admin did not start")
        status, body = _get(f"http://127.0.0.1:{manager_port}/")
        assert status == 200 and "UPSTREAM_OK" in body
        status, body = _get(f"http://127.0.0.1:{static_port}/")
        assert status == 200 and "DEFAULT_STATIC_OK" in body
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        manager.shutdown()
        manager.server_close()


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_real_private_root_routes_enforce_allowed_and_denied_sources(tmp_path: Path) -> None:
    if os.environ.get("LWA_PYTEST_ALLOW_CADDY_ADMIN") == "1":
        pytest.skip("隔离测试自行控制随机 admin 端口")
    allowed_upstream, allowed_upstream_port = _start_upstream()
    denied_upstream, denied_upstream_port = _start_upstream()
    proc: subprocess.Popen[bytes] | None = None
    try:
        allowed_port = _free_port()
        denied_port = _free_port()
        while denied_port == allowed_port:
            denied_port = _free_port()
        admin_port = _free_port()
        while admin_port in {allowed_port, denied_port}:
            admin_port = _free_port()
        plan = compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "private:lan:allowed:entry",
                    "workspace_id": "ws",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": allowed_port,
                    "protocol": "http",
                    "upstream_port": allowed_upstream_port,
                    "instance_id": "allowed",
                    "instance_identity": "id-allowed",
                    "allowed_sources": ("127.0.0.0/8",),
                },
                {
                    "entry_id": "private:lan:denied:entry",
                    "workspace_id": "ws",
                    "scope": "private",
                    "access_mode": "lan",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": denied_port,
                    "protocol": "http",
                    "upstream_port": denied_upstream_port,
                    "instance_id": "denied",
                    "instance_identity": "id-denied",
                    "allowed_sources": ("10.0.0.0/8",),
                },
            ],
        )
        ws = Workspace(tmp_path / "ws")
        ws.ensure_workspace_dirs()
        main = ws.static_gateway / "Caddyfile"
        main.write_text(render_plan_config(plan, admin_port=admin_port), encoding="utf-8")
        env = dict(
            os.environ,
            HOME=str(tmp_path),
            XDG_DATA_HOME=str(tmp_path / "caddy-data"),
            XDG_CONFIG_HOME=str(tmp_path / "caddy-config"),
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
                urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=0.5).read()
                break
            except Exception:  # noqa: BLE001
                if proc.poll() is not None:
                    pytest.fail("private-route isolated Caddy exited")
                time.sleep(0.1)
        else:
            pytest.fail("private-route isolated Caddy admin did not start")
        status, body = _get(f"http://127.0.0.1:{allowed_port}/")
        assert status == 200 and "UPSTREAM_OK" in body
        status, _ = _get(f"http://127.0.0.1:{denied_port}/")
        assert status == 403
        adapter = StaticVisibilityGateway(ws, Config())
        probes = adapter._target_probes(plan)
        assert sorted(probe["expected_status"] for probe in probes) == [200, 403]
        assert all(adapter._run_target_probe(probe) for probe in probes)
        loaded = json.loads(
            urllib.request.urlopen(f"http://127.0.0.1:{admin_port}/config/", timeout=2).read()
        )
        ok, detail = runtime_config_matches(loaded, plan)
        assert ok is True, detail
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        allowed_upstream.shutdown()
        allowed_upstream.server_close()
        denied_upstream.shutdown()
        denied_upstream.server_close()


def test_delete_success_closes_retraction_and_same_name_recreate_is_clean(tmp_path: Path) -> None:
    from local_webpage_access.lifecycle import remove_instance
    from local_webpage_access.visibility_status import instance_visibility_snapshot

    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        manifest = _seed(reg, ws, "demo", host_port=21001)
        old = set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={"address_family": "ipv4", "listen_host": "127.0.0.1", "listen_port": 42000},
        )
        remove_instance(ws, load_config(ws), reg, "demo")
        operations = [
            op
            for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
            and op.get("instance_identity") == old["identity"]
        ]
        assert len(operations) == 1
        assert operations[0]["status"] == "succeeded"
        assert operations[0]["stage"] == "retracted_verified"

        manifest.save(ws.app_manifest_path("demo"))
        reg.upsert_from_manifest(manifest)
        new = ensure_instance_identity(reg, "demo", default_private=[])
        assert new["identity"] != old["identity"]
        snapshot = instance_visibility_snapshot(reg, "demo")
        assert snapshot["status"] == "not_published"
        assert snapshot["unfinishedOperations"] == []
        assert snapshot["possiblyPublic"] is False
    finally:
        reg.close()


def test_private_only_delete_has_no_pending_retraction(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        remove_instance(ws, load_config(ws), reg, "demo")
        assert get_instance_state(reg, "demo")["state"] == "deleted"  # type: ignore[index]
        assert [
            op for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
        ] == []
    finally:
        reg.close()


def test_delete_route_failure_stays_pending_and_reports_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False, static_gateway="caddy")
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed(reg, ws, "demo", host_port=21001)
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[], public={"mode": "loopback", "protocol": "http"}),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42000,
            },
        )
        from local_webpage_access.errors import GatewayError, LifecycleError
        from local_webpage_access.static_gateway import StaticGateway

        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(
            StaticVisibilityGateway,
            "sync_workspace_routes",
            lambda self: (_ for _ in ()).throw(GatewayError("injected remove sync failure")),
        )
        with pytest.raises(LifecycleError, match="路由撤回未能核实"):
            remove_instance(ws, load_config(ws), reg, "demo")
        pending = [
            op for op in list_operations(reg, instance_id="demo")
            if op.get("kind") == "visibility.retract_on_delete"
        ]
        assert len(pending) == 1 and pending[0]["status"] == "pending"
        state = read_apply_state(ws)
        assert state is not None
        assert state["status"] == "unknown"
        assert state["stage"] == "remove_route_failed"
        assert state["block_reuse"] is True
    finally:
        reg.close()
