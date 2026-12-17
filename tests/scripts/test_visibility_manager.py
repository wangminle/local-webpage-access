"""W05：管理面范围、Host/Origin/令牌/Agent 边界、HTTPS 与防失联测试。"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from local_webpage_access.config import Config, PortPool, load_config
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.paths import Workspace
from local_webpage_access.visibility_manager import (
    ManagerRequestContext,
    apply_management_change,
    ca_trust_guide,
    evaluate_manager_request,
    inspect_certificate,
    management_tls_requirements,
    preview_management_change,
    validate_management_certificate,
)
from local_webpage_access.visibility_policy import (
    ManagementPolicy,
    VisibilityPolicyError,
)


def _ctx(**overrides) -> ManagerRequestContext:
    base = dict(client_host="127.0.0.1", host_header="127.0.0.1:17800", method="GET")
    base.update(overrides)
    return ManagerRequestContext(**base)


def test_local_scope_allows_direct_loopback_but_not_gateway_forwarded_or_wsl() -> None:
    policy = ManagementPolicy(scope="local")
    allowed = evaluate_manager_request(policy, _ctx())
    assert allowed.allowed is True
    assert allowed.local_session is True
    assert allowed.write_allowed is True
    # 本机写请求跨源且无令牌拒绝
    denied = evaluate_manager_request(
        policy,
        _ctx(method="POST", origin="http://evil.example"),
    )
    assert denied.allowed is False and denied.code == "origin_mismatch"
    same_origin = evaluate_manager_request(
        policy,
        _ctx(method="POST", origin="http://127.0.0.1:17800"),
    )
    assert same_origin.allowed is True
    # 同机网关转发（XFF 来自远端）不授予本机豁免，即便 peer 是 127.0.0.1
    forwarded = evaluate_manager_request(
        policy,
        _ctx(forwarded_for="192.168.1.50", host_header="192.168.1.10:9443", method="GET"),
    )
    assert forwarded.allowed is False and forwarded.local_session is False
    # WSL NAT 回环边界不能扩大本机豁免
    wsl = evaluate_manager_request(policy, _ctx(wsl_boundary=True))
    assert wsl.allowed is False and "wsl_nat_boundary" in wsl.diagnostics
    # 本机直连 + 有效令牌才允许本地 Agent；远程永远不允许
    local_token = evaluate_manager_request(policy, _ctx(token_valid=True))
    assert local_token.local_agent_allowed is True
    forwarded_token = evaluate_manager_request(
        policy,
        _ctx(forwarded_for="100.64.0.9", host_header="100.64.0.8:9443", token_valid=True),
    )
    assert forwarded_token.allowed is False
    assert forwarded_token.local_agent_allowed is False


def test_lan_scope_checks_cidr_host_origin_and_token() -> None:
    policy = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    allowed_hosts = ["192.168.1.10", "lwa.lan"]
    ctx = _ctx(
        client_host="127.0.0.1",
        forwarded_for="192.168.1.50",
        host_header="192.168.1.10:9443",
        token_valid=True,
    )
    decision = evaluate_manager_request(
        policy, ctx, allowed_hosts=allowed_hosts, management_tls_port=9443
    )
    assert decision.allowed is True
    assert decision.source_kind == "lan"
    assert decision.requires_token is True
    assert decision.local_agent_allowed is False
    # 错误网段拒绝
    denied = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.2.50",
            host_header="192.168.1.10:9443",
            token_valid=True,
        ),
        allowed_hosts=allowed_hosts,
    )
    assert denied.allowed is False and denied.code == "source_denied"
    # Host 头不匹配拒绝
    bad_host = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.1.50",
            host_header="evil.example:9443",
            token_valid=True,
        ),
        allowed_hosts=allowed_hosts,
    )
    assert bad_host.allowed is False and bad_host.code == "host_mismatch"
    # Origin 冲突拒绝
    bad_origin = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.1.50",
            host_header="192.168.1.10:9443",
            origin="https://evil.example",
            method="POST",
            token_valid=True,
        ),
        allowed_hosts=allowed_hosts,
    )
    assert bad_origin.allowed is False and bad_origin.code == "origin_mismatch"
    # 合法无 Origin 的令牌 CLI 可用；无令牌拒绝
    cli = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.1.50",
            host_header="192.168.1.10:9443",
            method="POST",
            token_valid=True,
        ),
        allowed_hosts=allowed_hosts,
    )
    assert cli.allowed is True and cli.write_allowed is True
    no_token = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.1.50",
            host_header="192.168.1.10:9443",
            method="GET",
            token_valid=False,
        ),
        allowed_hosts=allowed_hosts,
    )
    assert no_token.allowed is False and no_token.code == "unauthorized"


def test_tailscale_scope_requires_tailnet_source_and_verified_path() -> None:
    policy = ManagementPolicy(scope="tailscale")
    hosts = ["100.64.0.8"]
    ok = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="100.64.0.9",
            host_header="100.64.0.8:9443",
            token_valid=True,
        ),
        allowed_hosts=hosts,
        tailscale_evidence_verified=True,
    )
    assert ok.allowed is True and ok.source_kind == "tailscale"
    unverified = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="100.64.0.9",
            host_header="100.64.0.8:9443",
            token_valid=True,
        ),
        allowed_hosts=hosts,
        tailscale_evidence_verified=False,
    )
    assert unverified.allowed is False and unverified.code == "source_evidence_missing"
    lan_source = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="192.168.1.9",
            host_header="100.64.0.8:9443",
            token_valid=True,
        ),
        allowed_hosts=hosts,
        tailscale_evidence_verified=True,
    )
    assert lan_source.allowed is False and lan_source.code == "source_denied"
    # 公网管理范围不可构造
    with pytest.raises(Exception):
        ManagementPolicy(scope="public")
    # 远程管理入口未就绪时拒绝（本机回环恢复入口始终可用）
    not_ready = evaluate_manager_request(
        policy,
        _ctx(
            client_host="127.0.0.1",
            forwarded_for="100.64.0.9",
            host_header="100.64.0.8:9443",
            token_valid=True,
        ),
        allowed_hosts=hosts,
        tailscale_evidence_verified=True,
        manage_route_ready=False,
    )
    assert not_ready.allowed is False and not_ready.code == "management_route_not_ready"
    local_recovery = evaluate_manager_request(
        policy, _ctx(client_host="127.0.0.1"), manage_route_ready=False
    )
    assert local_recovery.allowed is True and local_recovery.local_session is True


def test_management_change_preview_confirm_rollback_and_local_recovery(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    raw = ws.config_path.read_text(encoding="utf-8")
    ws.config_path.write_text("# keep this comment\n" + raw, encoding="utf-8")
    _enable_management_tls(ws)
    config = load_config(ws)
    assert config.visibility is not None
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    loss_preview = preview_management_change(
        ManagementPolicy(scope="lan", networks=["192.168.1.0/24"]),
        ManagementPolicy(scope="local"),
        session_source="192.168.1.50",
        session_kind="lan",
    )
    assert loss_preview["losesSessionAccess"] is True
    assert loss_preview["requiresConfirmation"] is True
    preview = preview_management_change(
        config.visibility.management,
        target,
        session_source="127.0.0.1",
        session_kind="local",
    )
    assert preview["requiresConfirmation"] is True
    assert preview["losesSessionAccess"] is False
    assert preview["localRecoveryAvailable"] is True
    digest = preview["confirmationDigest"]

    # 缺确认或摘要过期：不写文件
    with pytest.raises(VisibilityPolicyError, match="确认"):
        apply_management_change(ws, target, preview_digest=digest, confirmed=False)
    with pytest.raises(VisibilityPolicyError, match="过期"):
        apply_management_change(ws, target, preview_digest="stale", confirmed=True)
    assert load_config(ws).visibility.management.scope == "local"

    # 核实失败回滚原管理范围
    with pytest.raises(VisibilityPolicyError, match="回滚"):
        apply_management_change(
            ws,
            target,
            preview_digest=digest,
            confirmed=True,
            verify_entry=lambda entry: "new entry unreachable",
        )
    assert load_config(ws).visibility.management.scope == "local"

    result = apply_management_change(
        ws,
        target,
        preview_digest=digest,
        confirmed=True,
        verify_entry=lambda entry: True,
        verify_old_entry_cleanup=lambda old: "removed",
    )
    assert result["changed"] is True
    assert result["newEntryVerified"] is True
    assert result["oldEntryCleanup"] == "removed"
    assert result["localRecoveryAvailable"] is True
    saved = load_config(ws)
    assert saved.visibility.management.scope == "lan"
    assert saved.visibility.management.networks == ["192.168.1.0/24"]
    assert "# keep this comment" in ws.config_path.read_text(encoding="utf-8")
    # 取消无副作用（重新预览 current==target）
    current_preview = preview_management_change(saved.visibility.management, target)
    assert current_preview["changed"] is False
    noop = apply_management_change(ws, target, preview_digest=current_preview["confirmationDigest"])
    assert noop["changed"] is False and noop["oldEntryCleanup"] == "not_required"


def test_management_tls_requirements_refuse_plaintext_fallback(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    config = Config(
        staticGateway="builtin",
        portPool=PortPool(start=21000, end=21050),
        managerHost="127.0.0.1",
        visibility={"version": 1, "management": {"scope": "tailscale"}, "outlet": {"enabled": False}},
    )
    req = management_tls_requirements(ws, config, ["100.64.0.8"])
    assert req["requiresHttps"] is True
    assert req["plaintextFallback"] is False
    assert req["ready"] is False
    assert any("明文" in reason for reason in req["reasons"])
    assert "ca export" in req["exportCommand"]
    guide = ca_trust_guide(ws)
    assert guide["neverBypassWarnings"] is True
    assert guide["fingerprintMatches"] is None


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl not installed")
def test_certificate_inspection_validation_names_and_trust(tmp_path: Path) -> None:
    cert = tmp_path / "leaf.crt"
    key = tmp_path / "leaf.key"
    root_key = tmp_path / "root.key"
    root = tmp_path / "root.crt"
    other_key = tmp_path / "other.key"
    other_cert = tmp_path / "other.crt"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(root_key),
         "-out", str(root), "-days", "2", "-subj", "/CN=LWA Test Root"],
        check=True, capture_output=True,
    )
    csr = tmp_path / "leaf.csr"
    subprocess.run(
        ["openssl", "req", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
         "-out", str(csr), "-subj", "/CN=100.64.0.8"],
        check=True, capture_output=True,
    )
    ext = tmp_path / "ext.cnf"
    ext.write_text("subjectAltName=IP:100.64.0.8,DNS:lwa.test\n", encoding="utf-8")
    subprocess.run(
        ["openssl", "x509", "-req", "-in", str(csr), "-CA", str(root), "-CAkey", str(root_key),
         "-CAcreateserial", "-out", str(cert), "-days", "2", "-extfile", str(ext)],
        check=True, capture_output=True,
    )
    info = inspect_certificate(cert)
    assert info["status"] == "ok"
    assert "100.64.0.8" in info["sans"]
    assert "lwa.test" in info["sans"]
    valid = validate_management_certificate(cert, key, ["100.64.0.8", "lwa.test"], root_cert_path=root)
    assert valid["ok"] is True
    wrong_name = validate_management_certificate(cert, key, ["192.168.1.10"], root_cert_path=root)
    assert wrong_name["ok"] is False
    assert any("证书名称" in reason for reason in wrong_name["reasons"])
    # 私钥不匹配
    subprocess.run(
        ["openssl", "genpkey", "-algorithm", "RSA", "-out", str(other_key), "-pkeyopt", "rsa_keygen_bits:2048"],
        check=True, capture_output=True,
    )
    mismatch = validate_management_certificate(cert, other_key, ["100.64.0.8"])
    assert mismatch["ok"] is False
    assert any("私钥不匹配" in reason for reason in mismatch["reasons"])
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(tmp_path / "o.key"),
         "-out", str(other_cert), "-days", "1", "-subj", "/CN=Other Root"],
        check=True, capture_output=True,
    )
    wrong_root = validate_management_certificate(cert, key, ["100.64.0.8"], root_cert_path=other_cert)
    assert wrong_root["ok"] is False
    assert any("可信根" in reason for reason in wrong_root["reasons"])
    missing = validate_management_certificate(tmp_path / "nope.crt", key, ["100.64.0.8"])
    assert missing["ok"] is False and missing["certificate"]["status"] == "missing"

def test_manager_api_enforces_visibility_scope_for_health_and_assets(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.registry import Registry

    root = tmp_path / "api-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        token = ensure_token(ws)
        app = create_app(ws, config, reg, token=token)
        with TestClient(app, client=("127.0.0.1", 45678), base_url="http://127.0.0.1:17800") as client:
            # 本机直连健康端点与静态管理页可用
            res = client.get("/api/health")
            assert res.status_code == 200
            assert client.get("/").status_code == 200
            # 同机网关转入的远程来源在 local 管理范围下不得读取健康/静态资源
            res = client.get("/api/health", headers={"X-Forwarded-For": "192.168.1.50"})
            assert res.status_code == 403
            assert res.json()["error"]["code"] == "scope_denied"
            res = client.get("/", headers={"X-Forwarded-For": "192.168.1.50"})
            assert res.status_code == 403
            # 伪造 Host 的本机请求不得免token/进入管理面
            res = client.get("/api/health", headers={"Host": "evil.example:17800"})
            assert res.status_code == 403
            assert res.json()["error"]["code"] == "scope_denied"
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


def _mark_remote_route_ready(ws: Workspace, scope: str, networks: list[str]) -> None:
    import json

    from local_webpage_access.visibility_apply import state_path
    from local_webpage_access.visibility_routes import compile_workspace_plan, write_route_manifest

    config = load_config(ws)
    host = "100.64.0.1" if scope == "tailscale" else "192.168.1.10"
    sources = ["100.64.0.0/10"] if scope == "tailscale" else networks
    plan = compile_workspace_plan(
        "ws",
        apps=[],
        management={
            "scope": scope,
            "listenHost": host,
            "listenPort": config.managerTlsPort,
            "protocol": "https",
            "tls": "internal",
            "hosts": (host,),
            "allowed_sources": tuple(sources),
            "upstreamPort": config.managerPort,
        },
    )
    write_route_manifest(ws, plan)
    state_path(ws).write_text(
        json.dumps({"status": "verified", "applied_digest": plan.digest()}),
        encoding="utf-8",
    )


# ---- 复核补充：lan/tailscale 管理范围经真实中间件的行为 -------------------------


def _remote_scope_app(tmp_path: Path, scope: str, networks: list[str]):
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.manager_api import create_app, ensure_token
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_policy import ManagementPolicy

    root = tmp_path / f"scope-{scope}"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    save_workspace_visibility(
        ws,
        config.visibility.model_copy(
            update={"management": ManagementPolicy(scope=scope, networks=networks)}
        ),
    )
    _enable_management_tls(ws)
    _mark_remote_route_ready(ws, scope, networks)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    token = ensure_token(ws)
    return ws, reg, token, create_app(ws, config, reg, token=token)


def _gateway_headers(source: str) -> dict[str, str]:
    return {"X-Forwarded-For": source, "X-Forwarded-Proto": "https"}


def test_lan_scope_remote_browser_can_load_page_assets_without_token(tmp_path: Path) -> None:
    """远程浏览器无法给 HTML/静态资源带令牌：来源合法即放行，业务 API 仍要令牌。"""
    from fastapi.testclient import TestClient

    _, reg, token, app = _remote_scope_app(tmp_path, "lan", ["192.168.1.0/24"])
    try:
        headers = _gateway_headers("192.168.1.50")
        with TestClient(app, client=("127.0.0.1", 45678), base_url="https://192.168.1.10:9443") as c:
            assert c.get("/", headers=headers).status_code == 200
            assert c.get("/style.css", headers=headers).status_code == 200
            assert c.get("/api/health", headers=headers).status_code == 200
            assert c.get("/api/instances", headers=headers).status_code == 401
            ok = c.get("/api/instances", headers={**headers, "Authorization": f"Bearer {token}"})
            assert ok.status_code == 200
            # 来源不在网段：页面本身也被拒绝
            assert c.get("/", headers=_gateway_headers("10.9.9.9")).status_code == 403
            # 无令牌的写请求不因静态放行而通过
            assert c.post("/api/visibility/outlet/preview", headers=headers, json={}).status_code == 401
    finally:
        reg.close()


def test_tailscale_scope_uses_real_path_evidence(tmp_path: Path, monkeypatch) -> None:
    """tailscale 管理范围须向守卫提供路径证据，而不是永远 source_evidence_missing。"""
    from fastapi.testclient import TestClient

    from local_webpage_access import visibility_sources
    from local_webpage_access.visibility_sources import SourceDecision

    _, reg, token, app = _remote_scope_app(tmp_path, "tailscale", [])
    try:
        headers = {**_gateway_headers("100.64.0.8"), "Authorization": f"Bearer {token}"}

        def _decision(allowed: bool) -> SourceDecision:
            return SourceDecision(
                allowed=allowed,
                scope="tailscale",
                reason="t",
                code="ok" if allowed else "tailscale_offline",
                evidence_source="test",
            )

        with TestClient(app, client=("127.0.0.1", 45678), base_url="https://100.64.0.1:9443") as c:
            monkeypatch.setattr(visibility_sources, "tailscale_path_evidence", lambda *a, **k: _decision(True))
            assert c.get("/api/instances", headers=headers).status_code == 200
            monkeypatch.setattr(visibility_sources, "tailscale_path_evidence", lambda *a, **k: _decision(False))
            denied = c.get("/api/instances", headers=headers)
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "source_evidence_missing"
    finally:
        reg.close()


def test_management_scope_narrowed_on_disk_takes_effect_without_restart(tmp_path: Path) -> None:
    """CLI/Agent 在管理进程外收窄范围后，运行中的 manager 必须立即拒绝原来源。"""
    from fastapi.testclient import TestClient

    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.visibility_policy import ManagementPolicy

    ws, reg, token, app = _remote_scope_app(tmp_path, "lan", ["192.168.1.0/24"])
    try:
        headers = {**_gateway_headers("192.168.1.50"), "Authorization": f"Bearer {token}"}
        with TestClient(app, client=("127.0.0.1", 45678), base_url="https://192.168.1.10:9443") as c:
            assert c.get("/api/instances", headers=headers).status_code == 200
            current = load_config(ws).visibility
            save_workspace_visibility(
                ws, current.model_copy(update={"management": ManagementPolicy(scope="local")})
            )
            denied = c.get("/api/instances", headers=headers)
            assert denied.status_code == 403
            assert denied.json()["error"]["code"] == "scope_denied"
    finally:
        reg.close()


def test_management_preview_derives_session_from_request_not_body(tmp_path: Path) -> None:
    """请求体自报 sessionKind=local 不得掩盖远程会话的失联风险。"""
    from fastapi.testclient import TestClient

    _, reg, token, app = _remote_scope_app(tmp_path, "lan", ["192.168.1.0/24"])
    try:
        headers = {**_gateway_headers("192.168.1.50"), "Authorization": f"Bearer {token}"}
        with TestClient(app, client=("127.0.0.1", 45678), base_url="https://192.168.1.10:9443") as c:
            res = c.post(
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
            assert preview["requiresConfirmation"] is True
    finally:
        reg.close()


def test_apply_management_change_rejects_unchecked_remote_entry(tmp_path: Path) -> None:
    from local_webpage_access.visibility_manager import (
        apply_management_change,
        preview_management_change,
    )

    root = tmp_path / "unverified"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    target = {"scope": "lan", "networks": ["192.168.1.0/24"]}
    digest = preview_management_change(config.visibility.management, target)["confirmationDigest"]
    with pytest.raises(VisibilityPolicyError, match="前置条件"):
        apply_management_change(ws, target, preview_digest=digest, confirmed=True)
    assert load_config(ws).visibility.management.scope == "local"
