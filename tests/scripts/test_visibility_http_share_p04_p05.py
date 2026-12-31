"""P04/P05 断点补充：逐实例 HTTP 分享策略、双协议路由/核实与诊断分类。"""

from __future__ import annotations

import os
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from local_webpage_access.config import (
    NEW_GATEWAY_TLS_PORT,
    NEW_HTTP_SHARE_PORT,
    NEW_MANAGER_PORT,
    NEW_MANAGER_TLS_PORT,
    NEW_PORT_POOL_END,
    NEW_PORT_POOL_START,
    Config,
    PortPool,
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
from local_webpage_access.service_failures import (
    FAILURE_BINARY_MISSING,
    FAILURE_BLOCKED,
    FAILURE_CONFIG_INVALID,
    FAILURE_OWNERSHIP_CONFLICT,
    FAILURE_PROCESS_EXIT,
    FAILURE_RELOAD,
    FAILURE_ROUTE_VERIFY,
    FAILURE_TLS_ERROR,
    PERMANENT_RECOVERY_CATEGORIES,
    classify_start_failure,
    clear_start_failures,
    record_start_failure,
    start_failure_guidance,
)
from local_webpage_access.visibility_policy import (
    ApplicationDefaultPolicy,
    InstanceVisibilityPolicy,
    ManagementPolicy,
    WorkspaceVisibilityPolicy,
    resolve_http_share_scopes,
)
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
from local_webpage_access.visibility_status import evaluate_http_share_doctor
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    instance_http_share_scopes,
    set_instance_policy,
)


def test_http_share_policy_validation_and_resolution() -> None:
    ok = InstanceVisibilityPolicy(private=["lan", "tailscale"], httpShareScopes=["lan"])
    assert list(ok.httpShareScopes) == ["lan"]
    assert InstanceVisibilityPolicy(private=["lan"]).httpShareScopes == []
    # null / 非列表 / 未知 / 未授权 / 重复全部拒绝
    for bad in (None, "lan", ["lan", "unknown"], ["lan", "tailscale"], ["lan", "lan"]):
        with pytest.raises(ValidationError):
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=bad)
    with pytest.raises(ValidationError):
        InstanceVisibilityPolicy(private=["local"], httpShareScopes=["lan"])

    # 省略：保留原分享与变更后私网授权的交集
    assert resolve_http_share_scopes(["lan"], current=["lan", "tailscale"]) == ["lan"]
    assert resolve_http_share_scopes(["lan", "tailscale"], current=["lan"]) == ["lan"]
    assert resolve_http_share_scopes([], current=["lan"]) == []
    # 显式空数组清空；显式非空替换
    assert (
        resolve_http_share_scopes(
            ["lan", "tailscale"], current=["lan"], requested=[], requested_provided=True
        )
        == []
    )
    assert resolve_http_share_scopes(
        ["lan", "tailscale"],
        current=["lan"],
        requested=["tailscale"],
        requested_provided=True,
    ) == ["tailscale"]
    for raw in (None, "lan", ["lan", "lan"], ["unknown"], ["lan", "tailscale"]):
        with pytest.raises(ValueError):
            resolve_http_share_scopes(
                ["lan"], requested=raw, requested_provided=True
            )
    with pytest.raises(ValueError):
        resolve_http_share_scopes(["lan"], requested=None, requested_provided=True)


def _alias_ws(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, alias: bool = True):
    import local_webpage_access.visibility_routes as routes

    monkeypatch.setattr(routes, "is_port_in_use", lambda *_a, **_k: False)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    reg = Registry(ws.db_path)
    reg.open()
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=18000, routeMode="name" if alias else "port", routeHost="demo" if alias else None),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg.upsert_from_manifest(manifest)
    reg.allocate_port("demo", 18000)
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    reg.conn.execute(
        "UPDATE static_sites SET route_mode=?, route_host=? WHERE instance_id='demo'",
        ("name" if alias else "port", "demo" if alias else None),
    )
    cfg = Config(
        staticGateway="caddy",
        gatewayTls="internal",
        managerPort=NEW_MANAGER_PORT,
        gatewayTlsPort=NEW_GATEWAY_TLS_PORT,
        managerTlsPort=NEW_MANAGER_TLS_PORT,
        staticGatewayPort=NEW_HTTP_SHARE_PORT,
        portPool=PortPool(start=NEW_PORT_POOL_START, end=NEW_PORT_POOL_END),
        instanceBindHost="127.0.0.1",
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="local"),
            lanNetworks=["192.168.1.0/24"],
            applicationDefault=ApplicationDefaultPolicy(private=[]),
        ),
    )
    evidence = [
        {
            "interface": "eth0",
            "address": "192.168.1.10",
            "prefixlen": 24,
            "network": "192.168.1.10/24",
            "source": "test",
            "trusted": True,
            "unavailableReason": None,
        }
    ]
    return ws, reg, cfg, evidence


def test_share_routes_render_http_on_share_port_without_changing_https_tls_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch, alias=True)
    try:
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
        )
        state = get_instance_state(reg, "demo")
        assert state is not None and list(state["http_share_scopes"]) == ["lan"]
        assert instance_http_share_scopes(reg, state["identity"], list(state.get("private_scope") or []))[0] == ["lan"]
        plan = compile_workspace_routes_from_state(
            ws, cfg, reg, lan_evidence=evidence
        )
        https = [
            r for r in plan.routes if r.scope == "private" and r.protocol == "https"
        ]
        shares = [
            r for r in plan.routes if r.scope == "private" and r.protocol == "http"
        ]
        assert len(https) == 1 and len(shares) == 1
        https_route, share_route = https[0], shares[0]
        assert https_route.listen_port == NEW_GATEWAY_TLS_PORT
        assert https_route.tls == "internal"
        assert https_route.tls_names == ("192.168.1.10",)
        assert share_route.listen_port == NEW_HTTP_SHARE_PORT
        assert share_route.tls == "off"
        assert share_route.access_mode == "lan"
        assert share_route.tls_names == ()
        assert share_route.instance_identity == state["identity"]
        https_before = (
            https_route.listen_port,
            https_route.protocol,
            https_route.tls,
            https_route.tls_names,
        )
        # 关闭 HTTP 分享不影响 HTTPS 主入口/证书主体
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=[]),
        )
        plan2 = compile_workspace_routes_from_state(
            ws, cfg, reg, lan_evidence=evidence
        )
        assert not [r for r in plan2.routes if r.scope == "private" and r.protocol == "http"]
        https2 = [r for r in plan2.routes if r.scope == "private" and r.protocol == "https"]
        assert len(https2) == 1
        assert (
            https2[0].listen_port,
            https2[0].protocol,
            https2[0].tls,
            https2[0].tls_names,
        ) == https_before
    finally:
        reg.close()


def test_root_path_share_uses_dedicated_share_http_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch, alias=False)
    try:
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
        )
        plan = compile_workspace_routes_from_state(
            ws, cfg, reg, lan_evidence=evidence
        )
        private = [r for r in plan.routes if r.scope == "private"]
        https = [r for r in private if r.protocol == "https"]
        shares = [r for r in private if r.protocol == "http"]
        assert len(https) == 1 and len(shares) == 1
        assert shares[0].listen_port != https[0].listen_port
        assert NEW_PORT_POOL_START <= shares[0].listen_port <= NEW_PORT_POOL_END
        assert shares[0].tls == "off" and shares[0].tls_names == ()
        # 映射用途标明 share_http；再次编译不改变端口
        plan2 = compile_workspace_routes_from_state(
            ws, cfg, reg, lan_evidence=evidence
        )
        shares2 = [r for r in plan2.routes if r.scope == "private" and r.protocol == "http"]
        assert shares2[0].listen_port == shares[0].listen_port
        row = reg._fetchone(
            "SELECT value FROM workspace_meta WHERE key = 'visibility_private_gateway_ports'"
        )
        mapping = json.loads(row["value"])
        assert any(
            item.get("purpose") == "share_http" and int(item.get("port")) == shares[0].listen_port
            for item in mapping.values()
            if isinstance(item, dict)
        )
    finally:
        reg.close()


def _snapshot(entries: list[dict], *, restricted: bool = False, runtime: str = "ok", listeners: bool = True):
    return {
        "instances": {"demo": {"httpShare": {"corrupt": False, "entries": entries}}},
        "orphanRoutes": [],
        "gateway": {"restricted": restricted},
        "runtime": {"status": runtime},
        "listeners": {"available": listeners},
    }


def _entry(**overrides):
    base = {
        "scope": "lan",
        "listenHost": "192.168.1.10",
        "listenPort": 17880,
        "pathPrefix": "/demo/",
        "expected": True,
        "actual": True,
        "verified": True,
    }
    base.update(overrides)
    return base


def test_http_share_doctor_states() -> None:
    ok = evaluate_http_share_doctor(_snapshot([_entry()]))
    assert ok["status"] == "ok" and ok["verified"]
    disabled = evaluate_http_share_doctor(_snapshot([]))
    assert disabled["status"] == "ok"
    missing = evaluate_http_share_doctor(_snapshot([_entry(actual=False, verified=False)]))
    assert missing["status"] == "fail" and "缺失" in missing["detail"]
    residual = evaluate_http_share_doctor(
        _snapshot([_entry(expected=False, actual=True, verified=False)])
    )
    assert residual["status"] == "fail" and "残留" in residual["detail"]
    unverified = _entry(verified=False, risk="监听未核实")
    # 网关受限/运行状态未知/监听证据缺失：待核实 WARN 而非误报 FAIL
    for kwargs in (
        {"restricted": True},
        {"runtime": "unknown"},
        {"listeners": False},
    ):
        warn = evaluate_http_share_doctor(_snapshot([unverified], **kwargs))
        assert warn["status"] == "warn", kwargs
    fail = evaluate_http_share_doctor(_snapshot([unverified]))
    assert fail["status"] == "fail"
    corrupt = _snapshot([_entry()])
    corrupt["instances"]["demo"]["httpShare"]["corrupt"] = True
    assert evaluate_http_share_doctor(corrupt)["status"] == "warn"
    orphan = _snapshot([])
    orphan["orphanRoutes"] = [
        {"scope": "private", "protocol": "http", "listenHost": "192.168.1.10", "listenPort": 17880}
    ]
    assert evaluate_http_share_doctor(orphan)["status"] == "fail"
    remote_mgmt = evaluate_http_share_doctor(
        _snapshot([]),
        plan=SimpleNamespace(
            routes=[
                SimpleNamespace(
                    scope="management",
                    protocol="http",
                    access_mode="lan",
                    listen_host="192.168.1.10",
                    listen_port=9443,
                )
            ]
        ),
    )
    assert remote_mgmt["status"] == "fail" and "明文" in remote_mgmt["detail"]


def test_listener_routes_mismatch_rejects_protocol_and_tls_mismatches() -> None:
    from local_webpage_access.visibility_apply import _listener_routes_mismatch

    mixed = [
        SimpleNamespace(protocol="https"),
        SimpleNamespace(protocol="http"),
    ]
    assert "多种协议" in (_listener_routes_mismatch({}, mixed, "127.0.0.1:1", set()) or "")
    https_missing_tls = _listener_routes_mismatch(
        {"tls_connection_policies": []},
        [SimpleNamespace(protocol="https")],
        "127.0.0.1:1",
        set(),
    )
    assert https_missing_tls and "未启用 TLS" in https_missing_tls
    http_with_tls = _listener_routes_mismatch(
        {"tls_connection_policies": [{}]},
        [SimpleNamespace(protocol="http")],
        "127.0.0.1:1",
        set(),
    )
    assert http_with_tls and "启用了 TLS" in http_with_tls


def test_default_probe_rejects_http_to_https_redirect() -> None:
    from local_webpage_access.visibility_apply import _default_probe

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "https://example.test/")
                self.end_headers()
                return
            body = b"ok-marker"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):  # noqa: ARG002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        assert _default_probe({"url": f"http://127.0.0.1:{port}/ok", "expect_status": [200]}) is True
        # HTTP 分享入口遇 HTTPS 强跳不得判成功（即使允许 3xx 也不行）
        assert _default_probe({"url": f"http://127.0.0.1:{port}/redirect", "expect_status": [200]}) is False
        assert _default_probe({"url": f"http://127.0.0.1:{port}/redirect", "expect_status": [302]}) is False
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("外部进程占用，非本工作区归属", FAILURE_OWNERSHIP_CONFLICT),
        ("caddy 未找到，请安装", FAILURE_BINARY_MISSING),
        ("Caddyfile 配置校验失败：语法错误", FAILURE_CONFIG_INVALID),
        ("HTTPS 入口证书无效 tls handshake failed", FAILURE_TLS_ERROR),
        ("reload 重载失败", FAILURE_RELOAD),
        ("工作区启动守卫 blocked：recovery_required", FAILURE_BLOCKED),
        ("路由核实探测失败", FAILURE_ROUTE_VERIFY),
        ("child exited code 1", FAILURE_PROCESS_EXIT),
        ("", FAILURE_PROCESS_EXIT),
    ],
)
def test_gateway_failure_classification_and_guidance(message: str, expected: str) -> None:
    assert classify_start_failure(message) == expected
    guidance = start_failure_guidance(expected)
    assert guidance and all(isinstance(item, str) and item for item in guidance)
    # 手工停用不是永久性故障；缺依赖/配置/归属问题停止自动循环
    assert FAILURE_PROCESS_EXIT not in PERMANENT_RECOVERY_CATEGORIES
    assert {
        FAILURE_BINARY_MISSING,
        FAILURE_CONFIG_INVALID,
        FAILURE_OWNERSHIP_CONFLICT,
        FAILURE_BLOCKED,
    }.issubset(set(PERMANENT_RECOVERY_CATEGORIES))


def test_record_and_clear_start_failure_updates_category() -> None:
    from local_webpage_access.gateway_service import GatewayState

    state = GatewayState(enabled=True)
    record_start_failure(state, "HTTPS 入口证书异常", source="autostart")
    assert state.consecutive_start_failures == 1
    assert state.last_failure_category == FAILURE_TLS_ERROR
    clear_start_failures(state)
    assert state.consecutive_start_failures == 0
    assert state.last_start_error is None
    assert state.last_failure_category is None


# ---------------------------------------------------------------------------
# P04～P05 审计缺陷回归（BUG-1558 ～ BUG-1563）
# ---------------------------------------------------------------------------


def test_preview_digest_binds_gateway_plain_port_and_static_gateway(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1558：改分享端口/网关后端必须使旧确认摘要失效。"""
    from local_webpage_access.visibility_service import preview_instance_policy

    ws, reg, cfg, _evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        target = InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])

        def digest(config) -> str:  # noqa: ANN001
            return preview_instance_policy(reg, "demo", target, config=config)[
                "confirmation_digest"
            ]

        base = digest(cfg.model_copy(update={"gatewayPlainPort": 17880}))
        assert base == digest(cfg.model_copy(update={"gatewayPlainPort": 17880}))
        assert base != digest(cfg.model_copy(update={"gatewayPlainPort": 17888}))
        assert digest(cfg.model_copy(update={"staticGateway": "builtin"})) != digest(cfg)
    finally:
        reg.close()


def _route(**overrides):
    base = dict(
        scope="private",
        access_mode="lan",
        instance_id="demo",
        instance_identity="id-demo",
        protocol="http",
        allowed_sources=(),
        serve="proxy",
        upstream_port=18000,
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def test_effective_mismatch_requires_https_primary_entry_under_internal_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1559：内部 HTTPS 下仅剩 HTTP 分享路由时必须判定为失配。"""
    import local_webpage_access.visibility_apply as va
    import local_webpage_access.visibility_routes as vr
    from local_webpage_access.visibility_service import (
        _instance_effective_route_mismatch,
    )

    ws, reg, cfg, _evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        routes_holder: dict[str, list] = {"routes": []}
        monkeypatch.setattr(
            vr, "load_route_manifest", lambda _ws: SimpleNamespace(**routes_holder)
        )
        monkeypatch.setattr(va, "read_apply_state", lambda _ws: None)
        target = InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])

        routes_holder["routes"] = [_route(protocol="http")]
        mismatch, reasons = _instance_effective_route_mismatch(
            ws, "demo", "id-demo", None, target, config=cfg
        )
        assert mismatch is True
        assert any("HTTPS 主入口" in reason for reason in reasons)

        routes_holder["routes"] = [_route(protocol="https"), _route(protocol="http")]
        mismatch, reasons = _instance_effective_route_mismatch(
            ws, "demo", "id-demo", None, target, config=cfg
        )
        assert (mismatch, reasons) == (False, [])
    finally:
        reg.close()


def test_verify_visibility_requires_https_primary_entry_under_internal_tls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1559：适配器核实同样不得把 HTTP 分享路由当作 HTTPS 主入口。"""
    import local_webpage_access.visibility_gateway_adapter as adapter_mod

    ws, reg, cfg, _evidence = _alias_ws(tmp_path, monkeypatch)
    reg.close()

    class _Plan:
        def __init__(self, routes) -> None:  # noqa: ANN001
            self.routes = routes

        def digest(self) -> str:
            return "digest"

    monkeypatch.setattr(
        adapter_mod,
        "read_apply_state",
        lambda _ws: {"status": "verified", "applied_digest": "digest"},
    )
    monkeypatch.setattr(adapter_mod, "instance_route_target_issue", lambda *_a: (None, None))
    adapter = object.__new__(adapter_mod.StaticVisibilityGateway)
    adapter.ws = ws
    adapter.config = cfg
    plan = {
        "operation_id": "op",
        "instance_id": "demo",
        "instance_identity": "id-demo",
        "target_policy": {"private": ["lan"], "httpShareScopes": ["lan"]},
    }
    result = {"ok": True, "targetsVerified": True}

    adapter._applied = {"op": _Plan([_route(protocol="http")])}
    assert adapter.verify_visibility(plan, result)["ok"] is False
    adapter._applied = {"op": _Plan([_route(protocol="https"), _route(protocol="http")])}
    assert adapter.verify_visibility(plan, result)["ok"] is True


def test_agent_preview_rejects_explicit_null_and_conflicting_share_keys() -> None:
    """BUG-1560：显式 null 与 camel/snake 冲突必须拒绝，不得静默保留。"""
    from local_webpage_access.agent.service import AgentService, AgentServiceError

    stub = SimpleNamespace(_require=lambda *_a: None)
    base = {"action": "set_private", "instanceId": "demo"}
    for payload in (
        {**base, "httpShareScopes": None},
        {**base, "http_share_scopes": None},
    ):
        with pytest.raises(AgentServiceError, match="null"):
            AgentService.preview_visibility(stub, payload)
    with pytest.raises(AgentServiceError, match="不一致"):
        AgentService.preview_visibility(
            stub, {**base, "httpShareScopes": ["lan"], "http_share_scopes": []}
        )


def test_cli_http_share_rejects_empty_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1561：纯逗号/空片段必须报错，而非静默清空分享。"""
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, reg, cfg, _evidence = _alias_ws(tmp_path, monkeypatch)
    reg.close()
    cfg.save(ws.config_path)
    runner = CliRunner()
    for raw in (",", "lan,,tailscale", "lan,"):
        res = runner.invoke(
            app,
            [
                "--workspace",
                str(ws.root),
                "access",
                "set",
                "demo",
                "--http-share",
                raw,
                "--preview",
                "--json",
            ],
        )
        assert res.exit_code != 0, (raw, res.stdout)
        assert "空片段" in (res.stdout + (res.stderr if res.stderr_bytes else "")), (
            raw,
            res.stdout,
        )


def test_residual_http_routes_are_flagged_even_without_https_or_private_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1562：内部 HTTPS 下任何私网 HTTP 残留路由都参与残留核查。"""
    from local_webpage_access.visibility_routes import write_route_manifest
    from local_webpage_access.visibility_status import collect_visibility_snapshot

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    try:
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"]),
        )
        full = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        http_only = type(full)(
            workspace_id=full.workspace_id,
            routes=tuple(
                r for r in full.routes if r.scope == "private" and r.protocol == "http"
            ),
            policy_revision=full.policy_revision,
        )
        assert http_only.routes
        write_route_manifest(ws, http_only)
        for private, share in ((["lan"], []), ([], [])):
            set_instance_policy(
                reg,
                "demo",
                InstanceVisibilityPolicy(private=private, httpShareScopes=share),
            )
            snap = collect_visibility_snapshot(
                ws, config=cfg, registry=reg, gateway_running=True
            )
            demo = snap["instances"]["demo"]
            entries = demo["httpShare"]["entries"]
            assert entries and all(e["expected"] is False and e["actual"] for e in entries), (
                private,
                entries,
            )
            assert evaluate_http_share_doctor(snap)["status"] == "fail"
            assert not any(
                str(url).startswith("http://192.168.1.10:") for url in _urls(demo.get("recommendedUrls"))
            )
    finally:
        reg.close()


def _urls(value) -> list[str]:  # noqa: ANN001
    urls: list[str] = []
    for item in value or []:
        urls.append(str(item.get("url") if isinstance(item, dict) else item))
    return urls


def test_degraded_gateway_supervisor_does_not_reload_every_poll(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1563：重试上限后降级等待期间，无人工变更不得周期性复核/重载网关。"""
    import local_webpage_access.gateway_service as gs
    from local_webpage_access.errors import LifecycleError

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(
        "staticGateway: caddy\nmanagerPort: 17800\n", encoding="utf-8"
    )
    cfg = Config(staticGateway="caddy")
    calls = {"start": 0, "verify": 0, "polls": 0}

    started = {"done": False}

    def fake_start(_ws, _cfg):  # noqa: ANN001
        if started["done"]:
            raise LifecycleError("route verify failed")
        started["done"] = True

    def fake_verify(_ws, _cfg):  # noqa: ANN001
        calls["verify"] += 1
        return "恢复后路由核实失败：probe mismatch"

    monkeypatch.setattr(gs, "start_gateway", fake_start)
    monkeypatch.setattr(gs, "_verify_recovered_routes", fake_verify)
    monkeypatch.setattr(gs, "is_gateway_running", lambda *_a, **_k: True)
    monkeypatch.setattr(gs, "_refresh_gateway_capability", lambda *_a, **_k: None)
    monkeypatch.setattr(gs, "_load_recovery_config", lambda _ws, current: current)
    monkeypatch.setattr(gs, "classify_start_failure", lambda _m: gs.FAILURE_ROUTE_VERIFY)

    real_wait = threading.Event.wait

    def counting_wait(self, timeout=None):  # noqa: ANN001
        calls["polls"] += 1
        if calls["polls"] > 12:
            self.set()
            return True
        return real_wait(self, 0)

    monkeypatch.setattr(threading.Event, "wait", counting_wait)
    gs.run_gateway_foreground(
        ws, cfg, poll_interval=0.01, max_recovery_attempts=1, recovery_backoff=0.0
    )
    # 初次核实（进入降级前的 1 次）之外，无变更的降级轮询不得再触发复核。
    assert calls["verify"] <= 1, calls


def test_a03_a04_tailscale_only_and_dual_scope_share_route_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A03/A04：Tailscale 单独分享、双范围独立启停与撤销后重新授权不恢复 HTTP。"""
    import local_webpage_access.visibility_routes as routes

    monkeypatch.setattr(routes, "is_port_in_use", lambda *_a, **_k: False)
    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch, alias=True)
    ts_snapshot = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "interfaceVerified": True,
        "interfaceChecks": {
            "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "utun4"}
        },
    }

    def compile_plan():
        return compile_workspace_routes_from_state(
            ws,
            cfg,
            reg,
            lan_evidence=evidence,
            tailscale_snapshot=ts_snapshot,
        )

    def by_scope_protocol(plan):
        return {
            (r.access_mode, r.protocol): r
            for r in plan.routes
            if r.scope == "private"
        }

    def stable(route):
        data = dict(route.canonical())
        data.pop("route_version", None)
        data.pop("policy_revision", None)
        return data

    try:
        # 仅授权 Tailscale：只有 Tailnet HTTPS；开启分享后只新增 Tailnet HTTP。
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["tailscale"], httpShareScopes=[]),
        )
        ts_only = by_scope_protocol(compile_plan())
        assert set(ts_only) == {("tailscale", "https")}
        ts_https_before = stable(ts_only[("tailscale", "https")])

        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["tailscale"], httpShareScopes=["tailscale"]),
        )
        ts_shared = by_scope_protocol(compile_plan())
        assert set(ts_shared) == {("tailscale", "https"), ("tailscale", "http")}
        ts_http = ts_shared[("tailscale", "http")]
        assert ts_http.listen_host == "100.64.0.8"
        assert ts_http.listen_port == NEW_HTTP_SHARE_PORT
        assert ts_http.allowed_sources == ("100.64.0.0/10",)
        assert ts_http.tls == "off" and ts_http.tls_names == ()
        assert stable(ts_shared[("tailscale", "https")]) == ts_https_before

        # 加入 LAN 授权但只分享 Tailscale：LAN 只有 HTTPS，路由集不含 LAN HTTP。
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan", "tailscale"], httpShareScopes=["tailscale"]
            ),
        )
        dual_ts_share = by_scope_protocol(compile_plan())
        assert set(dual_ts_share) == {
            ("lan", "https"),
            ("tailscale", "https"),
            ("tailscale", "http"),
        }
        lan_https_baseline = stable(dual_ts_share[("lan", "https")])

        # 双授权仅 LAN 分享：Tailnet HTTP 消失，LAN HTTP 与 LAN HTTPS 独立。
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan", "tailscale"], httpShareScopes=["lan"]),
        )
        dual_lan_share = by_scope_protocol(compile_plan())
        assert set(dual_lan_share) == {
            ("lan", "https"),
            ("lan", "http"),
            ("tailscale", "https"),
        }
        assert stable(dual_lan_share[("lan", "https")]) == lan_https_baseline
        lan_http = dual_lan_share[("lan", "http")]
        assert lan_http.listen_host == "192.168.1.10"
        assert lan_http.listen_port == NEW_HTTP_SHARE_PORT
        assert lan_http.allowed_sources == ("192.168.1.0/24",)
        assert lan_http.tls == "off" and lan_http.tls_names == ()
        assert stable(dual_lan_share[("tailscale", "https")]) == ts_https_before

        # 双开：同分享端口、各自监听 IP，路径/来源/协议精确匹配。
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan", "tailscale"], httpShareScopes=["lan", "tailscale"]
            ),
        )
        both = by_scope_protocol(compile_plan())
        assert set(both) == {
            ("lan", "https"),
            ("lan", "http"),
            ("tailscale", "https"),
            ("tailscale", "http"),
        }
        assert both[("lan", "http")].listen_port == NEW_HTTP_SHARE_PORT
        assert both[("tailscale", "http")].listen_port == NEW_HTTP_SHARE_PORT
        assert both[("lan", "http")].listen_host != both[("tailscale", "http")].listen_host

        # 撤销 Tailscale 私网后再重新授权：Tailscale HTTPS 恢复，HTTP 分享不复活。
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan"], httpShareScopes=[]),
        )
        revoked = by_scope_protocol(compile_plan())
        assert set(revoked) == {("lan", "https")}
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan", "tailscale"], httpShareScopes=[]),
        )
        reauthorized = by_scope_protocol(compile_plan())
        assert set(reauthorized) == {("lan", "https"), ("tailscale", "https")}
        assert stable(reauthorized[("lan", "https")]) == lan_https_baseline
        assert stable(reauthorized[("tailscale", "https")]) == ts_https_before
    finally:
        reg.close()


@pytest.mark.parametrize(
    ("admin_after_start", "caddy_missing", "expected"),
    [
        (False, False, FAILURE_PROCESS_EXIT),
        (True, False, FAILURE_OWNERSHIP_CONFLICT),
        (False, True, FAILURE_BINARY_MISSING),
    ],
)
def test_real_start_failure_messages_map_to_the_right_recovery_category(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    admin_after_start: bool,
    caddy_missing: bool,
    expected: str,
) -> None:
    """start_gateway 的真实报错须分到正确类别：进程退出要重试，不得误判为归属冲突。"""
    import local_webpage_access.gateway_service as gs
    from local_webpage_access.config import load_config
    from local_webpage_access.errors import LifecycleError
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.static_gateway import StaticGateway

    ws = Workspace(tmp_path / "ws")
    init_workspace(ws.root, static_gateway="caddy", start_manager=False)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    if not caddy_missing:
        fake = bin_dir / "caddy"
        fake.write_text("#!/bin/sh\necho v2.10.0\n", encoding="utf-8")
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    admin = {"alive": False}

    def failed_start(_self: StaticGateway) -> bool:
        admin["alive"] = admin_after_start
        return False

    monkeypatch.setattr(StaticGateway, "_admin_alive", lambda _self, **_kw: admin["alive"])
    monkeypatch.setattr(StaticGateway, "caddy_start", failed_start)
    monkeypatch.setattr(
        StaticGateway, "inspect_caddy_owner", lambda _self: {"owner": "system_caddy"}
    )
    with pytest.raises(LifecycleError) as exc:
        gs.start_gateway(ws, load_config(ws))
    assert classify_start_failure(str(exc.value)) == expected, str(exc.value)
    if not caddy_missing:
        state = gs.read_state(ws)
        assert state is not None and state.enabled is True
        assert state.last_failure_category == expected


def test_a20_gateway_recovery_bounded_retry_permanent_and_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A20：受监管 Caddy 失败分类/有界重试/永久故障停止/等待期间停用。"""
    import local_webpage_access.gateway_service as gs
    from local_webpage_access.errors import LifecycleError
    from local_webpage_access.gateway_service import GatewayState, read_state, write_state

    def _workspace(name: str) -> tuple[Workspace, Config]:
        ws = Workspace(tmp_path / name)
        ws.ensure_workspace_dirs()
        ws.config_path.write_text(
            "staticGateway: caddy\nmanagerPort: 17800\n", encoding="utf-8"
        )
        write_state(ws, GatewayState(enabled=True, port=17843, admin_port=2019))
        return ws, Config(staticGateway="caddy")

    # 1) 仅 caddy 后端进入监管；builtin 不启动也不接管。
    builtin_cfg = Config(staticGateway="builtin")
    builtin_calls: list[str] = []
    monkeypatch.setattr(gs, "start_gateway", lambda *_a, **_k: builtin_calls.append("start"))
    assert gs.run_gateway_foreground(tmp_path / "no-ws", builtin_cfg) == 2
    assert builtin_calls == []

    # 2) 可重试故障：有界重试达到上限后停止，记录次数、类别与停止原因，不再循环。
    ws, cfg = _workspace("bounded")
    calls: list[str] = []
    monkeypatch.setattr(
        gs, "start_gateway", lambda *_a, **_k: (calls.append("start"), (_ for _ in ()).throw(LifecycleError("caddy 退出")))
    )
    monkeypatch.setattr(gs, "classify_start_failure", lambda _m: FAILURE_PROCESS_EXIT)
    monkeypatch.setattr(gs, "_refresh_gateway_capability", lambda *_a, **_k: None)
    monkeypatch.setattr(gs, "_load_recovery_config", lambda _ws, current: current)
    rc = gs.run_gateway_foreground(
        ws, cfg, poll_interval=0.001, max_recovery_attempts=2,
        recovery_backoff=0.0, recovery_max_backoff=0.0,
    )
    assert rc == 1
    assert calls == ["start", "start"]
    st = read_state(ws)
    assert st is not None and st.enabled is True
    assert st.recovery_attempts == 2
    assert st.recovery_next_retry_at is None
    assert st.last_failure_category == FAILURE_PROCESS_EXIT
    assert FAILURE_PROCESS_EXIT in (st.recovery_stopped_reason or "")

    # 3) 永久故障（缺 Caddy/配置错误/归属冲突/阻断）只尝试一次即停止并给出原因。
    ws_p, cfg_p = _workspace("permanent")
    calls_p: list[str] = []
    monkeypatch.setattr(
        gs, "start_gateway", lambda *_a, **_k: (calls_p.append("start"), (_ for _ in ()).throw(LifecycleError("caddy 不可用")))
    )
    monkeypatch.setattr(gs, "classify_start_failure", lambda _m: FAILURE_BINARY_MISSING)
    rc = gs.run_gateway_foreground(
        ws_p, cfg_p, poll_interval=0.001, max_recovery_attempts=5,
        recovery_backoff=0.0, recovery_max_backoff=0.0,
    )
    assert rc == 1 and calls_p == ["start"]
    st_p = read_state(ws_p)
    assert st_p is not None and st_p.recovery_attempts == 1
    assert FAILURE_BINARY_MISSING in (st_p.recovery_stopped_reason or "")

    # 4) 退避等待期间用户主动停用：立即终止恢复，不再调用 start_gateway。
    ws_d, cfg_d = _workspace("disabled")
    calls_d: list[str] = []
    monkeypatch.setattr(
        gs, "start_gateway", lambda *_a, **_k: (calls_d.append("start"), (_ for _ in ()).throw(LifecycleError("caddy 退出")))
    )
    monkeypatch.setattr(gs, "classify_start_failure", lambda _m: FAILURE_RELOAD)
    real_wait = threading.Event.wait

    def disable_once(self, timeout=None):  # noqa: ANN001
        state = read_state(ws_d)
        if state is not None and state.enabled:
            state.enabled = False
            write_state(ws_d, state)
        real_wait(self, 0.001)
        return False

    monkeypatch.setattr(threading.Event, "wait", disable_once)
    rc = gs.run_gateway_foreground(
        ws_d, cfg_d, poll_interval=0.01, max_recovery_attempts=5,
        recovery_backoff=0.05, recovery_max_backoff=0.05,
    )
    assert rc == 0 and calls_d == ["start"]
    st_d = read_state(ws_d)
    assert st_d is not None and st_d.enabled is False


def test_http_share_preview_binds_concrete_candidate_and_rejects_stale_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import shutil

    import local_webpage_access.lan_network as lan
    import local_webpage_access.visibility_routes as routes
    import local_webpage_access.visibility_service as service
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
    from local_webpage_access.visibility_policy import VisibilityPolicyError

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch, alias=False)
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(ws.root / "host"))
    monkeypatch.setattr(lan, "lan_candidates", lambda: evidence)
    target = InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])
    full = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
    routes.write_route_manifest(ws, full)
    reg.close()
    backup = tmp_path / "before-preview"
    shutil.copytree(ws.root, backup)
    reg = Registry(ws.db_path)
    reg.open()
    gateway = StaticVisibilityGateway(ws, cfg)
    before = service.preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
    before_routes = before["added"][0]["routes"]
    assert len(before_routes) == 1
    candidate = before_routes[0]["listen_port"]
    reg.close()

    shutil.rmtree(ws.root)
    shutil.move(backup, ws.root)
    reg = Registry(ws.db_path)
    reg.open()
    monkeypatch.setattr(routes, "is_port_in_use", lambda port, *a, **k: port == candidate)
    after = service.preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
    after_routes = after["added"][0]["routes"]
    assert len(after_routes) == 1
    assert after_routes[0]["listen_port"] != candidate
    assert after["previewDigest"] != before["previewDigest"]
    with pytest.raises(VisibilityPolicyError, match="预览已过期") as exc:
        service.apply_policy_change(
            reg,
            "demo",
            target,
            config=cfg,
            gateway=gateway,
            preview_digest=before["previewDigest"],
            expected_revision=before["policy_revision"],
            confirmed=True,
            operation_id="digest-candidate-drift",
        )
    assert getattr(exc.value, "code", None) == service.VisibilityServiceCode.STALE_PREVIEW
    reg.close()


def test_effective_route_mismatch_compares_live_sources_and_blocks_share_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import local_webpage_access.lan_network as lan
    from local_webpage_access.visibility_routes import write_route_manifest
    from local_webpage_access.visibility_service import preview_instance_policy
    from local_webpage_access.visibility_status import collect_visibility_snapshot

    monkeypatch.setattr(lan, "lan_candidates", lambda: evidence)
    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(
            private=["lan"], httpShareScopes=["lan"], lanNetworks=["192.168.1.0/24"]
        ),
    )
    full = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
    write_route_manifest(ws, full)
    target = InstanceVisibilityPolicy(
        private=["lan"], httpShareScopes=["lan"], lanNetworks=["192.168.1.20/32"]
    )
    set_instance_policy(reg, "demo", target)
    preview = preview_instance_policy(reg, "demo", target, config=cfg)
    assert preview["effectiveMismatch"] is True
    assert preview["changed"] is True
    assert preview["repair_actions"]
    assert any("192.168.1.0/24" in reason and "192.168.1.20/32" in reason
               for reason in preview["effectiveMismatchReasons"])

    snapshot = collect_visibility_snapshot(
        ws,
        config=cfg,
        registry=reg,
        gateway_running=True,
        host_ports={"demo": 18000},
        runtime_loader=lambda: {"digest": full.digest()},
        listener_checker=lambda _plan: True,
        host_port_checker=lambda *_a: True,
    )
    item = snapshot["instances"]["demo"]
    share = item["httpShare"]["entries"][0]
    assert item["httpShare"]["status"] == "unverified"
    assert share["verified"] is False
    assert share["url"] is None
    assert share["httpsPreserved"] is True
    assert "来源限制" in share["risk"]
    assert evaluate_http_share_doctor(snapshot)["status"] == "fail"
    reg.close()


def test_http_share_requires_available_backend_and_verified_https_primary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.visibility_routes import write_route_manifest
    from local_webpage_access.visibility_status import collect_visibility_snapshot

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan"], httpShareScopes=["lan"])
    )
    full = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
    for case in ("control", "backend_down", "missing_https"):
        plan = full
        if case == "missing_https":
            plan = type(full)(
                workspace_id=full.workspace_id,
                routes=tuple(route for route in full.routes if route.protocol == "http"),
                policy_revision=full.policy_revision,
            )
        write_route_manifest(ws, plan)
        snapshot = collect_visibility_snapshot(
            ws,
            config=cfg,
            registry=reg,
            gateway_running=True,
            host_ports={"demo": 18000},
            runtime_loader=lambda: {"digest": plan.digest()},
            listener_checker=lambda _plan: (
                ["127.0.0.1:18000"] if case == "backend_down" else True
            ),
            host_port_checker=lambda *_a: case != "backend_down",
        )
        item = snapshot["instances"]["demo"]
        share = item["httpShare"]["entries"][0]
        if case == "control":
            assert item["httpShare"]["status"] == "verified"
            assert share["url"]
            assert evaluate_http_share_doctor(snapshot)["status"] == "ok"
        else:
            assert item["httpShare"]["status"] == "unverified"
            assert share["verified"] is False
            assert share["url"] is None
            assert evaluate_http_share_doctor(snapshot)["status"] == "fail"
        if case == "backend_down":
            assert item["hostPort"]["status"] == "missing"
            assert "后端" in share["risk"]
        if case == "missing_https":
            assert share["httpsPreserved"] is False
            assert "HTTPS 主入口" in share["risk"]
    reg.close()


def test_static_enable_and_reload_apply_verified_plan_without_legacy_fragments(tmp_path, monkeypatch):
    from local_webpage_access import visibility_gateway_adapter as adapter
    from local_webpage_access.consistency import check_aliases, check_caddy
    from local_webpage_access.static_gateway import StaticGateway
    from local_webpage_access.visibility_routes import write_route_manifest

    ws, reg, cfg, evidence = _alias_ws(tmp_path, monkeypatch)
    gw = StaticGateway(ws, cfg)
    monkeypatch.setattr(gw, "detect_backend", lambda: "caddy")
    monkeypatch.setattr(adapter, "load_config", lambda _: cfg)
    monkeypatch.setattr(
        adapter, "compile_workspace_routes_from_state",
        lambda *a, **kw: compile_workspace_routes_from_state(*a, lan_evidence=evidence, **kw),
    )
    plans = []

    def apply(self, plan, **kwargs):
        from local_webpage_access.visibility_apply import _write_state

        plans.append(plan)
        write_route_manifest(ws, plan)
        _write_state(
            ws,
            {
                "status": "verified",
                "stage": "verified",
                "applied_digest": plan.digest(),
                "applied_plan": plan.to_dict(),
                "block_reuse": False,
            },
        )
        return {"ok": True, "status": "verified"}

    monkeypatch.setattr(adapter.StaticVisibilityGateway, "_apply_with_probes", apply)
    try:
        path = ws.app_manifest_path("demo")
        manifest = InstanceManifest.load(path)
        manifest.static.enabled = False
        manifest.save(path)
        public = ws.app_public("demo")
        public.mkdir(parents=True, exist_ok=True)
        gw.enable("demo", 18001, public, alias="demo", spa_fallback=True, precompressed=True)
        assert not gw.site_config_path("demo").exists()
        assert not ws.app_alias_config("demo").exists()
        assert gw.is_enabled("demo") and gw.has_static_route("demo", 18001)
        assert not gw.has_static_route("demo", 18000)
        local = next(r for r in plans[0].routes if r.scope == "local")
        assert local.spa_fallback and local.precompressed
        assert any(r.upstream_port == 18001 and "demo" in r.aliases for r in plans[0].routes)
        gw.reload_all()
        assert len(plans) == 2 and not any(r.scope == "local" for r in plans[1].routes)
        gw.site_config_path("demo").parent.mkdir(parents=True, exist_ok=True)
        gw.site_config_path("demo").write_text("legacy")
        (ws.static_gateway / "Caddyfile").write_text("# inline")
        assert not gw.is_enabled("demo")
        assert check_aliases(ws, cfg, reg) == check_caddy(ws, cfg, reg) == []
    finally:
        reg.close()
