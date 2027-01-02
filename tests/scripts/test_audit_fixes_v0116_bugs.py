"""针对 CHK-660 / CHK-661 发现的 BUG-1608～BUG-1640（共 33 项）的专项回归测试。"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from local_webpage_access.caddy_logging import redact_legacy_format_json
from local_webpage_access.config import (
    Config,
    load_config,
    new_workspace_config_text,
)
from local_webpage_access.doctor import (
    RECOMMENDED_CADDY_VERSION,
    STATUS_WARN,
    check_caddy,
)
from local_webpage_access.gateway_switch import switch_gateway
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
    _capture_live_auth_state,
    _check_old_listeners_closed,
    _default_route_applier,
    _preserve_live_revocations,
    _recreate_migrated_container,
    _rewrite_config_values,
    _write_journal,
    apply_port_migration,
    preview_port_migration,
    rollback_port_migration,
)
from local_webpage_access.registry import Registry
from local_webpage_access.static_gateway import StaticGateway
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
)
from local_webpage_access.visibility_routes import (
    PRIVATE_PORT_PURPOSE_SHARE_HTTP,
    RouteEntry,
    RoutePlan,
    _allocate_private_gateway_port,
    compile_workspace_routes_from_state,
    write_route_manifest,
)
from local_webpage_access.visibility_runtime import decide_gateway_backend
from local_webpage_access.visibility_service import preview_instance_policy
from local_webpage_access.visibility_status import instance_visibility_snapshot
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    reserve_resource,
    set_instance_policy,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MANAGER_STATIC = REPO_ROOT / "src" / "local_webpage_access" / "manager_static"


def _seed_vis_workspace(
    root: Path,
    *,
    lan_networks: list[str] | None = None,
    mgmt_scope: str = "local",
    mgmt_networks: list[str] | None = None,
    gateway_tls: str = "internal",
    static_gateway_port: int | None = 17880,
    alias: str | None = "demo",
    host_port: int = 18010,
) -> tuple[Workspace, Config, Registry, str]:
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    cfg = Config(
        managerPort=17800,
        managerHost="127.0.0.1",
        staticGateway="caddy",
        staticGatewayPort=static_gateway_port,
        gatewayTls=gateway_tls,
        gatewayTlsPort=17843,
        managerTlsPort=17943,
        instanceBindHost="127.0.0.1",
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(
                scope=mgmt_scope,
                networks=list(mgmt_networks or []),
            ),
            lanNetworks=list(lan_networks or []),
        ),
    )
    cfg.save(ws.config_path)
    reg = Registry(ws.db_path)
    reg.open()
    app_dir = ws.root / "apps" / "demo"
    (app_dir / "public").mkdir(parents=True, exist_ok=True)
    (app_dir / "public" / "index.html").write_text("<h1>ok</h1>", encoding="utf-8")
    manifest = InstanceManifest(
        id="demo",
        name="demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        status=Status.RUNNING,
        desiredState=DesiredState.RUNNING,
        static=StaticConfig(
            hostPort=host_port,
            routeHost=alias,
            routeMode="name" if alias else "port",
            gateway="caddy",
        ),
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    reg.allocate_port("demo", host_port)
    ensure_instance_identity(reg, "demo")
    identity = str((get_instance_state(reg, "demo") or {})["identity"])
    return ws, cfg, reg, identity


def _fake_lan_candidate(ip: str = "192.168.1.10", prefixlen: int = 24) -> Any:
    import ipaddress

    from local_webpage_access.lan_network import LanCandidate

    net = str(ipaddress.ip_interface(f"{ip}/{prefixlen}").network)
    return LanCandidate(
        interface="en0",
        address=ip,
        medium="ethernet",
        prefixlen=prefixlen,
        network=net,
        source="netif",
        trusted=True,
        virtual=False,
    )


# ---- Group A: 可见范围 / HTTP 分享 / 状态 / 路由（6 项） --------------------


def test_bug1621_default_empty_lan_networks_shows_recommended_lan_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1621：visibility.lanNetworks 为默认空列表时，已授权实例应正常展示局域网推荐地址。"""
    ws, cfg, reg, identity = _seed_vis_workspace(tmp_path / "ws", lan_networks=[])
    try:
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
        monkeypatch.setattr(
            "local_webpage_access.lan_network.lan_candidates",
            lambda: [_fake_lan_candidate("192.168.1.10", 24)],
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, persist_private_ports=False)
        lan_routes = [r for r in plan.routes if r.scope == "private" and r.access_mode == "lan"]
        assert len(lan_routes) == 1
        assert list(lan_routes[0].allowed_sources) == ["192.168.1.0/24"]

        snap = instance_visibility_snapshot(
            reg,
            "demo",
            manifest_plan=plan,
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _p: {
                "available": True,
                "ok": True,
                "endpoints": {
                    f"{r.listen_host}:{r.listen_port}": "ok" for r in plan.routes
                },
            },
            config=cfg,
            workspace=ws,
            host_port=18010,
            gateway_running=True,
        )
        lan_urls = [u for u in snap["recommendedUrls"] if u.get("kind") == "private-lan"]
        assert len(lan_urls) == 1
        assert lan_urls[0]["url"] == "https://192.168.1.10:17843/demo/"
    finally:
        reg.close()


def test_bug1622_default_empty_lan_networks_http_share_preview_matches_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1622：默认空 lanNetworks 下预览 HTTP 分享与提交侧编译结果一致，不再必报 stale_preview。"""
    ws, cfg, reg, _identity = _seed_vis_workspace(tmp_path / "ws", lan_networks=[])
    try:
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
        monkeypatch.setattr(
            "local_webpage_access.lan_network.lan_candidates",
            lambda: [_fake_lan_candidate("192.168.1.10", 24)],
        )
        preview = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
            config=cfg,
            gateway=SimpleNamespace(ws=ws),
        )
        assert not preview["blocked"]
        added_shares = [a for a in preview["added"] if a.get("kind") == "http_share"]
        assert added_shares and added_shares[0]["routes"]
        cand = added_shares[0]["routes"][0]
        assert cand["listen_host"] == "192.168.1.10"
        assert cand["listen_port"] == 17880

        adapter = StaticVisibilityGateway(ws, cfg)
        built = adapter._build_plan(
            {
                "instance_id": "demo",
                "target_policy": {"private": ["lan"], "httpShareScopes": ["lan"], "lanNetworks": None},
                "route_version": 1,
                "alias": "demo",
                "http_share_candidates": [
                    {"scope": "lan", "listen_host": "192.168.1.10", "listen_port": 17880}
                ],
            }
        )
        share_routes = [
            r for r in built.routes if r.scope == "private" and r.protocol == "http"
        ]
        assert len(share_routes) == 1
        assert share_routes[0].listen_host == "192.168.1.10"
        assert share_routes[0].listen_port == 17880
    finally:
        reg.close()


def test_bug1628_management_lan_network_does_not_block_app_lan_precheck(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1628：management.scope=lan 且管理网段不在本机网卡上时，不得阻断应用开启 LAN。"""
    ws, cfg, reg, _identity = _seed_vis_workspace(
        tmp_path / "ws",
        lan_networks=[],
        mgmt_scope="lan",
        mgmt_networks=["10.99.0.0/24"],
    )
    try:
        monkeypatch.setattr(
            "local_webpage_access.lan_network.lan_candidates",
            lambda: [_fake_lan_candidate("192.168.1.10", 24)],
        )
        fake_real_gw = SimpleNamespace(
            requires_caddy_binary=True, is_test_double=False, ws=ws
        )
        preview = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"]),
            config=cfg,
            gateway=fake_real_gw,
        )
        assert not preview["blocked"], preview["blockedReasons"]
    finally:
        reg.close()


def test_bug1632_stale_share_dedicated_port_reallocated_on_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1632：旧分享专口已失效（越界）时，提交应允许认领预览改选的新专口。"""
    ws, cfg, reg, identity = _seed_vis_workspace(tmp_path / "ws", alias=None)
    cfg.portPool.start = 18000
    cfg.portPool.end = 18999
    try:
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes._private_gateway_port_in_use",
            lambda _p, _h: False,
        )
        # 写入一条已越出默认池 18000-18999 的失效分享专口映射
        stale_key = f"demo:lan:ipv4:{PRIVATE_PORT_PURPOSE_SHARE_HTTP}"
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (
                    "visibility_private_gateway_ports",
                    json.dumps(
                        {
                            stale_key: {
                                "port": 19999,
                                "instance_id": "demo",
                                "instance_identity": identity,
                                "scope": "lan",
                                "address_family": "ipv4",
                                "listen_host": "192.168.1.10",
                                "purpose": PRIVATE_PORT_PURPOSE_SHARE_HTTP,
                            }
                        }
                    ),
                ),
            )
        preview_port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={17800, 17843, 17880, 17943},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
            persist=False,
        )
        assert 18000 <= preview_port <= 18999
        committed_port = _allocate_private_gateway_port(
            reg,
            cfg,
            "demo",
            "lan",
            listen_host="192.168.1.10",
            forbidden={17800, 17843, 17880, 17943},
            instance_identity=identity,
            purpose=PRIVATE_PORT_PURPOSE_SHARE_HTTP,
            persist=True,
            confirmed_port=preview_port,
        )
        assert committed_port == preview_port
    finally:
        reg.close()


def test_bug1635_shrink_private_scope_with_same_lan_networks_not_blocked_without_nic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1635：网卡不可用时，携带原 lanNetworks 撤销 Tailscale 不得被预检阻断。"""
    ws, cfg, reg, _identity = _seed_vis_workspace(
        tmp_path / "ws", lan_networks=["192.168.1.0/24"]
    )
    try:
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan", "tailscale"],
                lanNetworks=["192.168.1.0/24"],
            ),
        )
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [])
        fake_real_gw = SimpleNamespace(
            requires_caddy_binary=True, is_test_double=False, ws=ws
        )
        preview = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], lanNetworks=["192.168.1.0/24"]),
            config=cfg,
            gateway=fake_real_gw,
        )
        assert not preview["blocked"], preview["blockedReasons"]
    finally:
        reg.close()


def test_bug1636_tls_off_no_static_gateway_port_compiles_without_private_grants(
    tmp_path: Path,
) -> None:
    """BUG-1636：TLS 关闭且 staticGatewayPort 为空时，无私网授权仍可正常编译路由。"""
    ws, cfg, reg, _identity = _seed_vis_workspace(
        tmp_path / "ws",
        gateway_tls="off",
        static_gateway_port=None,
    )
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg, persist_private_ports=False)
        assert [r for r in plan.routes if r.scope == "private"] == []
    finally:
        reg.close()


# ---- Group B: 网关 / Caddy / Doctor（4 项） ---------------------------------


def test_bug1620_doctor_skips_version_probe_on_reused_non_caddy_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1620：caddy.pid 指向无关进程时，check_caddy 仅告警，绝不执行该程序。"""
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    cfg = Config(staticGateway="caddy", gatewayTls="off")
    pid_path = ws.root / "run" / "caddy.pid"
    pid_path.write_text("54321\n", encoding="utf-8")

    monkeypatch.setattr("local_webpage_access.doctor.shutil.which", lambda _: "/usr/local/bin/caddy")
    monkeypatch.setattr("local_webpage_access.doctor._pid_alive_local", lambda _pid: True)
    monkeypatch.setattr(
        "local_webpage_access.daemon.read_pid_cmdline",
        lambda _pid: "/usr/bin/python3 -m http.server 9999",
    )
    invoked: list[list[str]] = []

    def runner(cmd, **_kwargs):
        invoked.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 0, stdout=f"v{RECOMMENDED_CADDY_VERSION}\n", stderr=""
        )

    result = check_caddy(cfg, runner=runner, workspace_root=ws.root)
    assert result.status == STATUS_WARN
    assert "无法确认为本工作区 Caddy 进程" in result.message
    assert all("python3" not in " ".join(c) for c in invoked)


def test_bug1625_stopped_backend_probe_does_not_lock_block_reuse(
    tmp_path: Path,
) -> None:
    """BUG-1625：授权实例后端未启动时，恢复同步与回滚核实携带上游元数据。

    回滚不锁定的行为验证见 test_fix_followup_bugs_1641_1643.py。
    """
    route = RouteEntry(
        entry_id="r-lan",
        workspace_id="ws-1",
        scope="private",
        access_mode="lan",
        address_family="ipv4",
        listen_host="127.0.0.1",
        listen_port=17843,
        protocol="http",
        instance_id="demo",
        instance_identity="identity",
        aliases=("demo",),
        allowed_sources=("127.0.0.0/8",),
        serve="proxy",
        upstream_host="127.0.0.1",
        upstream_port=18998,
    )
    plan = RoutePlan(workspace_id="ws-1", routes=(route,), policy_revision=1)
    probes = StaticVisibilityGateway._target_probes(
        plan, include_management=False, allow_stopped_backend=True
    )
    assert len(probes) == 1
    assert probes[0]["allow_stopped_backend"] is True
    assert probes[0]["backend_upstream_port"] == 18998
    strict = StaticVisibilityGateway._target_probes(plan, include_management=False)
    assert "allow_stopped_backend" not in strict[0]


def test_bug1627_switch_builtin_from_internal_tls_disables_tls_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1627：无 Caddy 新装（gatewayTls=internal）切换 builtin 时联动关闭 TLS 并可预览。"""
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    cfg = load_config(ws)
    assert cfg.staticGateway == "caddy"
    assert cfg.gatewayTls == "internal"
    reg = Registry(ws.db_path)
    reg.open()
    try:
        monkeypatch.setattr("local_webpage_access.gateway_switch.stop_gateway", lambda _w, _c: True)
        res = switch_gateway(ws, cfg, reg, "builtin", review=False)
        assert res.ok, res.error
        after = load_config(ws)
        assert after.staticGateway == "builtin"
        assert after.gatewayTls == "off"
        decision = decide_gateway_backend(after, workspace_root=ws.root, caddy_bin=False)
        assert not decision.blocked
        assert decision.allowed_backend == "builtin"
    finally:
        reg.close()


def test_bug1637_caddy_logging_preserves_custom_redaction_and_creates_backup(
    tmp_path: Path,
) -> None:
    """BUG-1637：访问日志脱敏合并保留用户自定义规则，且旧片段迁移前保留 .bak 备份。"""
    custom = (
        ":8080 {\n"
        "\tlog {\n"
        "\t\toutput file /tmp/access.log\n"
        "\t\tformat filter {\n"
        "\t\t\twrap json\n"
        "\t\t\tfields {\n"
        "\t\t\t\trequest>headers>X-Api-Key delete\n"
        "\t\t\t\trequest>uri query {\n"
        "\t\t\t\t\tdelete api_key\n"
        "\t\t\t\t}\n"
        "\t\t\t}\n"
        "\t\t}\n"
        "\t}\n"
        "}\n"
    )
    migrated = redact_legacy_format_json(custom)
    assert "request>headers>X-Api-Key delete" in migrated
    assert "delete api_key" in migrated
    assert "delete token" in migrated
    assert "request>headers>X-Lwa-Token delete" in migrated
    assert "request>headers>Referer delete" in migrated
    assert "resp_headers>Location delete" in migrated
    # 幂等
    assert redact_legacy_format_json(migrated) == migrated

    # 旧模型站点片段迁移写 .bak 备份
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    cfg = Config(staticGateway="caddy", gatewayTls="off")
    site_conf = ws.static_sites / "legacy.conf"
    site_conf.parent.mkdir(parents=True, exist_ok=True)
    site_conf.write_text(custom, encoding="utf-8")
    gw = StaticGateway(ws, cfg)
    gw._migrate_legacy_log_configs()
    bak = ws.static_sites / "legacy.conf.bak"
    assert bak.is_file()
    assert bak.read_text(encoding="utf-8") == custom
    assert "request>headers>X-Api-Key delete" in site_conf.read_text(encoding="utf-8")


# ---- Group C: 管理页前端（4 项，经 Node 验证） ------------------------------


def _run_node(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout.strip()


def test_bug1618_1619_1634_1638_manager_frontend_fixes() -> None:
    """BUG-1618/1619/1634/1638：管理页详情分享、后端缺失残留、双击 Esc 防卡死、未公开文案。"""
    helpers_path = str(MANAGER_STATIC / "helpers.js")
    app_path = str(MANAGER_STATIC / "app.js")
    out = _run_node(
        f"""
        const fs = require('fs');
        const vm = require('vm');
        const helpersSrc = fs.readFileSync({json.dumps(helpers_path)}, 'utf8');
        const appSrc = fs.readFileSync({json.dumps(app_path)}, 'utf8');

        // 1) 加载 helpers.js
        const ctx = {{ window: {{}}, console, URL }};
        ctx.window = ctx;
        vm.runInNewContext(helpersSrc, ctx);
        const LWA = ctx.LWA;

        // BUG-1619: hostPort.status=missing 且分享未开启、无路由时，不得误报残留风险
        const unenabled = LWA.httpShareInfo(
          {{ hostPort: {{ status: 'missing' }}, httpShare: {{ status: 'disabled', authorizedScopes: [], entries: [] }} }},
          'lan',
          null
        );
        if (unenabled.risk !== '') throw new Error('BUG-1619 failed: ' + unenabled.risk);
        if (LWA.httpShareLineHtml(unenabled, 'lan') !== '') throw new Error('BUG-1619 line html not empty');
        // 对照：已授权范围在后端缺失时仍报故障
        const enabledDown = LWA.httpShareInfo(
          {{ hostPort: {{ status: 'missing' }}, authorized: {{ httpShareScopes: ['lan'] }}, httpShare: {{ status: 'unverified', authorizedScopes: ['lan'], entries: [] }} }},
          'lan',
          null
        );
        if (!enabledDown.risk) throw new Error('BUG-1619 control failed');

        // BUG-1638: 从未公开过（status=unknown, possiblyPublic=true）不得说「公网授权已撤销」
        const unknownPub = LWA.publicAddressState(
          {{ id: 'a' }},
          {{ managed: true, instanceId: 'a', identityState: 'active', status: 'unknown', possiblyPublic: true, authorized: {{ public: null }} }},
          false
        );
        if (unknownPub.reason !== 'public_unknown') throw new Error('BUG-1638 reason=' + unknownPub.reason);
        const unknownLabel = LWA.privateAddressLabel(unknownPub, 'public', {{}});
        if (unknownLabel.title.includes('公网授权已撤销')) throw new Error('BUG-1638 wrong label: ' + unknownLabel.title);
        const residualPub = LWA.publicAddressState(
          {{ id: 'a' }},
          {{ managed: true, instanceId: 'a', identityState: 'active', status: 'residual_public', possiblyPublic: true, authorized: {{ public: null }} }},
          false
        );
        if (residualPub.reason !== 'residual_public') throw new Error('BUG-1638 control reason=' + residualPub.reason);

        // BUG-1634: 模板必须含 @close="onVisibilityDialogClose" 且 app.js 实现重新 showModal
        if (!appSrc.includes('@close="onVisibilityDialogClose"')) {{
          throw new Error('BUG-1634 missing @close binding');
        }}
        if (!appSrc.includes('onVisibilityDialogClose: function ()')) {{
          throw new Error('BUG-1634 missing onVisibilityDialogClose handler');
        }}

        // BUG-1618 & BUG-1634 & BUG-1638: 通过 createManagerApp 加载钩子与方法做行为级验证
        const appCtx = {{
          window: {{ LWA, __LWA_TEST_HOOKS__: {{}}, location: {{ origin: 'http://127.0.0.1:17800', protocol: 'http:', host: '127.0.0.1:17800', pathname: '/', search: '' }}, addEventListener: () => {{}}, setTimeout, clearTimeout, setInterval: () => 0, clearInterval: () => {{}} }},
          document: {{ querySelector: () => null, addEventListener: () => {{}}, body: {{}} }},
          Vue: {{ createApp: (opts) => ({{ mount: () => opts }}) }},
          fetch: () => Promise.resolve({{ ok: true, json: () => Promise.resolve({{}}) }}),
          localStorage: {{ getItem: () => null, setItem: () => {{}}, removeItem: () => {{}} }},
          navigator: {{}},
          console,
          URL,
          setTimeout,
          clearTimeout,
        }};
        appCtx.window.document = appCtx.document;
        appCtx.window.Vue = appCtx.Vue;
        appCtx.window.localStorage = appCtx.localStorage;
        appCtx.window.navigator = appCtx.navigator;
        vm.runInNewContext(appSrc, appCtx);
        const created = appCtx.window.LWA.createManagerApp(appCtx.Vue, {{
          window: appCtx.window,
          document: appCtx.document,
          fetch: appCtx.fetch,
          localStorage: appCtx.localStorage,
        }});
        const renderDetailHtml = appCtx.window.__LWA_TEST_HOOKS__.renderDetailHtml;
        const staleRow = {{
          id: 'demo',
          visibilityHttpShare: {{
            status: 'verified',
            authorizedScopes: ['lan'],
            entries: [{{ scope: 'lan', verified: true, expected: true, httpsPreserved: true, url: 'http://192.168.1.10:17880/demo/' }}],
          }},
        }};
        const htmlUnknown = renderDetailHtml({{ instance: staleRow }}, 'lan', '', {{ state: 'unknown' }}, staleRow, null);
        if (htmlUnknown.includes('http://192.168.1.10:17880/demo/') || htmlUnknown.includes('data-copy-url')) {{
          throw new Error('BUG-1618 leaked stale share url: ' + htmlUnknown);
        }}
        // BUG-1634 行为验证：提交进行中原生 dialog 被双击 Esc 强制关闭时立刻重新 showModal
        let reopened = 0;
        let closedCalled = 0;
        const fakeVm = {{
          visibilityDialog: {{ kind: 'instance', instanceId: 'demo' }},
          needToken: false,
          visibilityWritePending: () => true,
          closeVisibilityDialog: () => {{ closedCalled += 1; }},
          $refs: {{ visibilityPanel: {{ open: false, showModal: () => {{ reopened += 1; }} }} }},
        }};
        created._root.methods.onVisibilityDialogClose.call(fakeVm);
        if (reopened !== 1 || closedCalled !== 0) {{
          throw new Error('BUG-1634 pending reopen failed: ' + reopened + '/' + closedCalled);
        }}
        // BUG-1638 行为验证：visibilityRiskBadges 对未知未公开实例不写「公网授权已撤销」
        const badges = created._root.methods.visibilityRiskBadges.call(
          {{ visibility: {{ outletEnabled: false }} }},
          {{ status: 'unknown', possiblyPublic: true, authorized: {{ public: null }}, reason: '运行配置读取失败，不能确认公网未公开' }},
          false
        );
        if (!badges.length || badges[0].title.includes('公网授权已撤销')) {{
          throw new Error('BUG-1638 badge title wrong: ' + JSON.stringify(badges));
        }}
        console.log('OK');
        """
    )
    assert out == "OK"


# ---- Group D: port_migration.py 19 项回归测试 -------------------------------


def _seed_migration_ws(
    root: Path,
    *,
    gateway_tls: str = "internal",
    static_gateway_port: int | None = 8080,
    pool_end: int = 19999,
    legacy_model: bool = False,
    backend_port: int = 19000,
    runtime_kind: str = "docker-compose",
) -> tuple[Workspace, Registry, str]:
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    cfg_dict: dict[str, Any] = {
        "managerPort": 17801,
        "managerHost": "127.0.0.1",
        "portPool": {"start": 18000, "end": pool_end},
        "staticGateway": "caddy",
        "staticGatewayPort": static_gateway_port,
        "gatewayTls": gateway_tls,
        "gatewayTlsPort": 8443,
        "managerTlsPort": 9443,
        "instanceBindHost": "127.0.0.1",
    }
    if not legacy_model:
        cfg_dict["visibility"] = {
            "management": {"scope": "local", "networks": []},
            "applicationDefault": {"private": []},
            "outlet": {"enabled": False},
            "lanNetworks": ["192.168.1.0/24"],
        }
    ws.config_path.write_text(
        yaml.safe_dump(cfg_dict, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    reg = Registry(ws.db_path)
    reg.open()
    app_dir = ws.root / "apps" / "demo"
    if runtime_kind == "docker-compose":
        (app_dir / "docker").mkdir(parents=True, exist_ok=True)
        (app_dir / "docker" / "compose.yaml").write_text(
            f"services:\n  app:\n    image: alpine\n    ports:\n      - '127.0.0.1:{backend_port}:3000'\n",
            encoding="utf-8",
        )
        (app_dir / "docker" / ".env").write_text(f"APP_PORT={backend_port}\n", encoding="utf-8")
        manifest = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.NODE,
            runtime=Runtime.DOCKER_COMPOSE,
            servingMode=ServingMode.CONTAINER,
            resourceProfile=ResourceProfile.TINY,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            container=ContainerConfig(
                hostPort=backend_port,
                internalPort=3000,
                projectName="lwa-demo",
                serviceName="app",
                image="demo:latest",
                composePath="apps/demo/docker/compose.yaml",
                dockerfilePath="apps/demo/docker/Dockerfile",
                routeHost="demo",
            ),
        )
    else:
        (app_dir / "public").mkdir(parents=True, exist_ok=True)
        (app_dir / "public" / "index.html").write_text("hi", encoding="utf-8")
        manifest = InstanceManifest(
            id="demo",
            name="demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            static=StaticConfig(
                hostPort=backend_port,
                routeHost="demo",
                routeMode="name",
                gateway="caddy",
            ),
        )
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    reg.allocate_port("demo", backend_port)
    identity = ""
    if not legacy_model:
        ensure_instance_identity(reg, "demo")
        identity = str((get_instance_state(reg, "demo") or {})["identity"])
    return ws, reg, identity


def test_bug1608_fixed_port_preview_detects_local_workspace_reservation(
    tmp_path: Path,
) -> None:
    """BUG-1608：固定端口目标被本工作区本地表保留时，预览必须判冲突并阻断。"""
    ws, reg, identity = _seed_migration_ws(tmp_path / "ws")
    try:
        reserve_resource(
            reg,
            port=17843,
            address_family="ipv4",
            listen_host="192.168.1.10",
            instance_id="demo",
            instance_identity=identity,
            purpose="public",
            reason="local reservation on target fixed port",
        )
    finally:
        reg.close()
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    assert any("17843" in b for b in preview["blockers"])
    gw_item = next(i for i in preview["items"] if i["id"] == "fixed:gateway_https")
    assert gw_item["classification"] == "conflict"


def test_bug1609_preview_excludes_unauthorized_http_share_scopes_and_root_ports(
    tmp_path: Path,
) -> None:
    """BUG-1609：仅授权 LAN HTTP 分享时，残留 Tailscale 别名与无授权根路径不得保留。"""
    ws, reg, identity = _seed_migration_ws(tmp_path / "ws")
    try:
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan", "tailscale"], httpShareScopes=["lan"]),
        )
        plan = RoutePlan(
            workspace_id="ws-1",
            routes=(
                RouteEntry(
                    entry_id="r-lan-http",
                    workspace_id="ws-1",
                    scope="private",
                    access_mode="lan",
                    address_family="ipv4",
                    listen_host="192.168.1.10",
                    listen_port=8080,
                    protocol="http",
                    instance_id="demo",
                    instance_identity=identity,
                    aliases=("demo",),
                    upstream_port=19000,
                    allowed_sources=("192.168.1.0/24",),
                ),
                RouteEntry(
                    entry_id="r-ts-http-residual",
                    workspace_id="ws-1",
                    scope="private",
                    access_mode="tailscale",
                    address_family="ipv4",
                    listen_host="100.64.0.8",
                    listen_port=8080,
                    protocol="http",
                    instance_id="demo",
                    instance_identity=identity,
                    aliases=("demo",),
                    upstream_port=19000,
                    allowed_sources=("100.64.0.0/10",),
                ),
                RouteEntry(
                    entry_id="r-ts-root-residual",
                    workspace_id="ws-1",
                    scope="private",
                    access_mode="tailscale",
                    address_family="ipv4",
                    listen_host="100.64.0.8",
                    listen_port=19111,
                    protocol="http",
                    instance_id="demo",
                    instance_identity=identity,
                    aliases=(),
                    upstream_port=19000,
                    allowed_sources=("100.64.0.0/10",),
                ),
            ),
            policy_revision=1,
        )
        write_route_manifest(ws, plan)
    finally:
        reg.close()
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    links = preview["links"]
    lan_link = next(lk for lk in links if lk["access_mode"] == "lan")
    ts_alias = next(lk for lk in links if lk["access_mode"] == "tailscale" and lk["kind"] == "alias")
    ts_root = next(lk for lk in links if lk["access_mode"] == "tailscale" and lk["kind"] == "root")
    assert lan_link["newPort"] == 17880
    assert ts_alias["status"] == "closed_or_reconfirm" and ts_alias["newPort"] is None
    assert ts_root["status"] == "closed_or_reconfirm" and ts_root["newPort"] is None
    assert all(lk["access_mode"] == "lan" for lk in preview["explicitShareLinks"])


def test_bug1610_rollback_does_not_revive_direct_public_grant_replaced_by_loopback(
    tmp_path: Path,
) -> None:
    """BUG-1610：迁移后公网 direct 被替换为 loopback，回滚后旧 direct 必须保持 revoked。"""
    ws, reg, identity = _seed_migration_ws(tmp_path / "ws")
    try:
        set_instance_policy(
            reg,
            "demo",
            {
                "private": [],
                "public": {
                    "mode": "direct",
                    "addressFamily": "ipv4",
                    "listenHost": "203.0.113.10",
                    "listenPort": 24001,
                },
            },
        )
        snap_db = tmp_path / "snap.db"
        import sqlite3

        src = sqlite3.connect(str(ws.db_path))
        dst = sqlite3.connect(str(snap_db))
        src.backup(dst)
        dst.close()
        src.close()

        # 迁移后现场把 direct 替换为 loopback
        set_instance_policy(
            reg,
            "demo",
            {
                "private": [],
                "public": {
                    "mode": "loopback",
                    "addressFamily": "ipv4",
                    "listenHost": "127.0.0.1",
                    "listenPort": 24002,
                },
            },
        )
    finally:
        reg.close()

    live = _capture_live_auth_state(ws)
    # 模拟快照覆盖回数据库
    import sqlite3

    src = sqlite3.connect(str(snap_db))
    dst = sqlite3.connect(str(ws.db_path))
    src.backup(dst)
    dst.close()
    src.close()

    _preserve_live_revocations(ws, live)
    reg2 = Registry(ws.db_path)
    reg2.open()
    try:
        active_direct = reg2._fetchall(
            "SELECT * FROM visibility_grants WHERE instance_id = 'demo' "
            "AND scope = 'public' AND public_mode = 'direct' AND status = 'active'"
        )
        assert active_direct == []
        ident_row = reg2._fetchone(
            "SELECT public_mode FROM visibility_identities WHERE instance_id = 'demo'"
        )
        assert ident_row["public_mode"] == "loopback"
    finally:
        reg2.close()


def test_bug1611_resume_from_prepared_stage_runs_backup_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1611：在 prepared 阶段（备份前）中断后续跑，必须先执行 _create_snapshot 再写入。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    _write_journal(
        ws,
        {
            "version": 1,
            "operationId": "op-prepared",
            "status": "in_progress",
            "stage": "prepared",
            "previewDigest": preview["digest"],
            "plan": preview,
            "reserved": [],
            "restartedServices": [],
            "routeApplied": False,
            "snapshotDir": str(pm._snapshot_root(ws)),
        },
    )
    order: list[str] = []
    orig_snap = pm._create_snapshot
    orig_reserve = pm._reserve_targets

    def spy_snap(*a, **kw):
        order.append("backup")
        return orig_snap(*a, **kw)

    def spy_reserve(*a, **kw):
        order.append("reserve")
        return orig_reserve(*a, **kw)

    monkeypatch.setattr(pm, "_create_snapshot", spy_snap)
    monkeypatch.setattr(pm, "_reserve_targets", spy_reserve)

    res = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-prepared",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert res["status"] == "completed"
    assert order[:2] == ["backup", "reserve"]


def test_bug1612_rollback_after_backup_failure_rejects_foreign_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1612：操作 B 备份失败进入 aborted 后，回滚 B 必须拒绝使用 A 留下的快照。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    # 先留一份操作 A 的快照
    pm._create_snapshot(ws, load_config(ws), preview, "op-A")
    # 模拟操作 B 备份失败
    _write_journal(
        ws,
        {
            "version": 1,
            "operationId": "op-B",
            "status": "aborted",
            "stage": "prepared",
            "backupFailed": True,
            "previewDigest": preview["digest"],
            "plan": preview,
            "snapshotDir": str(pm._snapshot_root(ws)),
        },
    )
    with pytest.raises(PortMigrationError) as exc_info:
        rollback_port_migration(ws, operation_id="op-B")
    assert exc_info.value.code == "snapshot_mismatch"


def test_bug1613_manager_switch_failure_still_restores_old_manager_on_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1613：管理服务停服后新端口启动失败，自动回滚必须尝试拉起旧管理服务。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])

    attempts: list[int] = []

    def flaky_restarter(_name, _w, cfg):
        attempts.append(int(cfg.managerPort))
        if len(attempts) == 1:
            return False  # 新端口启动失败
        return True  # 回滚旧端口启动成功

    with pytest.raises(PortMigrationError) as exc_info:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-mgr-fail",
            route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
            service_restarter=flaky_restarter,
            listeners=[],
            host_reservations=[],
        )
    assert exc_info.value.code == "service_switch_failed"
    assert attempts == [17800, 17801]


def test_bug1614_and_1633_legacy_reload_failure_propagates_and_regenerates_fragments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1614 & BUG-1633：旧模型重新生成站点/别名片段，重载错误上抛，且独立检查旧固定端口。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(
        tmp_path / "ws",
        gateway_tls="off",
        static_gateway_port=8080,
        legacy_model=True,
        runtime_kind="static",
        backend_port=18010,
    )
    reg.close()
    cfg = load_config(ws)

    # 验证 BUG-1633：站点与别名片段被重新生成，且 BUG-1614：reload_all 异常不再被吞没
    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)
    monkeypatch.setattr(
        StaticGateway,
        "reload_all",
        lambda self: (_ for _ in ()).throw(RuntimeError("caddy reload boom")),
    )
    with pytest.raises(RuntimeError, match="caddy reload boom"):
        _default_route_applier(ws, cfg)
    assert (ws.static_sites / "demo.conf").is_file()
    assert (ws.static_aliases / "demo.conf").is_file()

    # 验证 BUG-1614：即使无 links，旧固定明文端口 8080 仍被独立检查
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    monkeypatch.setattr(
        pm,
        "_migration_listener_state",
        lambda _h, port: "open" if int(port) == 8080 else "closed",
    )
    still_open = _check_old_listeners_closed(preview)
    assert any(":8080" in item for item in still_open)


def test_bug1615_rollback_rejects_overwriting_post_migration_added_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1615：已完成迁移后新增了实例，显式回滚必须检测并拒绝整库覆盖。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    res = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-add-after",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert res["status"] == "completed"

    # 迁移完成后新增实例 new-app
    reg2 = Registry(ws.db_path)
    reg2.open()
    try:
        new_manifest = InstanceManifest(
            id="new-app",
            name="new-app",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            status=Status.RUNNING,
            desiredState=DesiredState.RUNNING,
            static=StaticConfig(hostPort=18055, routeMode="port", gateway="caddy"),
        )
        reg2.upsert_from_manifest(new_manifest)
    finally:
        reg2.close()

    with pytest.raises(PortMigrationError) as exc_info:
        rollback_port_migration(ws, operation_id="op-add-after")
    assert exc_info.value.code == "post_migration_writes_detected"

    # 新增实例安然无恙
    reg3 = Registry(ws.db_path)
    reg3.open()
    try:
        assert reg3.get_instance("new-app") is not None
    finally:
        reg3.close()


def test_bug1616_rewrite_config_handles_partial_pool_and_inline_flow_yaml(
    tmp_path: Path,
) -> None:
    """BUG-1616：部分缺省 portPool 与合法行内 flow YAML 都能正确迁移写入。"""
    # 1) 仅配 portPool.end=19999（缺 start）
    partial_path = tmp_path / "partial.yml"
    partial_path.write_text(
        "managerPort: 17800\nstaticGateway: caddy\nportPool:\n  end: 19999\n",
        encoding="utf-8",
    )
    _rewrite_config_values(
        partial_path,
        [(("portPool", "start"), 18000), (("portPool", "end"), 18999)],
    )
    parsed = yaml.safe_load(partial_path.read_text(encoding="utf-8"))
    assert parsed["portPool"] == {"start": 18000, "end": 18999}

    # 2) 行内 flow 根映射且缺 portPool
    flow_path = tmp_path / "flow.yml"
    flow_path.write_text("{managerPort: 17801, staticGateway: caddy}\n", encoding="utf-8")
    _rewrite_config_values(
        flow_path,
        [
            (("managerPort",), 17800),
            (("portPool", "start"), 18000),
            (("portPool", "end"), 18999),
        ],
    )
    parsed_flow = yaml.safe_load(flow_path.read_text(encoding="utf-8"))
    assert parsed_flow["managerPort"] == 17800
    assert parsed_flow["portPool"] == {"start": 18000, "end": 18999}


def test_bug1617_blocked_new_migration_never_returns_previous_idempotent_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1617：A 完成后新迁移 B 存在 target_occupied 阻断时，不得返回 A 的 idempotent=true。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview_a = preview_port_migration(ws, listeners=[], host_reservations=[])
    res_a = apply_port_migration(
        ws,
        preview_digest=preview_a["digest"],
        confirmed=True,
        operation_id="op-A",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert res_a["status"] == "completed"

    # 改回旧端口并模拟目标 17843 被占用 -> 预览 B 有阻断项
    _rewrite_config_values(ws.config_path, [(("gatewayTlsPort",), 8443)])
    preview_b = preview_port_migration(
        ws,
        listeners=[{"host": "127.0.0.1", "port": 17843, "address_family": "ipv4"}],
        host_reservations=[],
    )
    assert preview_b["blockers"]
    with pytest.raises(PortMigrationError) as exc_info:
        apply_port_migration(
            ws,
            preview_digest=preview_b["digest"],
            confirmed=True,
            operation_id="op-B",
            listeners=[{"host": "127.0.0.1", "port": 17843, "address_family": "ipv4"}],
            host_reservations=[],
        )
    assert exc_info.value.code == "blocked"


def test_bug1623_recreate_migrated_container_rescues_data_before_force_recreate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1623：迁移/回滚执行 docker compose up --force-recreate 前必须先调用数据救援。"""
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="docker-compose")
    reg.close()
    calls: list[str] = []

    def fake_rescue(_ws, _manifest, iid, _runtime):
        calls.append(f"rescue:{iid}")

    def fake_run(cmd, **_kwargs):
        if "up" in cmd:
            calls.append("up")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if "port" in cmd:
            calls.append("port")
            return subprocess.CompletedProcess(cmd, 0, stdout="127.0.0.1:18001\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(
        "local_webpage_access.hosting._rescue_container_data_before_rebuild",
        fake_rescue,
    )
    monkeypatch.setattr("local_webpage_access.port_migration.subprocess.run", fake_run)
    _recreate_migrated_container(ws, "demo", 18001)
    assert calls == ["rescue:demo", "up", "port"]


def test_bug1624_rollback_preserves_post_migration_tightened_config_and_service_intent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1624：已完成迁移回滚后，仅还原端口字段，保留迁移后收紧的配置与服务停用意图。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    # 迁移前 gateway.json enabled=True，outlet.enabled=True
    (ws.run / "gateway.json").write_text(
        json.dumps({"enabled": True, "pid": 11111}), encoding="utf-8"
    )
    raw_cfg = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    raw_cfg["visibility"]["outlet"]["enabled"] = True
    ws.config_path.write_text(yaml.safe_dump(raw_cfg, sort_keys=False), encoding="utf-8")

    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    res = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-tighten",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert res["status"] == "completed"

    # 迁移后收紧公网出口为 False，并停用 gateway 服务
    after_cfg = yaml.safe_load(ws.config_path.read_text(encoding="utf-8"))
    after_cfg["visibility"]["outlet"]["enabled"] = False
    ws.config_path.write_text(yaml.safe_dump(after_cfg, sort_keys=False), encoding="utf-8")
    (ws.run / "gateway.json").write_text(
        json.dumps({"enabled": False, "pid": None}), encoding="utf-8"
    )

    rb = rollback_port_migration(
        ws,
        operation_id="op-tighten",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    restored = load_config(ws)
    assert restored.gatewayTlsPort == 8443  # 端口已还原
    assert restored.visibility.outlet.enabled is False  # 收紧的出口开关保持关闭
    gw_state = json.loads((ws.run / "gateway.json").read_text(encoding="utf-8"))
    assert gw_state["enabled"] is False  # 停用意图未被覆盖


def test_bug1626_tls_off_preview_keeps_primary_private_http_entry_open(
    tmp_path: Path,
) -> None:
    """BUG-1626：新模型 gatewayTls=off 时，私网 HTTP 主入口应收敛换号而非误报关闭。"""
    ws, reg, identity = _seed_migration_ws(
        tmp_path / "ws",
        gateway_tls="off",
        static_gateway_port=8080,
        legacy_model=False,
    )
    try:
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
        plan = RoutePlan(
            workspace_id="ws-1",
            routes=(
                RouteEntry(
                    entry_id="r-lan-primary-http",
                    workspace_id="ws-1",
                    scope="private",
                    access_mode="lan",
                    address_family="ipv4",
                    listen_host="192.168.1.10",
                    listen_port=8080,
                    protocol="http",
                    instance_id="demo",
                    instance_identity=identity,
                    aliases=("demo",),
                    upstream_port=19000,
                    allowed_sources=("192.168.1.0/24",),
                ),
            ),
            policy_revision=1,
        )
        write_route_manifest(ws, plan)
    finally:
        reg.close()

    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    assert len(preview["links"]) == 1
    link = preview["links"][0]
    assert link["status"] == "renumber"
    assert link["oldPort"] == 8080
    assert link["newPort"] == 17880


def test_bug1629_apply_after_rollback_failed_preserves_pre_migration_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1629：回滚失败后再次 apply 必须被拒绝，保留唯一的迁移前快照。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="static")
    reg.close()
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    snap_dir, _ = pm._create_snapshot(ws, load_config(ws), preview, "op-orig")
    marker = snap_dir / "snapshot.json"
    orig_text = marker.read_text(encoding="utf-8")
    _write_journal(
        ws,
        {
            "version": 1,
            "operationId": "op-orig",
            "status": "rollback_failed",
            "stage": "config_written",
            "previewDigest": preview["digest"],
            "snapshotDir": str(snap_dir),
        },
    )
    with pytest.raises(PortMigrationError) as exc_info:
        apply_port_migration(
            ws,
            preview_digest=preview["digest"],
            confirmed=True,
            operation_id="op-new",
            listeners=[],
            host_reservations=[],
        )
    assert exc_info.value.code == "rollback_incomplete"
    assert marker.read_text(encoding="utf-8") == orig_text


def test_bug1630_deleted_instance_residual_dedicated_port_blocked_not_renumbered(
    tmp_path: Path,
) -> None:
    """BUG-1630：已删除实例残留的专口映射不得进入换号清单，应标记孤儿并阻断。"""
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws")
    try:
        with reg.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (
                    "visibility_private_gateway_ports",
                    json.dumps(
                        {
                            "deleted-app:lan:ipv4:primary_https": {
                                "port": 19555,
                                "instance_id": "deleted-app",
                                "instance_identity": "id-deleted",
                                "scope": "lan",
                                "address_family": "ipv4",
                                "listen_host": "192.168.1.10",
                                "purpose": "primary_https",
                            }
                        }
                    ),
                ),
            )
    finally:
        reg.close()
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    assert any("orphan_dedicated_port" in b for b in preview["blockers"])
    orphan = next(i for i in preview["items"] if i["kind"] == "private_dedicated")
    assert orphan["classification"] == "unknown_owner"
    assert orphan.get("targetPort") is None


def test_bug1631_rollback_does_not_restart_post_migration_stopped_container(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1631：迁移后被用户主动停止的容器，回滚时不得重新拉起。"""
    import local_webpage_access.port_migration as pm

    ws, reg, _ = _seed_migration_ws(tmp_path / "ws", runtime_kind="docker-compose")
    reg.close()
    monkeypatch.setattr(pm, "_port_bindable", lambda _h, _p: True)
    monkeypatch.setattr(pm, "_migration_listener_state", lambda _h, _p: "closed")
    recreate_calls: list[tuple[str, int]] = []

    def spy_recreate(workspace_arg, iid, port):
        m = InstanceManifest.load(Path(workspace_arg.root) / "apps" / iid / "local-web.json")
        if m.desiredState == DesiredState.RUNNING and m.status == Status.RUNNING:
            recreate_calls.append((iid, port))

    monkeypatch.setattr(pm, "_recreate_migrated_container", spy_recreate)
    preview = preview_port_migration(ws, listeners=[], host_reservations=[])
    res = apply_port_migration(
        ws,
        preview_digest=preview["digest"],
        confirmed=True,
        operation_id="op-stop",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
        listeners=[],
        host_reservations=[],
    )
    assert res["status"] == "completed"
    assert len(recreate_calls) == 1  # 迁移时运行中，有重建

    # 迁移后用户主动停止该容器
    mpath = ws.app_manifest_path("demo")
    m = InstanceManifest.load(mpath)
    m.desiredState = DesiredState.STOPPED
    m.status = Status.STOPPED
    m.save(mpath)
    reg2 = Registry(ws.db_path)
    reg2.open()
    try:
        with reg2.txn() as tx:
            tx.execute(
                "UPDATE instances SET desired_state = 'stopped', status = 'stopped' WHERE id = 'demo'"
            )
    finally:
        reg2.close()

    recreate_calls.clear()
    rb = rollback_port_migration(
        ws,
        operation_id="op-stop",
        route_applier=lambda _w, _c: {"ok": True, "status": "verified"},
        service_restarter=lambda _n, _w, _c: {"ok": True},
    )
    assert rb["status"] == "rolled_back"
    assert recreate_calls == []  # 回滚没有重新拉起已停容器
    after_m = InstanceManifest.load(mpath)
    assert after_m.desiredState == DesiredState.STOPPED
    assert after_m.status == Status.STOPPED


def test_bug1639_rollback_clamps_wider_live_lan_override_when_snapshot_used_default(
    tmp_path: Path,
) -> None:
    """BUG-1639：快照无实例级网段（用工作区默认 192.168.1.0/24）时，回滚不保留更宽的现场覆盖。"""
    import sqlite3

    ws, reg, identity = _seed_migration_ws(tmp_path / "ws")
    try:
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan"]))
        snap_db = tmp_path / "snap.db"
        src = sqlite3.connect(str(ws.db_path))
        dst = sqlite3.connect(str(snap_db))
        src.backup(dst)
        dst.close()
        src.close()

        # 迁移后现场新增更宽的实例级覆盖 192.168.0.0/16 与 10.0.0.0/8
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"],
                lanNetworks=["192.168.0.0/16", "10.0.0.0/8"],
            ),
        )
    finally:
        reg.close()

    live = _capture_live_auth_state(ws)
    src = sqlite3.connect(str(snap_db))
    dst = sqlite3.connect(str(ws.db_path))
    src.backup(dst)
    dst.close()
    src.close()

    _preserve_live_revocations(ws, live, snapshot_default_lan=["192.168.1.0/24"])
    reg2 = Registry(ws.db_path)
    reg2.open()
    try:
        row = reg2._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (f"visibility_lan_networks:{identity}",),
        )
        # 交集等于默认 192.168.1.0/24，不会把 192.168.0.0/16 或 10.0.0.0/8 写入
        assert row is None
    finally:
        reg2.close()


def test_bug1640_missing_lsof_and_ss_blocks_preview_instead_of_silently_skipping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1640：缺少 lsof（且无 ss 回退）时，迁移预览不得静默跳过监听占用检查。"""
    ws, reg, _ = _seed_migration_ws(tmp_path / "ws")
    reg.close()
    monkeypatch.setattr("local_webpage_access.port_migration.shutil.which", lambda _cmd: None)
    preview = preview_port_migration(ws, host_reservations=[])
    assert any("listener_probe_unavailable" in b for b in preview["blockers"])
    assert preview["inventory"]["listenerProbe"]["available"] is False


def test_tailscale_ipv6_prune_records_source_digest_and_stops_sync_reload_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tailscale IPv6 探活失败被裁剪后，必须持久化 source_digest 供 sync_visibility_model_routes 识别，避免死循环重载 Caddy。"""
    from local_webpage_access import access, lan_network, tailscale_network
    from local_webpage_access.visibility_apply import apply_route_plan, read_apply_state

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws")
    try:
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]))

        ts_snap = {
            "available": True,
            "state": "Running",
            "reason": "",
            "ipv4": "100.85.172.50",
            "ipv6": "fd7a:115c:a1e0::b834:ac32",
            "selectedIp": "100.85.172.50",
            "userSpace": False,
            "container": False,
            "runtimePath": "system",
            "tun": True,
            "interfaceVerified": True,
            "allAddressesOwned": True,
            "verifiedAddresses": ["100.85.172.50", "fd7a:115c:a1e0::b834:ac32"],
            "interfaceName": "utun7",
            "interfaceReason": "",
        }
        lan_cands = [
            {
                "ip": "10.181.237.131",
                "iface": "en0",
                "network": "10.181.237.128/25",
                "trusted": True,
            }
        ]
        plan = compile_workspace_routes_from_state(
            ws, cfg, reg, lan_evidence=lan_cands, tailscale_snapshot=ts_snap
        )
        assert any(r.address_family == "ipv6" for r in plan.routes)

        gw = StaticGateway(ws, cfg)
        loaded_text: dict[str, str] = {}

        def _fake_reload() -> None:
            loaded_text["caddyfile"] = gw.main_config_path().read_text(encoding="utf-8")

        def _fake_runtime() -> dict[str, str]:
            for line in loaded_text.get("caddyfile", "").splitlines():
                if line.startswith("# visibility-plan:"):
                    return {"_lwa_plan_digest": line.split(":", 1)[1].strip()}
            return {}

        def _fake_listener(current_plan) -> list[str]:
            # 模拟 macOS Tailscale IPv6 监听不可核实，IPv4 正常
            return [
                f"{r.listen_host}:{r.listen_port}"
                for r in current_plan.routes
                if r.address_family == "ipv6"
            ]

        res = apply_route_plan(
            gw,
            plan,
            validator=lambda _p, _t: True,
            reloader=_fake_reload,
            runtime_config_loader=_fake_runtime,
            listener_verifier=_fake_listener,
            target_probes=[],
        )
        assert res["ok"] is True
        state = read_apply_state(ws) or {}
        assert state["status"] == "verified"
        assert state["source_digest"] == plan.digest()
        assert state["applied_digest"] != plan.digest()
        assert state["applied_digest"] == res["digest"]

        # 第二次 sync_visibility_model_routes：网络指纹未变且 source_digest 命中，不得再次触发 apply_route_plan
        monkeypatch.setattr(lan_network, "lan_candidates", lambda: lan_cands)
        monkeypatch.setattr(tailscale_network, "cached_tls_snapshot", lambda: ts_snap)
        monkeypatch.setattr(StaticGateway, "detect_backend", lambda self: "caddy")
        monkeypatch.setattr(StaticGateway, "_admin_alive", lambda self: True)

        # 先写入相同网络指纹模拟首次同步完成态
        from local_webpage_access.platform_detect import detect_platform
        from local_webpage_access.visibility_sources import evidence_fingerprint

        fp = evidence_fingerprint(
            lan_candidates=lan_cands,
            tailscale_snapshot=ts_snap,
            platform=detect_platform(),
            runtime_path="system",
        )
        access._write_visibility_fingerprint(reg, fp)

        apply_calls: list[str] = []

        def _unexpected_apply(*_args, **_kwargs):
            apply_calls.append("called")
            return {"ok": True}

        monkeypatch.setattr(
            "local_webpage_access.visibility_apply.apply_route_plan", _unexpected_apply
        )
        reloaded, err = access.sync_visibility_model_routes(ws, cfg, reg)
        assert reloaded is False
        assert err is None
        assert apply_calls == [], "source_digest 命中且指纹未变时绝不可死循环重载 Caddy"

        # 当网络变化时（例如 Tailscale IPv4 变化），仍必须重新同步并调用 apply_route_plan
        changed_ts = dict(
            ts_snap,
            ipv4="100.85.172.51",
            selectedIp="100.85.172.51",
            verifiedAddresses=["100.85.172.51", "fd7a:115c:a1e0::b834:ac32"],
        )
        monkeypatch.setattr(tailscale_network, "cached_tls_snapshot", lambda: changed_ts)
        reloaded2, err2 = access.sync_visibility_model_routes(ws, cfg, reg)
        assert err2 is None
        assert reloaded2 is True
        assert len(apply_calls) == 1
    finally:
        reg.close()


def test_local_static_port_strips_alias_prefix_to_prevent_white_screen(
    tmp_path: Path,
) -> None:
    """按路径别名构建的 shared-static 应用在本机 127.0.0.1:<port> 直达时应通过 uri strip_prefix 正确提供 /<alias>/assets/* 资源。"""
    from local_webpage_access.visibility_routes import render_plan_config

    ws, cfg, reg, _ = _seed_vis_workspace(tmp_path / "ws", alias="vp-app-demo-v3")
    try:
        plan = compile_workspace_routes_from_state(ws, cfg, reg)
        local_routes = [r for r in plan.routes if r.scope == "local" and r.instance_id == "demo"]
        assert len(local_routes) == 1
        assert local_routes[0].local_alias_prefixes == ("vp-app-demo-v3",)
        caddyfile = render_plan_config(plan)
        # BUG-1647：按路径段条件剥离并仅在原路径无真实文件时改写。
        assert "\t\tpath /vp-app-demo-v3 /vp-app-demo-v3/*\n" in caddyfile
        assert "\t\tnot file {path}\n" in caddyfile
        assert "uri @lwa_alias_strip_" in caddyfile
        assert "strip_prefix /vp-app-demo-v3" in caddyfile
        assert caddyfile.index("strip_prefix /vp-app-demo-v3") < caddyfile.index("file_server")
        # 反序列化往返保留 local_alias_prefixes 且摘要一致
        roundtrip = RoutePlan.from_dict(plan.to_dict())
        assert roundtrip.digest() == plan.digest()
        assert [r for r in roundtrip.routes if r.scope == "local"][0].local_alias_prefixes == (
            "vp-app-demo-v3",
        )
    finally:
        reg.close()
