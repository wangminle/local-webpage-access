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

# ---- merged imports ----
from contextlib import contextmanager
import json
from typer.testing import CliRunner
from local_webpage_access.cli import app
from local_webpage_access.cli import access as access_cli
from local_webpage_access.visibility_agent import ConfirmationContext, validate_agent_confirmation
from tests.scripts._fixtures_visibility import FakeVisibilityGateway
from local_webpage_access.config import new_workspace_config_text
from local_webpage_access.models import DesiredState
from local_webpage_access.models import InstanceManifest
from local_webpage_access.models import Kind
from local_webpage_access.models import ResourceProfile
from local_webpage_access.models import Runtime
from local_webpage_access.models import ServingMode
from local_webpage_access.models import StaticConfig
from local_webpage_access.models import Status
from local_webpage_access.registry import Registry
from local_webpage_access.visibility_store import ensure_instance_identity
from local_webpage_access.visibility_store import get_instance_state
from fastapi.testclient import TestClient
from local_webpage_access.manager_api import create_app
from local_webpage_access.manager_api import ensure_token
from local_webpage_access.manager_visibility_routes import visibility_error_code
from local_webpage_access.manager_visibility_routes import visibility_error_status
from local_webpage_access.visibility_policy import VisibilityBlockedError
from local_webpage_access.visibility_policy import VisibilityConflictError
from local_webpage_access.errors import LwaError
from local_webpage_access.models import NetworkConfig
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
from local_webpage_access.visibility_policy import PublicGrant
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy
from local_webpage_access.visibility_store import list_grants
from local_webpage_access.visibility_store import list_operations
from local_webpage_access.visibility_store import reserve_resource
from local_webpage_access.visibility_store import reserved_ports
from local_webpage_access.visibility_store import set_instance_policy
import zipfile
from types import SimpleNamespace
from local_webpage_access.cli import app as cli_app
from local_webpage_access.manager_api import agent_token_path
from local_webpage_access.manager_api import ensure_agent_token
from local_webpage_access.manager_api import error_response
from local_webpage_access.manager_api import read_agent_token
from local_webpage_access.manager_api import read_token
from local_webpage_access.manager_api import refresh_visibility_runtime_state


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
        workspace=ws,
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

    # 首次写操作可能分配工作区身份，回滚后重新预览。
    digest = preview_management_change(config.visibility.management, target, workspace=ws)[
        "confirmationDigest"
    ]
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
    current_preview = preview_management_change(saved.visibility.management, target, workspace=ws)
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

    ws, reg, token, app = _remote_scope_app(tmp_path, "lan", ["192.168.1.0/24"])
    try:
        headers = _gateway_headers("192.168.1.50")
        port = load_config(ws).managerTlsPort
        with TestClient(app, client=("127.0.0.1", 45678), base_url=f"https://192.168.1.10:{port}") as c:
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

    ws, reg, token, app = _remote_scope_app(tmp_path, "tailscale", [])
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

        port = load_config(ws).managerTlsPort
        with TestClient(app, client=("127.0.0.1", 45678), base_url=f"https://100.64.0.1:{port}") as c:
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
        port = load_config(ws).managerTlsPort
        with TestClient(app, client=("127.0.0.1", 45678), base_url=f"https://192.168.1.10:{port}") as c:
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

    ws, reg, token, app = _remote_scope_app(tmp_path, "lan", ["192.168.1.0/24"])
    try:
        headers = {**_gateway_headers("192.168.1.50"), "Authorization": f"Bearer {token}"}
        port = load_config(ws).managerTlsPort
        with TestClient(app, client=("127.0.0.1", 45678), base_url=f"https://192.168.1.10:{port}") as c:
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
    digest = preview_management_change(config.visibility.management, target, workspace=ws)["confirmationDigest"]
    with pytest.raises(VisibilityPolicyError, match="前置条件"):
        apply_management_change(ws, target, preview_digest=digest, confirmed=True)
    assert load_config(ws).visibility.management.scope == "local"


# ---- merged from test_visibility_cli_preview.py ----

class FakeGateway(FakeVisibilityGateway):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__(fail=fail, record_on_fail=True, fail_message="gateway reload failed")


@pytest.fixture()
def cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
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
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    reg.close()
    gateway = FakeGateway()
    monkeypatch.setattr(access_cli, "_visibility_gateway", lambda ws, cfg: gateway)
    runner = CliRunner()
    base = ["--workspace", str(root), "access"]
    yield runner, base, ws, gateway
    # cleanly reopen only when assertions need direct state


def _run_json(runner, args):
    result = runner.invoke(app, args)
    payload = None
    try:
        payload = json.loads(result.stdout)
    except Exception:  # noqa: BLE001
        payload = None
    return result, payload


def _state(ws: Workspace, iid: str = "demo") -> dict | None:
    reg = Registry(ws.db_path)
    reg.open()
    try:
        return get_instance_state(reg, iid)
    finally:
        reg.close()


def test_cli_show_and_outlet_flow_with_missing_confirmation(cli_env) -> None:
    runner, base, ws, gateway = cli_env
    res, payload = _run_json(runner, [*base, "show", "--json"])
    assert res.exit_code == 0, res.output
    assert payload["ok"] is True and payload["model"] == "visibility-v1"
    assert payload["readOnly"] is True
    assert payload["instances"]["demo"]["authorized"]["private"] == ["lan"]
    assert payload["outlet"]["enabled"] is False
    # 文本输出也可读
    text_res = runner.invoke(app, [*base, "show"])
    assert text_res.exit_code == 0 and "可见范围模型" in text_res.output
    # 查询出口
    res, payload = _run_json(runner, [*base, "outlet", "--json"])
    assert res.exit_code == 0 and payload["enabled"] is False
    # 仅 --enable 缺确认摘要：非零退出且不写配置
    before = ws.config_path.read_bytes()
    res, payload = _run_json(runner, [*base, "outlet", "--enable", "--json"])
    assert res.exit_code == 1
    assert payload["ok"] is False and payload["error"]["code"] == "missing_confirmation"
    assert ws.config_path.read_bytes() == before
    # 预览不写入
    res, payload = _run_json(runner, [*base, "outlet", "--enable", "--preview", "--json"])
    assert res.exit_code == 0
    digest = payload["preview"]["confirmationDigest"]
    assert ws.config_path.read_bytes() == before
    # 错误摘要失败
    res, payload = _run_json(
        runner,
        [*base, "outlet", "--enable", "--preview-digest", "stale", "--json"],
    )
    assert res.exit_code == 1 and payload["ok"] is False
    assert ws.config_path.read_bytes() == before
    # 正确摘要生效
    res, payload = _run_json(
        runner,
        [*base, "outlet", "--enable", "--preview-digest", digest, "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload["enabled"] is True
    assert "outlet:\n    enabled: true" in ws.config_path.read_text(encoding="utf-8") or (
        "enabled: true" in ws.config_path.read_text(encoding="utf-8")
    )


def test_cli_set_public_preview_confirm_reject_and_revoke(cli_env) -> None:
    runner, base, ws, gateway = cli_env
    # 激活出口
    res, payload = _run_json(runner, [*base, "outlet", "--enable", "--preview", "--json"])
    digest = payload["preview"]["confirmationDigest"]
    res, _ = _run_json(
        runner, [*base, "outlet", "--enable", "--preview-digest", digest, "--json"]
    )
    assert res.exit_code == 0, res.output
    # 未指定方式必须拒绝且不写入
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--preview", "--json"],
    )
    assert res.exit_code == 1
    assert payload["ok"] is False
    assert _state(ws)["public_mode"] is None
    # 公开预览
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "direct", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    preview = payload["preview"]
    assert preview["requires_confirmation"] is True
    assert preview["all_checks_passed"] is False
    digest = preview["confirmation_digest"]
    # 缺摘要/缺 confirm 拒绝写入
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "direct", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--json"],
    )
    assert res.exit_code == 1 and payload["error"]["code"] == "missing_confirmation"
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "direct", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--preview-digest", digest, "--json"],
    )
    assert res.exit_code == 1 and payload["ok"] is False
    assert _state(ws)["public_mode"] is None
    # 过期摘要拒绝
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "loopback", "--listen-host", "127.0.0.1",
         "--listen-port", "42000", "--preview-digest", digest, "--confirm", "--json"],
    )
    assert res.exit_code == 1 and payload["ok"] is False
    assert _state(ws)["public_mode"] is None
    # 正确应用 direct
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "direct", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--preview-digest", digest, "--confirm",
         "--operation-id", "cli-pub", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload["ok"] is True
    assert payload["mode"] == "direct" and payload["listen_port"] == 41000
    assert _state(ws)["public_mode"] == "direct"
    # 重复相同请求幂等，不多次发布
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "direct", "--listen-host", "203.0.113.10",
         "--listen-port", "41000", "--preview-digest", digest, "--confirm",
         "--operation-id", "cli-pub", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload.get("idempotent") is True
    assert len(gateway.applied) == 1
    # 切回 local：预览要求确认，确认后撤销全部远程（保留本机）
    res, payload = _run_json(
        runner, [*base, "set", "demo", "local", "--preview", "--json"]
    )
    assert res.exit_code == 0
    local_preview = payload["preview"]
    assert local_preview["requires_confirmation"] is True
    assert local_preview["removed"]
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "local", "--json"],
    )
    assert res.exit_code == 1 and payload["error"]["code"] == "missing_confirmation"
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "local", "--preview-digest",
         local_preview["confirmation_digest"], "--confirm", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload["verified"] is True
    state = _state(ws)
    assert state["private_scope"] == [] and state["public_mode"] is None
    # 私网申请（lan+tailscale）预览后应用不需要缩减确认
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "--private", "lan", "--private", "tailscale",
         "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    p = payload["preview"]
    assert p["requires_confirmation"] is False
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "--private", "lan", "--private", "tailscale",
         "--preview-digest", p["confirmation_digest"], "--json"],
    )
    assert res.exit_code == 0, res.output
    assert _state(ws)["private_scope"] == ["lan", "tailscale"]
    # loopback 发布后单独撤回，保留 lan+tailscale
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "loopback", "--listen-host", "127.0.0.1",
         "--listen-port", "42000", "--preview", "--json"],
    )
    assert res.exit_code == 0
    loop_preview = payload["preview"]
    assert loop_preview["loopback_guide"]["origin"] == "http://127.0.0.1:42000"
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "public", "--mode", "loopback", "--listen-host", "127.0.0.1",
         "--listen-port", "42000", "--preview-digest", loop_preview["confirmation_digest"],
         "--confirm", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert "不是互联网链接" in payload["warning"]
    res, payload = _run_json(runner, [*base, "revoke", "demo", "--preview", "--json"])
    assert res.exit_code == 0
    revoke_digest = payload["preview"]["confirmation_digest"]
    res, payload = _run_json(runner, [*base, "revoke", "demo", "--json"])
    assert res.exit_code == 1 and payload["error"]["code"] == "missing_confirmation"
    res, payload = _run_json(
        runner,
        [*base, "revoke", "demo", "--preview-digest", revoke_digest, "--confirm", "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload["public"] is False
    state = _state(ws)
    assert state["public_mode"] is None
    assert state["private_scope"] == ["lan", "tailscale"]


def test_cli_query_is_readonly_and_public_outlet_command_cleanup(cli_env) -> None:
    runner, base, ws, gateway = cli_env
    snap_res = runner.invoke(app, [*base, "status", "--json"])
    assert snap_res.exit_code == 0
    payload = json.loads(snap_res.stdout)
    assert payload["readOnly"] is True
    assert payload["model"] == "visibility-v1"
    # 查询不改变授权/配置
    assert _state(ws)["private_scope"] == ["lan"]
    assert _state(ws)["public_mode"] is None
    assert "--enable" in runner.invoke(app, ["access", "outlet", "--help"]).output


# ---- merged from test_visibility_interfaces.py ----

FakeGateway__visibility_interfaces = FakeVisibilityGateway


def _api_state(ws: Workspace, iid: str = "demo") -> dict | None:
    reg = Registry(ws.db_path)
    reg.open()
    try:
        return get_instance_state(reg, iid)
    finally:
        reg.close()


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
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
        static=StaticConfig(hostPort=21001),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    gateway = FakeGateway__visibility_interfaces()

    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    with TestClient(
        app,
        client=("127.0.0.1", 45678),
        base_url="http://127.0.0.1:17800",
        headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
    ) as client:
        yield client, ws, token, gateway, app
    reg.close()


def test_error_status_classification() -> None:
    assert visibility_error_status(VisibilityConflictError("x")) == 409
    assert visibility_error_status(VisibilityBlockedError("x")) == 409
    assert visibility_error_status(ValueError("x")) == 400
    assert visibility_error_code(VisibilityConflictError("x")) == "visibility_conflict"
    assert visibility_error_code(VisibilityBlockedError("x")) == "visibility_blocked"
    assert visibility_error_status(VisibilityPolicyError("x")) == 400


def test_snapshot_doctor_outlet_and_401_403_boundaries(api_env) -> None:
    client, ws, token, _gateway, app = api_env
    res = client.get("/api/visibility")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["ok"] is True and body["model"] == "visibility-v1"
    assert body["readOnly"] is True
    assert "demo" in body["instances"]
    assert body["readOnly"] is True

    res = client.get("/api/visibility/doctor")
    assert res.status_code == 200
    doctor = res.json()
    assert doctor["readOnly"] is True
    # 新工作区尚未生成 CA/路由记录属于 advisory unknown，不应把整体判为未知。
    assert doctor["overall"] == "ok"
    assert any(
        item["status"] == "unknown" and item.get("advisory") is True
        for item in doctor["checks"]
    )

    res = client.get("/api/visibility/outlet")
    assert res.status_code == 200 and res.json()["enabled"] is False

    res = client.get("/api/visibility/instances/demo")
    assert res.status_code == 200 and res.json()["instanceId"] == "demo"
    assert client.get("/api/visibility/instances/nope").status_code == 404

    # 远程来源在 local 管理范围下读取任何可见范围接口都被拒绝
    with TestClient(
        app,
        client=("192.168.1.50", 50000),
        base_url="http://127.0.0.1:17800",
    ) as remote:
        res = remote.get("/api/visibility", headers={"X-LWA-Token": token})
        assert res.status_code == 403
        assert res.json()["error"]["code"] == "scope_denied"
        assert remote.post("/api/visibility/outlet/preview", json={"enabled": True}).status_code == 403
    assert ws.config_path.exists()


def test_defaults_api_rejects_public_and_stale_digest(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env
    before = ws.config_path.read_bytes()
    # 公网默认值明确拒绝（403）
    res = client.post("/api/visibility/defaults/preview", json={"private": ["public"]})
    assert res.status_code == 403
    assert res.json()["ok"] is False
    assert ws.config_path.read_bytes() == before
    res = client.post("/api/visibility/defaults/apply", json={"private": ["public"]})
    assert res.status_code == 403
    assert ws.config_path.read_bytes() == before

    res = client.post("/api/visibility/defaults/preview", json={"private": ["lan", "tailscale"]})
    assert res.status_code == 200, res.text
    preview = res.json()["preview"]
    assert preview["retroactive"] is False
    assert preview["target"]["private"] == ["lan", "tailscale"]
    digest = preview["confirmationDigest"]
    assert ws.config_path.read_bytes() == before

    # 缺失/错误摘要不写入
    res = client.post("/api/visibility/defaults/apply", json={"private": ["lan", "tailscale"]})
    assert res.status_code == 409 and res.json()["ok"] is False
    res = client.post(
        "/api/visibility/defaults/apply",
        json={"private": ["lan", "tailscale"], "previewDigest": "stale"},
    )
    assert res.status_code == 409
    assert ws.config_path.read_bytes() == before

    res = client.post(
        "/api/visibility/defaults/apply",
        json={"private": ["lan", "tailscale"], "previewDigest": digest},
    )
    assert res.status_code == 200, res.text
    assert res.json()["changed"] is True and res.json()["retroactive"] is False
    # 已有实例不追溯
    assert _api_state(ws)["private_scope"] == ["lan"]
    reply = client.post(
        "/api/visibility/defaults/preview", json={"private": ["lan", "tailscale"]}
    )
    assert reply.status_code == 200 and reply.json()["preview"]["changed"] is False


def test_management_api_preview_confirm_stale_and_recovery(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env
    before = ws.config_path.read_bytes()
    target = {"scope": "lan", "networks": ["192.168.1.0/24"]}
    res = client.post(
        "/api/visibility/management/preview",
        json={"target": target, "sessionSource": "127.0.0.1", "sessionKind": "local"},
    )
    assert res.status_code == 200, res.text
    preview = res.json()["preview"]
    assert preview["requiresConfirmation"] is True
    assert preview["losesSessionAccess"] is False
    assert preview["localRecoveryAvailable"] is True
    assert ws.config_path.read_bytes() == before
    digest = preview["confirmationDigest"]

    # 缺确认/错摘要不写入
    res = client.post(
        "/api/visibility/management/apply",
        json={"target": target, "previewDigest": digest, "confirmed": False},
    )
    assert res.status_code == 409
    res = client.post(
        "/api/visibility/management/apply",
        json={"target": target, "previewDigest": "stale", "confirmed": True},
    )
    assert res.status_code == 409
    assert ws.config_path.read_bytes() == before

    text = ws.config_path.read_text(encoding="utf-8")
    text = text.replace("gatewayTls: off", "gatewayTls: internal", 1)
    ws.config_path.write_text(text, encoding="utf-8")
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root_cert = caddy_root_cert_path(ws)
    root_cert.parent.mkdir(parents=True, exist_ok=True)
    root_cert.write_text("test CA presence marker", encoding="utf-8")

    # TLS/CA 就绪状态进入确认摘要；前置条件变化后必须重新预览。
    refreshed = client.post("/api/visibility/management/preview", json={"target": target})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["preview"]["blocked"] is False
    digest = refreshed.json()["preview"]["confirmationDigest"]
    res = client.post(
        "/api/visibility/management/apply",
        json={"target": target, "previewDigest": digest, "confirmed": True},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["changed"] is True and body["localRecoveryAvailable"] is True
    assert load_config(ws).visibility.management.scope == "lan"
    assert load_config(ws).visibility.management.networks == ["192.168.1.0/24"]


def test_outlet_and_instance_policy_public_publish_revoke_api(api_env) -> None:
    client, ws, _token, gateway, _app = api_env
    # 出口预览→缺摘要→错误摘要→确认
    res = client.post("/api/visibility/outlet/preview", json={"enabled": True})
    assert res.status_code == 200, res.text
    digest = res.json()["preview"]["confirmationDigest"]
    res = client.post("/api/visibility/outlet/apply", json={"enabled": True})
    assert res.status_code == 409 and res.json()["error"]["code"] == "missing_confirmation"
    res = client.post(
        "/api/visibility/outlet/apply",
        json={"enabled": True, "previewDigest": "stale", "confirmed": True},
    )
    assert res.status_code == 409 and res.json()["error"]["code"] == "stale_preview"
    res = client.post(
        "/api/visibility/outlet/apply",
        json={"enabled": True, "previewDigest": digest, "confirmed": True},
    )
    assert res.status_code == 200 and res.json()["enabled"] is True
    assert load_config(ws).visibility.outlet.enabled is True
    # 无效 enabled 类型
    res = client.post("/api/visibility/outlet/preview", json={"enabled": "yes"})
    assert res.status_code == 400

    # 私网多选：预览→确认→幂等 operation_id 只发布一次
    res = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan", "tailscale"]},
    )
    assert res.status_code == 200, res.text
    preview = res.json()["preview"]
    assert preview["requires_confirmation"] is False
    priv_digest = preview["confirmation_digest"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": priv_digest,
            "confirmed": True,
            "operationId": "op-private-1",
        },
    )
    assert res.status_code == 200, res.text
    assert _api_state(ws)["private_scope"] == ["lan", "tailscale"]
    applied_before = len(gateway.applied)
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": priv_digest,
            "confirmed": True,
            "operationId": "op-private-1",
        },
    )
    assert res.status_code == 200 and res.json().get("idempotent") is True
    assert len(gateway.applied) == applied_before

    # 公网发布缺少 mode 必须拒绝
    res = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan"], "requested": {"private": ["lan"], "public": {"protocol": "http"}}},
    )
    assert res.status_code in (400, 403)
    assert res.json()["ok"] is False and res.json()["error"]["message"]

    # 公网 loopback 预览→确认
    pub_body = {
        "private": ["lan", "tailscale"],
        "mode": "loopback",
        "listenHost": "127.0.0.1",
        "listenPort": 41000,
    }
    res = client.post("/api/visibility/instances/demo/preview", json=pub_body)
    assert res.status_code == 200, res.text
    pub_preview = res.json()["preview"]
    assert pub_preview["requires_confirmation"] is True
    assert pub_preview["loopback_guide"]["origin"].startswith("http://127.0.0.1:41000")
    pub_digest = pub_preview["confirmation_digest"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={**pub_body, "previewDigest": pub_digest, "confirmed": "false"},
    )
    assert res.status_code == 409
    assert _api_state(ws).get("public_mode") is None
    # 缺确认不得发布
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={**pub_body, "previewDigest": pub_digest, "confirmed": False},
    )
    assert res.status_code == 409
    assert _api_state(ws).get("public_mode") is None
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={**pub_body, "previewDigest": "stale", "confirmed": True},
    )
    assert res.status_code == 409, res.text
    assert _api_state(ws).get("public_mode") is None
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={**pub_body, "previewDigest": pub_digest, "confirmed": True},
    )
    assert res.status_code == 200, res.text
    assert res.json()["mode"] == "loopback"
    assert _api_state(ws).get("public_mode") == "loopback"
    # 旧确认摘要不可复用
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={**pub_body, "previewDigest": pub_digest, "confirmed": True},
    )
    assert res.status_code == 409, res.text

    # 撤回公网预览→确认；私网保留
    res = client.post("/api/visibility/instances/demo/revoke", json={"preview": True})
    assert res.status_code == 200, res.text
    rev_digest = res.json()["preview"]["confirmation_digest"]
    assert _api_state(ws).get("public_mode") == "loopback"
    res = client.post(
        "/api/visibility/instances/demo/revoke",
        json={"previewDigest": rev_digest, "confirmed": False},
    )
    assert res.status_code == 409
    assert _api_state(ws).get("public_mode") == "loopback"
    res = client.post(
        "/api/visibility/instances/demo/revoke",
        json={"previewDigest": rev_digest, "confirmed": True},
    )
    assert res.status_code == 200, res.text
    state = _api_state(ws)
    assert state.get("public_mode") is None
    assert state["private_scope"] == ["lan", "tailscale"]

    # 预检接口：未知项保持 unknown，不默认通过
    res = client.post("/api/visibility/preflight", json={"instanceId": "demo"})
    assert res.status_code == 200
    checks = res.json()["checks"]
    assert checks and all(set(item) >= {"name", "status", "message"} for item in checks)
    assert any(item["status"] == "unknown" for item in checks)
    assert res.json()["allPassed"] is False
    assert client.post("/api/visibility/preflight", json={}).status_code == 400


def test_concurrent_tab_stale_preview_conflict(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env
    # 两个标签页拿到相同预览；第一个应用后第二个旧摘要必须失败且不再写入
    res = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan", "tailscale"]},
    )
    digest = res.json()["preview"]["confirmation_digest"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": digest,
            "confirmed": True,
        },
    )
    assert res.status_code == 200, res.text
    # 第二轮预览后，另一标签页先用旧修订应用
    res = client.post("/api/visibility/instances/demo/preview", json={"private": ["lan"]})
    stale_digest = res.json()["preview"]["confirmation_digest"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": digest,
            "confirmed": True,
        },
    )
    assert res.status_code == 409, res.text
    assert res.json().get("ok") is False
    # 只要状态被改变，stale_digest 就不能再应用为旧目标之外的其它目标；
    # 明确验证过期摘要不会把策略改回 lan 以外或绕过摘要校验。
    state_before = _api_state(ws)["private_scope"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={"private": ["tailscale"], "previewDigest": stale_digest, "confirmed": True},
    )
    assert res.status_code == 409, res.text
    assert _api_state(ws)["private_scope"] == state_before


def test_cli_init_rejects_public_and_invalid_before_creating_workspace(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    from local_webpage_access.init_workspace import init_workspace

    runner = CliRunner()
    bad = tmp_path / "bad-ws"
    res = runner.invoke(
        app,
        ["init", "-w", str(bad), "--management-scope", "public", "--no-install-caddy", "--no-install-docker"],
    )
    assert res.exit_code == 2
    assert not bad.exists()
    res = runner.invoke(
        app,
        ["init", "-w", str(bad), "--management-scope", "lan", "--no-install-caddy", "--no-install-docker"],
    )
    assert res.exit_code == 2
    assert not bad.exists()
    res = runner.invoke(
        app,
        ["init", "-w", str(bad), "--application-default", "public", "--no-install-caddy", "--no-install-docker"],
    )
    assert res.exit_code == 2
    assert not bad.exists()
    # init_workspace 与完整安装共用校验：数据层同样拒绝，且不创建目录
    with pytest.raises(ValueError):
        init_workspace(bad, start_manager=False, management_scope="public")
    assert not bad.exists()
    with pytest.raises(ValueError):
        init_workspace(bad, start_manager=False, application_default_private=["public"])
    assert not bad.exists()

    with pytest.raises(ValueError, match="前置条件"):
        init_workspace(
            bad,
            start_manager=False,
            management_scope="lan",
            management_networks=["192.168.1.0/24"],
        )
    assert not bad.exists()

    ok = tmp_path / "ok-ws"
    init_workspace(
        ok,
        start_manager=False,
        management_scope="local",
        application_default_private=["lan", "tailscale"],
    )
    cfg = load_config(Workspace(ok))
    assert cfg.visibility.management.scope == "local"
    assert cfg.visibility.management.networks == []
    assert cfg.visibility.applicationDefault.private == ["lan", "tailscale"]
    assert cfg.visibility.outlet.enabled is False


def test_cli_import_visibility_private_and_rejects_public(tmp_path: Path) -> None:
    import zipfile

    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    root = tmp_path / "import-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    zip_path = tmp_path / "demo.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<h1>demo marker</h1>")
    runner = CliRunner()
    res = runner.invoke(
        app, ["--workspace", str(root), "import", str(zip_path), "--visibility", "public"]
    )
    assert res.exit_code == 2
    assert not (ws.apps / "demo").exists()
    reg = Registry(ws.db_path)
    reg.open()
    try:
        assert reg.list_instances() == []
    finally:
        reg.close()

    res = runner.invoke(
        app,
        ["--workspace", str(root), "import", str(zip_path), "--visibility", "lan,tailscale"],
    )
    assert res.exit_code == 0, res.output
    reg = Registry(ws.db_path)
    reg.open()
    try:
        rows = reg.list_instances()
        assert len(rows) == 1
        state = _api_state(ws, str(rows[0]["id"]))
        assert state is not None
        assert state["private_scope"] == ["lan", "tailscale"]
        assert state.get("public_mode") is None
    finally:
        reg.close()


def test_cli_manager_visibility_preview_confirm_and_reject_public(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from typer.testing import CliRunner

    from local_webpage_access.cli import app
    import local_webpage_access.cli.manager as manager_cli

    class _FakeManagementGateway:
        def apply_management_route(self, *, target_policy=None) -> dict:
            return {
                "applied": True,
                "newEntryVerified": True,
                "oldEntryCleanup": "verified_removed",
                "planDigest": "fake",
            }

    monkeypatch.setattr(manager_cli, "_management_gateway", lambda ws, cfg: _FakeManagementGateway())

    root = tmp_path / "manager-vis-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    runner = CliRunner()
    base = ["--workspace", str(root), "manager", "visibility"]
    res = runner.invoke(app, [*base, "show", "--json"])
    assert res.exit_code == 0, res.output
    shown = json.loads(res.stdout)
    assert shown["ok"] is True and shown["management"]["scope"] == "local"

    before = ws.config_path.read_bytes()
    # public 管理面参数拒绝且无写入
    res = runner.invoke(app, [*base, "set", "public", "--json"])
    assert res.exit_code == 1
    assert json.loads(res.stdout)["ok"] is False
    assert ws.config_path.read_bytes() == before

    res = runner.invoke(
        app,
        [
            *base,
            "set",
            "lan",
            "--network",
            "192.168.1.0/24",
            "--network",
            "10.0.0.5/32",
            "--preview",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.stdout + res.output
    preview = json.loads(res.stdout)["preview"]
    assert preview["requiresConfirmation"] is True
    assert preview["localRecoveryAvailable"] is True
    assert ws.config_path.read_bytes() == before
    digest = preview["confirmationDigest"]

    # 非交互缺摘要/缺确认：非零且不写入
    res = runner.invoke(
        app,
        [*base, "set", "lan", "--network", "192.168.1.0/24", "--network", "10.0.0.5/32", "--json"],
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["error"]["code"] == "missing_confirmation"
    assert ws.config_path.read_bytes() == before
    res = runner.invoke(
        app,
        [
            *base,
            "set",
            "lan",
            "--network",
            "192.168.1.0/24",
            "--network",
            "10.0.0.5/32",
            "--preview-digest",
            digest,
            "--json",
        ],
    )
    assert res.exit_code == 1
    assert json.loads(res.stdout)["error"]["code"] == "confirmation_required"
    assert ws.config_path.read_bytes() == before

    text = ws.config_path.read_text(encoding="utf-8")
    text = text.replace("gatewayTls: off", "gatewayTls: internal", 1)
    ws.config_path.write_text(text, encoding="utf-8")
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root_cert = caddy_root_cert_path(ws)
    root_cert.parent.mkdir(parents=True, exist_ok=True)
    root_cert.write_text("test CA presence marker", encoding="utf-8")

    refreshed = runner.invoke(
        app,
        [*base, "set", "lan", "--network", "192.168.1.0/24", "--network", "10.0.0.5/32", "--preview", "--json"],
    )
    assert refreshed.exit_code == 0, refreshed.output
    assert json.loads(refreshed.stdout)["preview"]["blocked"] is False
    digest = json.loads(refreshed.stdout)["preview"]["confirmationDigest"]
    res = runner.invoke(
        app,
        [
            *base,
            "set",
            "lan",
            "--network",
            "192.168.1.0/24",
            "--network",
            "10.0.0.5/32",
            "--preview-digest",
            digest,
            "--confirm",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.stdout + res.output
    applied = json.loads(res.stdout)
    assert applied["ok"] is True and applied["policy"]["scope"] == "lan"
    assert load_config(ws).visibility.management.networks == ["192.168.1.0/24", "10.0.0.5/32"]
    res = runner.invoke(app, [*base, "show", "--json"])
    assert json.loads(res.stdout)["management"]["scope"] == "lan"

    # 更新已有实例不接受 --visibility
    res = runner.invoke(
        app,
        ["--workspace", str(root), "import", str(tmp_path / "x.zip"), "--update", "demo", "--visibility", "lan"],
    )
    assert res.exit_code == 2


def test_agent_visibility_redacted_preview_and_trusted_confirmation_gate(api_env) -> None:
    import json

    from local_webpage_access.visibility_agent import (
        AgentVisibilityConfirmationError,
        ConfirmationContext,
        agent_visibility_apply,
        agent_visibility_capabilities,
        agent_visibility_preview,
        redact_visibility_payload,
        redacted_visibility_snapshot,
        validate_agent_confirmation,
    )

    client, ws, _token, gateway, app = api_env
    config = load_config(ws)
    registry = app.state.registry
    caps = agent_visibility_capabilities()
    assert caps["remoteAgentWrite"] is False
    assert caps["managementPublicOption"] is False
    assert caps["previewOnlyWithoutTrustedConfirmation"] is True

    # 脱敏：密钥字段、Bearer 与查询令牌、工作区绝对路径均不泄露
    raw = {
        "token": "secret-value",
        "nested": {"Authorization": "Bearer abcdefghijkl", "url": "http://x/?token=abc123"},
        "path": str(ws.root),
    }
    cleaned = redact_visibility_payload(raw, workspace_root=str(ws.root))
    dumped = json.dumps(cleaned)
    assert "secret-value" not in dumped and "abcdefghijkl" not in dumped
    assert "abc123" not in dumped and str(ws.root) not in dumped

    snapshot = redacted_visibility_snapshot(ws, config, registry)
    assert snapshot["ok"] is True and snapshot["readOnly"] is True
    assert snapshot["redaction"] == {"applied": True, "secretsIncluded": False}
    assert str(ws.root) not in json.dumps(snapshot)

    # 只读预览不写入
    before_cfg = ws.config_path.read_bytes()
    before_state = _api_state(ws)
    preview = agent_visibility_preview(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert preview["ok"] is True and preview["writesPerformed"] is False
    assert preview["preview"]["confirmation_digest"]
    assert ws.config_path.read_bytes() == before_cfg
    assert _api_state(ws) == before_state

    # 公网预览未显式选择方式时拒绝，不允许自动直开
    with pytest.raises(ValueError):
        agent_visibility_preview(
            ws,
            config,
            registry,
            action="publish",
            instance_id="demo",
            private=["lan"],
            mode=None,
            listen_host=None,
            listen_port=None,
            gateway=gateway,
        )
    publish_preview = agent_visibility_preview(
        ws,
        config,
        registry,
        action="publish",
        instance_id="demo",
        private=["lan"],
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41000,
        gateway=gateway,
    )
    assert publish_preview["writesPerformed"] is False
    assert publish_preview["preview"]["mode"] == "loopback"

    # 无确认通道、远程 Agent、导入元数据、旧客户端、自动任务均不得替代确认
    bad_contexts = [
        None,
        ConfirmationContext(channel="remote_agent", trusted_local=True, operator_kind="maintainer", token_valid=True, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="import_metadata", trusted_local=True, operator_kind="maintainer", token_valid=True, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="legacy_client", trusted_local=True, operator_kind="maintainer", token_valid=True, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="automation", trusted_local=True, operator_kind="maintainer", token_valid=True, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="local_trusted", trusted_local=True, operator_kind="agent", token_valid=True, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="local_trusted", trusted_local=True, operator_kind="maintainer", token_valid=False, loopback=True, request_source="127.0.0.1"),
        ConfirmationContext(channel="local_trusted", trusted_local=True, operator_kind="maintainer", token_valid=True, loopback=False, request_source="192.168.1.9"),
    ]
    for ctx in bad_contexts:
        decision = validate_agent_confirmation(ctx)
        assert decision["allowed"] is False
        assert decision["handoffToMaintainer"] is True
        with pytest.raises(AgentVisibilityConfirmationError):
            agent_visibility_apply(
                ws,
                config,
                registry,
                action="set-private",
                instance_id="demo",
                private=["lan", "tailscale"],
                preview_digest=preview["preview"]["confirmation_digest"],
                confirmed=True,
                confirmation=ctx,
                gateway=gateway,
                workspace_root=str(ws.root),
            )
    assert _api_state(ws) == before_state

    # 本机可信维护者确认：沿同一服务层预览摘要约束执行
    good = ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        loopback=True,
        request_source="127.0.0.1",
    )
    assert validate_agent_confirmation(good)["allowed"] is True
    applied = agent_visibility_apply(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        preview_digest=preview["preview"]["confirmation_digest"],
        confirmed=True,
        confirmation=good,
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert applied["instance_id"] == "demo"
    assert _api_state(ws)["private_scope"] == ["lan", "tailscale"]


def test_cli_workspace_visibility_migration_commands_guard_and_json(tmp_path: Path) -> None:
    import json

    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    root = tmp_path / "migrate-cli-ws"
    init_workspace(root, start_manager=False)
    runner = CliRunner()
    base = ["--workspace", str(root), "workspace"]
    res = runner.invoke(app, [*base, "visibility-migrate-preview", "--json"])
    assert res.exit_code == 0, res.stdout + res.output
    preview = json.loads(res.stdout)
    assert preview["ok"] is True and preview["confirmationDigest"]
    assert preview["classification"] in ("current", "new")
    # 未备份确认：非零且不执行
    res = runner.invoke(
        app,
        [*base, "visibility-migrate-apply", "--preview-digest", preview["confirmationDigest"], "--json"],
    )
    assert res.exit_code == 1
    error = json.loads(res.stdout)["error"]
    assert error["code"] == "backup_not_confirmed"
    # 恢复命令：缺少确认或快照均非零且不自动启动旧服务
    res = runner.invoke(app, [*base, "visibility-migrate-restore", "--json"])
    assert res.exit_code == 1
    restored = json.loads(res.stdout)
    assert restored["ok"] is False


@pytest.mark.parametrize("bad_port", [True, [8080], {"p": 1}, 8080.5, "80x", "42000"])
def test_public_args_reject_non_integer_listen_port(bad_port) -> None:
    from local_webpage_access.manager_visibility_routes import register_visibility_routes  # noqa: F401
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()

    class _Ws:
        pass

    app.state.workspace = _Ws()
    app.state.config = object()
    app.state.registry = object()
    from fastapi import Depends

    register_visibility_routes(app, Depends(lambda: None))
    client = TestClient(app)
    res = client.post(
        "/api/visibility/instances/demo/preview",
        json={"mode": "direct", "listenHost": "192.168.1.9", "listenPort": bad_port},
    )
    assert res.status_code in (400, 403), res.text


# ---- merged from test_visibility_w10_fixes.py ----

FakeGateway__visibility_w10_fixes = FakeVisibilityGateway


def _seed(reg: Registry, ws: Workspace, iid: str = "demo", *, private=("lan",), host_port=21001):
    manifest = InstanceManifest(
        id=iid,
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port),
        network=NetworkConfig(
            hostPort=host_port,
            lanUrl=f"http://192.168.1.8:{host_port}/",
            healthUrl=f"http://127.0.0.1:{host_port}/",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private))
    return manifest


def _workspace_reg(tmp_path: Path, *, private=("lan",)) -> tuple[Workspace, Registry]:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws, private=private)
    return ws, reg


@pytest.fixture()
def api_env__visibility_w10_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "api-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, ws)
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    gateway = FakeGateway__visibility_w10_fixes()
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    client = TestClient(
        app,
        client=("127.0.0.1", 45678),
        base_url="http://127.0.0.1:17800",
        headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
    )
    client.__enter__()
    try:
        yield client, ws, reg, gateway, app
    finally:
        client.__exit__(None, None, None)
        reg.close()


def _enable_outlet(client: TestClient) -> None:
    pv = client.post("/api/visibility/outlet/preview", json={"enabled": True})
    assert pv.status_code == 200, pv.text
    digest = pv.json()["preview"]["confirmationDigest"]
    ap = client.post(
        "/api/visibility/outlet/apply",
        json={"enabled": True, "previewDigest": digest, "confirmed": True},
    )
    assert ap.status_code == 200, ap.text


# ---- BUG-1289 / BUG-1297：端口释放核对与主机台账收敛 --------------------------


def test_bug1289_release_blocks_active_grant_or_open_listener(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.visibility_store import release_reservation

    ws, reg = _workspace_reg(tmp_path)
    try:
        reserve_resource(
            reg,
            port=42111,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="retracted",
        )
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
            ),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42111,
            },
        )
        args = dict(
            port=42111,
            address_family="ipv4",
            listen_host="127.0.0.1",
            verified_clear=True,
            confirmed_by="maintainer",
            release_reason="cleanup",
            release_evidence={
                "active_connections": 0,
                "backend_clear": True,
                "external_mapping": "confirmed_removed",
            },
        )
        # 授权仍有效：即使声明已清理也阻断
        with pytest.raises(VisibilityBlockedError) as exc:
            release_reservation(reg, workspace=ws, **args)
        assert getattr(exc.value, "code", "") == "reservation_in_use"
        assert 42111 in reserved_ports(reg)

        # 撤销授权后，若实际监听仍开放（或未知）继续阻断
        with reg.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoked' WHERE scope = 'public'"
            )
        import local_webpage_access.visibility_apply as apply_mod

        monkeypatch.setattr(apply_mod, "listener_socket_state", lambda h, p, timeout=0.4: "open")
        with pytest.raises(VisibilityBlockedError, match="监听"):
            release_reservation(reg, workspace=ws, **args)

        # 核实关闭后允许释放
        monkeypatch.setattr(apply_mod, "listener_socket_state", lambda h, p, timeout=0.4: "closed")
        released = release_reservation(reg, workspace=ws, **args)
        assert released["state"] == "released"
        assert 42111 not in reserved_ports(reg)
    finally:
        reg.close()


def test_bug1297_release_retry_reconciles_host_ledger(tmp_path: Path, monkeypatch) -> None:
    import local_webpage_access.visibility_store as store_mod

    ws, reg = _workspace_reg(tmp_path)
    try:
        reserve_resource(
            reg,
            port=42122,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="retracted",
        )
        args = dict(
            port=42122,
            address_family="ipv4",
            listen_host="127.0.0.1",
            verified_clear=True,
            confirmed_by="maintainer",
            release_reason="cleanup",
            release_evidence={
                "active_connections": 0,
                "backend_clear": True,
                "external_mapping": "confirmed_removed",
            },
            workspace=ws,
        )
        import local_webpage_access.visibility_apply as apply_mod

        monkeypatch.setattr(apply_mod, "listener_socket_state", lambda h, p, timeout=0.4: "closed")
        real_connect = store_mod._host_connect

        def boom():
            raise RuntimeError("host ledger unavailable")

        monkeypatch.setattr(store_mod, "_host_connect", boom)
        with pytest.raises(RuntimeError):
            store_mod.release_reservation(reg, **args)
        # 主机写入失败不得先把本地记录标成 released
        assert 42122 in reserved_ports(reg, include_host_ledger=False)
        monkeypatch.setattr(store_mod, "_host_connect", real_connect)
        released = store_mod.release_reservation(reg, **args)
        assert released["state"] == "released"
        assert 42122 not in reserved_ports(reg)
    finally:
        reg.close()


# ---- BUG-1290 / BUG-1291：init 绕过保护 --------------------------------------


def test_bug1290_init_force_blocks_active_public_publishing(tmp_path: Path) -> None:
    ws, reg = _workspace_reg(tmp_path)
    try:
        reserve_resource(
            reg,
            port=42133,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="active",
        )
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
            ),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42133,
            },
        )
        before = ws.config_path.read_bytes()
        with pytest.raises(ValueError, match="公网|force"):
            init_workspace(ws.root, force=True, start_manager=False)
        assert ws.config_path.read_bytes() == before
        assert list_grants(reg, instance_id="demo")
    finally:
        reg.close()


def test_bug1291_repeat_init_rejects_visibility_policy_args(tmp_path: Path) -> None:
    ws, reg = _workspace_reg(tmp_path)
    reg.close()
    before = ws.config_path.read_bytes()
    with pytest.raises(ValueError, match="已有工作区不能通过 init"):
        init_workspace(
            ws.root,
            start_manager=False,
            management_scope="lan",
            management_networks=["192.168.1.0/24"],
        )
    assert ws.config_path.read_bytes() == before
    with pytest.raises(ValueError, match="已有工作区不能通过 init"):
        init_workspace(
            ws.root,
            start_manager=False,
            application_default_private=["lan"],
        )
    assert ws.config_path.read_bytes() == before


# ---- BUG-1292：配置损坏阻断写入 ----------------------------------------------


@pytest.mark.parametrize("damage", ["corrupt", "missing", "empty"])
def test_bug1292_corrupt_config_blocks_api_apply(api_env__visibility_w10_fixes, damage) -> None:
    client, ws, reg, gateway, _app = api_env__visibility_w10_fixes
    pv = client.post(
        "/api/visibility/instances/demo/preview", json={"private": ["lan", "tailscale"]}
    )
    assert pv.status_code == 200, pv.text
    digest = pv.json()["preview"]["confirmation_digest"]
    if damage == "missing":
        ws.config_path.unlink()
    else:
        ws.config_path.write_text("managerPort: [broken" if damage == "corrupt" else "", encoding="utf-8")
    applied_before = len(gateway.applied)
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": digest,
            "confirmed": True,
        },
    )
    assert res.status_code >= 400 and res.status_code < 500, res.text
    assert len(gateway.applied) == applied_before
    assert get_instance_state(reg, "demo") is not None


# ---- BUG-1293：CLI 预设与参数冲突 --------------------------------------------


def test_bug1293_cli_set_rejects_conflicting_preset_and_private(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, reg = _workspace_reg(tmp_path)
    reg.close()
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access", "set", "demo"]
    for args in (
        ["local", "--private", "lan", "--preview", "--json"],
        ["local", "--listen-port", "41222", "--preview", "--json"],
        ["lan", "--family", "ipv4", "--preview", "--json"],
        ["public", "--private", "lan", "--preview", "--json"],
        ["typo", "--private", "lan", "--preview", "--json"],
    ):
        res = runner.invoke(app, [*base, *args])
        assert res.exit_code != 0, (args, res.output)
    reg.open()
    try:
        assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    finally:
        reg.close()


# ---- BUG-1294 / BUG-1295：实例 API 严格解析与 private 语义 --------------------


def test_bug1294_instance_api_rejects_conflicts_and_parses_public_shapes(api_env__visibility_w10_fixes) -> None:
    client, _ws, _reg, _gateway, _app = api_env__visibility_w10_fixes
    bad_bodies = [
        {"private": [], "expectedRevision": 1, "expected_revision": True},
        {"mode": "loopback", "listenHost": "127.0.0.1", "listenPort": 41002,
         "listen_port": 41002.0},
        {
            "private": ["lan"],
            "mode": "loopback",
            "listenHost": "127.0.0.1",
            "listenPort": 42201,
            "publicBinding": {
                "mode": "direct",
                "listenHost": "192.168.1.9",
                "listenPort": 42201,
            },
        },
        {"private": ["lan"], "public": False, "mode": "loopback"},
        {"private": ["lan"], "unknownField": True},
        {
            "requested": {
                "private": ["lan"],
                "public": {"mode": "loopback", "protocol": "http"},
            }
        },
    ]
    for body in bad_bodies:
        res = client.post("/api/visibility/instances/demo/preview", json=body)
        assert res.status_code == 400, (body, res.status_code, res.text)

    only_binding = {
        "publicBinding": {
            "mode": "loopback",
            "listenHost": "127.0.0.1",
            "listenPort": 42202,
        }
    }
    res = client.post("/api/visibility/instances/demo/preview", json=only_binding)
    assert res.status_code == 200, res.text
    assert res.json()["preview"]["mode"] == "loopback"
    assert res.json()["preview"]["listen_port"] == 42202

    requested_full = {
        "requested": {
            "private": ["lan"],
            "public": {
                "mode": "loopback",
                "listenHost": "127.0.0.1",
                "listenPort": 42203,
            },
        }
    }
    res = client.post("/api/visibility/instances/demo/preview", json=requested_full)
    assert res.status_code == 200, res.text
    assert res.json()["preview"]["mode"] == "loopback"
    assert res.json()["preview"]["listen_port"] == 42203


def test_bug1295_api_publish_omitted_private_preserves_lan(api_env__visibility_w10_fixes) -> None:
    client, ws, reg, gateway, _app = api_env__visibility_w10_fixes
    _enable_outlet(client)
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    body = {
        "mode": "loopback",
        "listenHost": "127.0.0.1",
        "listenPort": 42210,
    }
    pv = client.post("/api/visibility/instances/demo/preview", json=body)
    assert pv.status_code == 200, pv.text
    preview = pv.json()["preview"]
    assert preview["target_policy"]["private"] == ["lan"]
    digest = preview["confirmation_digest"]
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={**body, "previewDigest": digest, "confirmed": True},
    )
    assert ap.status_code == 200, ap.text
    state = get_instance_state(reg, "demo")
    assert state["private_scope"] == ["lan"]
    assert state["public_mode"] == "loopback"

    # 显式空列表才清空
    reg2 = Registry(ws.db_path)
    reg2.open()
    try:
        set_instance_policy(
            reg2,
            "demo",
            InstanceVisibilityPolicy(private=[]),
        )
        assert get_instance_state(reg2, "demo")["private_scope"] == []
    finally:
        reg2.close()


# ---- BUG-1296：确认摘要绑定工作区身份 ----------------------------------------


def test_bug1296_digests_are_workspace_scoped(tmp_path: Path) -> None:
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        apply_management_change,
        preview_application_default_change,
        preview_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        preview_outlet_change,
    )

    ws_a, reg_a = _workspace_reg(tmp_path / "a")
    ws_b, reg_b = _workspace_reg(tmp_path / "b")
    try:
        pv_a = preview_outlet_change(ws_a, reg_a, True)
        pv_b = preview_outlet_change(ws_b, reg_b, True)
        assert pv_a["confirmationDigest"] != pv_b["confirmationDigest"]
        with pytest.raises(VisibilityBlockedError) as exc:
            apply_outlet_change(
                ws_b,
                reg_b,
                True,
                preview_digest=pv_a["confirmationDigest"],
                confirmed=True,
                gateway=FakeGateway__visibility_w10_fixes(),
            )
        assert getattr(exc.value, "code", "") == "stale_preview"

        default_a = preview_application_default_change(ws_a, ["lan"])
        default_b = preview_application_default_change(ws_b, ["lan"])
        assert default_a["confirmationDigest"] != default_b["confirmationDigest"]
        with pytest.raises(VisibilityPolicyError) as exc2:
            apply_application_default_change(
                ws_b,
                ["lan"],
                preview_digest=default_a["confirmationDigest"],
            )
        assert getattr(exc2.value, "code", "") == "stale_preview"

        cfg_a = load_config(ws_a)
        cfg_b = load_config(ws_b)
        target = {"scope": "lan", "networks": ["192.168.1.0/24"]}
        mg_a = preview_management_change(
            cfg_a.visibility.management, target, workspace=ws_a
        )
        mg_b = preview_management_change(
            cfg_b.visibility.management, target, workspace=ws_b
        )
        assert mg_a["confirmationDigest"] != mg_b["confirmationDigest"]
        with pytest.raises(VisibilityPolicyError) as exc3:
            apply_management_change(
                ws_b,
                target,
                preview_digest=mg_a["confirmationDigest"],
                confirmed=True,
                gateway=FakeGateway__visibility_w10_fixes(),
            )
        assert getattr(exc3.value, "code", "") == "stale_preview"
    finally:
        reg_a.close()
        reg_b.close()


# ---- BUG-1298 / BUG-1299：LAN 网段差异与严格参数 -----------------------------


def test_bug1298_lan_network_reduction_requires_confirmation(tmp_path: Path) -> None:
    from local_webpage_access.visibility_service import (
        apply_policy_change,
        preview_instance_policy,
    )

    ws, reg = _workspace_reg(tmp_path)
    cfg = Config(
        staticGateway="caddy",
        visibility=WorkspaceVisibilityPolicy(
            lanNetworks=["192.168.0.0/16"],
        ),
    )
    cfg.save(ws.config_path)
    gateway = FakeGateway__visibility_w10_fixes()
    try:
        target = InstanceVisibilityPolicy(
            private=["lan"], lanNetworks=["192.168.1.0/24"]
        )
        preview = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
        assert preview["requires_confirmation"] is True
        assert any(item.get("kind") == "lan_network" for item in preview["removed"])
        assert any(item.get("kind") == "lan_network" for item in preview["added"])
        with pytest.raises(VisibilityBlockedError) as exc:
            apply_policy_change(
                reg,
                "demo",
                target,
                gateway=gateway,
                preview_digest=preview["confirmation_digest"],
                confirmed=False,
                config=cfg,
            )
        assert getattr(exc.value, "code", "") == "confirmation_required"
        assert get_instance_state(reg, "demo")["lan_networks"] is None
        applied = apply_policy_change(
            reg,
            "demo",
            target,
            gateway=gateway,
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            config=cfg,
        )
        assert applied["verified"] is True
        assert get_instance_state(reg, "demo")["lan_networks"] == ["192.168.1.0/24"]
    finally:
        reg.close()


def test_bug1299_api_rejects_non_integer_port_revision_and_bad_alias(api_env__visibility_w10_fixes) -> None:
    client, _ws, reg, _gateway, _app = api_env__visibility_w10_fixes
    reserve_resource(
        reg,
        port=42220,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id="demo",
        reason="retained",
    )
    evidence = {
        "activeConnections": 0,
        "backendClear": True,
        "externalMapping": "confirmed_removed",
    }
    res = client.post(
        "/api/visibility/reservations/release",
        json={
            "port": 42220.9,
            "listenHost": "127.0.0.1",
            "confirmed": True,
            "confirmedBy": "maintainer",
            "reason": "cleanup",
            "evidence": evidence,
        },
    )
    assert res.status_code == 400, res.text
    assert 42220 in reserved_ports(reg)

    pv = client.post("/api/visibility/instances/demo/preview", json={"private": ["lan"]})
    digest = pv.json()["preview"]["confirmation_digest"]
    for body in (
        {"private": ["lan"], "previewDigest": digest, "expectedRevision": 1.5},
        {"private": ["lan"], "previewDigest": digest, "alias": ["bad"]},
    ):
        response = client.post("/api/visibility/instances/demo/apply", json=body)
        assert response.status_code == 400, response.text
    res = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan"], "expectedRevision": 99},
    )
    assert res.status_code == 409, res.text
    assert res.json()["ok"] is False


# ---- BUG-1300：工作区级操作幂等与审计 ----------------------------------------


def test_bug1300_workspace_operations_are_idempotent_and_recorded(api_env__visibility_w10_fixes) -> None:
    client, ws, reg, _gateway, _app = api_env__visibility_w10_fixes
    # 出口 apply：同 operationId 重放返回原结果，不新增操作
    pv = client.post("/api/visibility/outlet/preview", json={"enabled": True})
    digest = pv.json()["preview"]["confirmationDigest"]
    body = {
        "enabled": True,
        "previewDigest": digest,
        "confirmed": True,
        "operationId": "op-outlet-w10",
    }
    first = client.post("/api/visibility/outlet/apply", json=body)
    assert first.status_code == 200, first.text
    count_after_first = len(list_operations(reg))
    assert any(op["operation_id"] == "op-outlet-w10" for op in list_operations(reg))
    second = client.post("/api/visibility/outlet/apply", json=body)
    assert second.status_code == 200, second.text
    assert second.json().get("idempotent") is True
    assert len(list_operations(reg)) == count_after_first
    conflict = client.post(
        "/api/visibility/outlet/apply",
        json={**body, "enabled": False},
    )
    assert conflict.status_code == 409

    # 默认值 apply：同 operationId 重放 + 异参冲突 + 操作记录
    dpv = client.post(
        "/api/visibility/defaults/preview", json={"private": ["lan", "tailscale"]}
    )
    ddigest = dpv.json()["preview"]["confirmationDigest"]
    dbody = {
        "private": ["lan", "tailscale"],
        "previewDigest": ddigest,
        "operationId": "op-defaults-w10",
    }
    dfirst = client.post("/api/visibility/defaults/apply", json=dbody)
    assert dfirst.status_code == 200, dfirst.text
    dcount = len(list_operations(reg))
    assert any(op["operation_id"] == "op-defaults-w10" for op in list_operations(reg))
    dsecond = client.post("/api/visibility/defaults/apply", json=dbody)
    assert dsecond.status_code == 200 and dsecond.json().get("idempotent") is True
    assert len(list_operations(reg)) == dcount
    dconflict = client.post(
        "/api/visibility/defaults/apply",
        json={**dbody, "private": ["lan"]},
    )
    assert dconflict.status_code == 409

    # 管理范围 no-change apply 也写入可追溯记录且可幂等重放
    current = load_config(ws).visibility.management
    target = current.model_dump(mode="json")
    mpv = client.post("/api/visibility/management/preview", json={"target": target})
    mdigest = mpv.json()["preview"]["confirmationDigest"]
    mbody = {
        "target": target,
        "previewDigest": mdigest,
        "confirmed": True,
        "operationId": "op-management-w10",
    }
    mfirst = client.post("/api/visibility/management/apply", json=mbody)
    assert mfirst.status_code == 200, mfirst.text
    mcount = len(list_operations(reg))
    assert any(op["operation_id"] == "op-management-w10" for op in list_operations(reg))
    msecond = client.post("/api/visibility/management/apply", json=mbody)
    assert msecond.status_code == 200 and msecond.json().get("idempotent") is True
    assert len(list_operations(reg)) == mcount


# ---- BUG-1301 / BUG-1302：只读查询与恢复信息 ---------------------------------


def test_bug1301_manager_show_and_preview_do_not_create_db(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    root = tmp_path / "no-db-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    for path in (ws.db_path, ws.db_path.with_name(ws.db_path.name + "-wal"), ws.db_path.with_name(ws.db_path.name + "-shm")):
        path.unlink(missing_ok=True)
    assert not ws.db_path.exists()
    runner = CliRunner()
    res = runner.invoke(
        app, ["--workspace", str(root), "manager", "visibility", "show", "--json"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["readOnly"] is True
    assert not ws.db_path.exists()
    res = runner.invoke(
        app,
        [
            "--workspace",
            str(root),
            "manager",
            "visibility",
            "set",
            "lan",
            "--network",
            "192.168.1.0/24",
            "--preview",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert not ws.db_path.exists()


def test_bug1302_recovery_url_and_availability_use_real_config(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    root = tmp_path / "recovery-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    text = ws.config_path.read_text(encoding="utf-8")
    import re

    text = re.sub(r"managerPort:\s*\d+", "managerPort: 27808", text)
    text = re.sub(r"managerEnabled:\s*(true|false)", "managerEnabled: true", text)
    ws.config_path.write_text(text, encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(
        app, ["--workspace", str(root), "manager", "visibility", "show", "--json"]
    )
    assert res.exit_code == 0, res.output
    shown = json.loads(res.stdout)
    assert shown["localRecoveryUrl"] == "http://127.0.0.1:27808/"
    assert shown["localRecoveryAvailable"] is True
    res = runner.invoke(
        app,
        [
            "--workspace",
            str(root),
            "manager",
            "visibility",
            "set",
            "lan",
            "--network",
            "192.168.1.0/24",
            "--preview",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    preview = json.loads(res.stdout)["preview"]
    assert preview["localRecoveryUrl"] == "http://127.0.0.1:27808/"
    assert preview["localRecoveryAvailable"] is True

    # 管理服务禁用时 CLI 不谎报可用
    text = re.sub(r"managerEnabled:\s*(true|false)", "managerEnabled: false", text)
    ws.config_path.write_text(text, encoding="utf-8")
    res = runner.invoke(
        app, ["--workspace", str(root), "manager", "visibility", "show", "--json"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["localRecoveryAvailable"] is False

    # 旧工作区提示指向可用迁移命令
    legacy = tmp_path / "legacy-ws"
    legacy.mkdir()
    (legacy / "local-web.yml").write_text("managerPort: 17811\n", encoding="utf-8")
    res = runner.invoke(
        app, ["--workspace", str(legacy), "manager", "visibility", "show"]
    )
    assert res.exit_code != 0
    combined = res.output + (res.stderr or "")
    assert "visibility-migrate-preview" in combined
    assert "lwa migrate" not in combined


# ---- BUG-1303～1306：Agent / MCP 接入、确认与脱敏 -----------------------------


def test_bug1303_agent_exposes_visibility_capabilities_snapshot_preview(tmp_path: Path) -> None:
    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import VisibilityPreviewInput
    from local_webpage_access.agent.service import AgentService

    ws, reg = _workspace_reg(tmp_path)
    try:
        svc = AgentService(
            ws,
            load_config(ws),
            reg,
            Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES),
        )
        caps = svc.get_capabilities()
        dumped = caps.model_dump()
        assert dumped["visibility"] is not None
        assert dumped["visibility"]["readSnapshot"] is True
        assert dumped["visibility"]["preview"] is True
        assert dumped["visibility"]["remoteAgentWrite"] is False
        assert dumped["visibility"]["handoffToMaintainerWhenNoTrustedChannel"] is True
        snap = dumped["visibilitySnapshot"]
        assert snap is not None and snap["ok"] is True
        assert snap["redaction"]["secretsIncluded"] is False
        assert str(ws.root) not in json.dumps(snap, ensure_ascii=False)

        detail = svc.get_instance("demo")
        assert detail.visibility is not None
        assert detail.visibility["model"] == "visibility-v1"
        assert detail.visibility["private"] == ["lan"]

        preview = svc.preview_visibility(
            VisibilityPreviewInput(action="set-private", instanceId="demo", private=["lan", "tailscale"])
        )
        assert preview["ok"] is True and preview["writesPerformed"] is False
        assert preview["preview"]["confirmation_digest"]
        assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    finally:
        reg.close()


def test_bug1304_agent_access_urls_filters_revoked_lan_address(tmp_path: Path) -> None:
    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import GetAccessUrlsInput
    from dataclasses import replace

    from local_webpage_access.agent.service import AgentService

    ws, reg = _workspace_reg(tmp_path)
    try:
        svc = AgentService(
            ws,
            load_config(ws),
            reg,
            Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES),
        )
        ok = svc.get_access_urls(GetAccessUrlsInput(instanceId="demo"))
        # LAN 已授权也不能回退到 manifest 历史直连地址。必须有当前实例的已核实路由。
        assert {entry.audience for entry in ok.urls} == {"localhost"}
        assert ok.visibility["lanAuthorized"] and not ok.visibility["lanListenerVerified"]
        from local_webpage_access.visibility_apply import _write_state
        from local_webpage_access.visibility_routes import RouteEntry, RoutePlan, write_route_manifest

        state = get_instance_state(reg, "demo")
        route = RouteEntry(
            entry_id="private:demo", scope="private", access_mode="lan",
            workspace_id=state["workspace_id"], instance_id="demo", instance_identity=state["identity"],
            address_family="ipv4", listen_host="192.168.1.8", listen_port=8080,
            upstream_port=21001, aliases=("album",), allowed_sources=("192.168.1.0/24",),
            policy_revision=state["policy_revision"], route_version=state["route_version"],
            protocol="https", tls="internal",
        )
        plan = RoutePlan(workspace_id=state["workspace_id"], routes=(route,))
        write_route_manifest(ws, plan)
        query = GetAccessUrlsInput(instanceId="demo", perspective="lan")
        _write_state(ws, {"status": "verified", "applied_digest": "stale"})
        assert not svc.get_access_urls(query).urls
        _write_state(ws, {"status": "verified", "applied_digest": plan.digest()})
        active = svc.get_access_urls(query)
        assert active.visibility["lanListenerVerified"]
        assert [entry.url for entry in active.urls] == ["https://192.168.1.8:8080/album/"]
        # 内部 HTTPS 下，未授权分享的明文路由不能充当可用地址。
        plain = RoutePlan(
            workspace_id=plan.workspace_id,
            routes=(replace(route, protocol="http", tls="off"),),
        )
        write_route_manifest(ws, plain)
        _write_state(ws, {"status": "verified", "applied_digest": plain.digest()})
        stale = svc.get_access_urls(query)
        assert stale.urls == [] and not stale.visibility["lanListenerVerified"]
        write_route_manifest(ws, plan)
        _write_state(ws, {"status": "verified", "applied_digest": plan.digest()})
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=[]))
        filtered = svc.get_access_urls(
            GetAccessUrlsInput(instanceId="demo", perspective="lan")
        )
        assert filtered.urls == []
        assert filtered.visibility is not None
        assert filtered.visibility["filteredHistoricalLanUrl"] is True
    finally:
        reg.close()


def test_bug1305_confirmation_rejects_string_bool_and_missing_source(
    tmp_path: Path, api_env__visibility_w10_fixes
) -> None:
    from local_webpage_access.visibility_agent import (
        AgentVisibilityConfirmationError,
        agent_visibility_apply,
        validate_agent_confirmation,
    )

    base = {
        "channel": "local_trusted",
        "trusted_local": True,
        "operator_kind": "maintainer",
        "token_valid": True,
        "loopback": True,
        "request_source": "127.0.0.1",
    }
    bad1 = {**base, "trusted_local": "false"}
    bad2 = {k: v for k, v in base.items() if k != "request_source"}
    bad3 = {**base, "request_source": "127.evil"}
    for ctx in (bad1, bad2, bad3):
        decision = validate_agent_confirmation(ctx)
        assert decision["allowed"] is False
        assert decision["handoffToMaintainer"] is True
    client, ws, reg, gateway, app = api_env__visibility_w10_fixes
    with pytest.raises(AgentVisibilityConfirmationError):
        agent_visibility_apply(
            ws,
            load_config(ws),
            reg,
            action="set-private",
            instance_id="demo",
            private=["lan", "tailscale"],
            preview_digest="x",
            confirmed=True,
            confirmation=bad1,
            gateway=gateway,
        )
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]


def test_bug1306_agent_redaction_covers_common_credential_formats(tmp_path: Path) -> None:
    from local_webpage_access.visibility_agent import redact_visibility_payload

    raw = {
        "apiKey": "sk-test-secret",
        "nested": {
            "access_token": "query-secret-value",
            "url": "http://example.test/?access_token=abc123secret",
            "note": "token=plain token-value password=plain-password-value",
        },
        "path": str(tmp_path / "secret-workspace"),
    }
    cleaned = redact_visibility_payload(raw, workspace_root=str(tmp_path / "secret-workspace"))
    dumped = json.dumps(cleaned, ensure_ascii=False)
    for secret in (
        "sk-test-secret",
        "query-secret-value",
        "abc123secret",
        "plain-password-value",
        "secret-workspace",
    ):
        assert secret not in dumped, (secret, dumped)
    assert "token=***" in dumped
    assert "password=***" in dumped


# ---- BUG-1307：错误分类统一 --------------------------------------------------


def test_bug1307_error_status_maps_by_business_code_and_recover_not_500(api_env__visibility_w10_fixes) -> None:
    client, _ws, _reg, _gateway, _app = api_env__visibility_w10_fixes
    missing = LwaError("缺少确认", code="missing_confirmation")
    missing_blocked = VisibilityBlockedError("缺少确认")
    missing_blocked.code = "missing_confirmation"
    stale = VisibilityPolicyError("过期")
    stale.code = "stale_preview"
    stale_blocked = VisibilityBlockedError("过期")
    stale_blocked.code = "stale_preview"
    assert visibility_error_status(missing) == visibility_error_status(missing_blocked)
    assert visibility_error_status(stale) == visibility_error_status(stale_blocked)
    assert visibility_error_status(missing) == 409
    assert visibility_error_status(stale) == 409
    assert visibility_error_code(missing_blocked) == "missing_confirmation"

    res = client.post("/api/visibility/recover", json={})
    assert res.status_code == 409, res.text
    assert res.status_code != 500
    assert res.json()["error"]["code"] == "missing_confirmation"
    res = client.post(
        "/api/visibility/recover",
        json={"confirmed": True, "unknownField": 1},
    )
    assert res.status_code == 400, res.text
    assert res.json()["error"]["code"] == "invalid_request"


# ---- BUG-1308：CLI 文本预览展示差异与阻断理由 --------------------------------


def test_bug1308_cli_preview_text_shows_removed_entries_and_blocked_reasons(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, reg = _workspace_reg(tmp_path)
    try:
        runner = CliRunner()
        base = ["--workspace", str(ws.root), "access"]
        res = runner.invoke(app, [*base, "set", "demo", "local", "--preview"])
        assert res.exit_code == 0, res.output
        out = res.stdout + (res.stderr or "")
        assert "新增入口" in out and "撤销入口" in out
        assert "私网 lan" in out and "阻断理由" in out

        # 公网预览展示公开前检查与阻断理由
        res = runner.invoke(
            app,
            [
                *base,
                "set",
                "demo",
                "public",
                "--mode",
                "loopback",
                "--listen-host",
                "127.0.0.1",
                "--listen-port",
                "42230",
                "--preview",
            ],
        )
        assert res.exit_code == 0, res.output
        out = res.stdout + (res.stderr or "")
        assert "公开前检查" in out and "阻断理由" in out and "出口未激活" in out

        # 有依赖时启用出口文本展示阻断理由
        reserve_resource(
            reg,
            port=42231,
            address_family="ipv4",
            listen_host="127.0.0.1",
            instance_id="demo",
            reason="active",
        )
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan"], public=PublicGrant(mode="loopback", protocol="http")
            ),
            public_binding={
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 42231,
            },
        )
        res = runner.invoke(app, [*base, "outlet", "--enable", "--preview"])
        assert res.exit_code == 0, res.output
        out = res.stdout + (res.stderr or "")
        assert "阻断理由" in out and "未清理的公网授权" in out
        assert "demo" in out
    finally:
        reg.close()


# ---- BUG-1309：CLI 应用默认范围变更命令 --------------------------------------


def test_bug1309_cli_application_default_preview_apply_and_reset(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    root = tmp_path / "default-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    runner = CliRunner()
    base = ["--workspace", str(root), "manager", "visibility"]
    res = runner.invoke(
        app,
        [*base, "default", "--private", "lan", "--private", "tailscale", "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    preview = json.loads(res.stdout)["preview"]
    assert preview["target"]["private"] == ["lan", "tailscale"]
    digest = preview["confirmationDigest"]
    res = runner.invoke(
        app,
        [
            *base,
            "default",
            "--private",
            "lan",
            "--private",
            "tailscale",
            "--preview-digest",
            digest,
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert load_config(ws).visibility.applicationDefault.private == ["lan", "tailscale"]
    res = runner.invoke(app, [*base, "default", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    no_arg_preview = json.loads(res.stdout)["preview"]
    assert no_arg_preview["target"]["private"] == ["lan", "tailscale"]
    assert no_arg_preview["changed"] is False
    reg = Registry(ws.db_path)
    reg.open()
    try:
        ops = list_operations(reg)
        assert any(op["kind"] == "visibility.application_default" for op in ops)
    finally:
        reg.close()

    # 改回空集合（local）
    res = runner.invoke(app, [*base, "default", "local", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    reset_preview = json.loads(res.stdout)["preview"]
    assert reset_preview["target"]["private"] == []
    res = runner.invoke(
        app,
        [
            *base,
            "default",
            "--reset",
            "--preview-digest",
            reset_preview["confirmationDigest"],
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert load_config(ws).visibility.applicationDefault.private == []


# ---- BUG-1310 / BUG-1311：撤回真实保留结果与未确认零写入 ----------------------


def test_bug1310_revoke_never_public_reports_no_retained_binding(tmp_path: Path) -> None:
    from local_webpage_access.visibility_publish import (
        preview_revoke_public,
        revoke_public_instance,
    )

    ws, reg = _workspace_reg(tmp_path)
    gateway = FakeGateway__visibility_w10_fixes()
    try:
        preview = preview_revoke_public(reg, "demo", config=load_config(ws), gateway=gateway)
        result = revoke_public_instance(
            reg,
            "demo",
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=load_config(ws),
        )
        assert result["oldBindingRetained"] is False
        assert result["changed"] is False
        assert "无旧绑定" in result["note"]
        assert gateway.applied == []
        assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    finally:
        reg.close()


def test_bug1311_unconfirmed_cli_request_does_not_create_operation(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from local_webpage_access.cli import app

    ws, reg = _workspace_reg(tmp_path)
    try:
        runner = CliRunner()
        base = ["--workspace", str(ws.root), "access", "set", "demo"]
        res = runner.invoke(app, [*base, "local", "--preview", "--json"])
        assert res.exit_code == 0, res.output
        digest = json.loads(res.stdout)["preview"]["confirmation_digest"]
        res = runner.invoke(app, [*base, "local", "--preview-digest", digest, "--json"])
        assert res.exit_code != 0
        payload = json.loads(res.stdout)
        assert payload["ok"] is False
        assert list_operations(reg) == []
        assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    finally:
        reg.close()


# ---- merged from test_visibility_w10_round2_fixes.py ----

FakeGateway__visibility_w10_round2_fixes = FakeVisibilityGateway


def _seed__visibility_w10_round2_fixes(
    reg: Registry,
    ws: Workspace,
    iid: str = "demo",
    *,
    private=("lan",),
    host_port=21001,
) -> InstanceManifest:
    manifest = InstanceManifest(
        id=iid,
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=host_port),
        network=NetworkConfig(
            hostPort=host_port,
            lanUrl=f"http://192.168.1.8:{host_port}/",
            healthUrl=f"http://127.0.0.1:{host_port}/",
        ),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(reg, iid, default_private=list(private))
    return manifest


@pytest.fixture()
def api_env__visibility_w10_round2_fixes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    root = tmp_path / "api-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_w10_round2_fixes(reg, ws)
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)
    gateway = FakeGateway__visibility_w10_round2_fixes()
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    client = TestClient(
        app,
        client=("127.0.0.1", 45678),
        base_url="http://127.0.0.1:17800",
        headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
    )
    client.__enter__()
    try:
        yield client, ws, token, gateway, app
    finally:
        client.__exit__(None, None, None)
        reg.close()


def _good_context():
    from local_webpage_access.visibility_agent import ConfirmationContext

    return ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        loopback=True,
        request_source="127.0.0.1",
    )


# ---- 确认闸门：字典伪造、显式确认、摘要一次性/TTL ------------------------------


def test_confirmation_gate_rejects_dicts_requires_confirmed_and_single_use(
    api_env__visibility_w10_round2_fixes,
) -> None:
    import local_webpage_access.visibility_agent as agent_mod
    from local_webpage_access.visibility_agent import (
        AgentVisibilityConfirmationError,
        agent_visibility_apply,
        agent_visibility_preview,
        validate_agent_confirmation,
    )

    client, ws, _token, gateway, app = api_env__visibility_w10_round2_fixes
    reg = app.state.registry
    config = load_config(ws)
    good = _good_context()

    self_declared = {
        "channel": "local_trusted",
        "trusted_local": True,
        "operator_kind": "maintainer",
        "token_valid": True,
        "request_source": "127.0.0.1",
        "loopback": True,
    }
    decision = validate_agent_confirmation(self_declared)
    assert decision["allowed"] is False
    assert decision["code"] == "invalid_confirmation_context"

    preview = agent_visibility_preview(
        ws,
        config,
        reg,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    digest = preview["preview"]["confirmation_digest"]

    # 自报字典即使字段齐全也必须拒绝，且不能消费摘要
    with pytest.raises(AgentVisibilityConfirmationError) as exc:
        agent_visibility_apply(
            ws,
            config,
            reg,
            action="set-private",
            instance_id="demo",
            private=["lan", "tailscale"],
            preview_digest=digest,
            confirmed=True,
            confirmation=self_declared,
            gateway=gateway,
            workspace_root=str(ws.root),
        )
    assert getattr(exc.value, "code", "") == "invalid_confirmation_context"

    # 缺少 confirmed=true / 非严格 True 拒绝
    for bad_confirmed in (False, None, 1, "true"):
        with pytest.raises(AgentVisibilityConfirmationError) as exc:
            agent_visibility_apply(
                ws,
                config,
                reg,
                action="set-private",
                instance_id="demo",
                private=["lan", "tailscale"],
                preview_digest=digest,
                confirmed=bad_confirmed,  # type: ignore[arg-type]
                confirmation=good,
                gateway=gateway,
                workspace_root=str(ws.root),
            )
        assert getattr(exc.value, "code", "") == "missing_confirmation"

    # 未由本工作区预览签发的摘要拒绝
    with pytest.raises(AgentVisibilityConfirmationError) as exc:
        agent_visibility_apply(
            ws,
            config,
            reg,
            action="set-private",
            instance_id="demo",
            private=["lan", "tailscale"],
            preview_digest="not-issued-digest",
            confirmed=True,
            confirmation=good,
            gateway=gateway,
            workspace_root=str(ws.root),
        )
    assert getattr(exc.value, "code", "") == "stale_preview"
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]

    applied = agent_visibility_apply(
        ws,
        config,
        reg,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        preview_digest=digest,
        confirmed=True,
        confirmation=good,
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert applied["instance_id"] == "demo"
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan", "tailscale"]

    # 同一摘要重放必须拒绝
    with pytest.raises(AgentVisibilityConfirmationError) as exc:
        agent_visibility_apply(
            ws,
            config,
            reg,
            action="set-private",
            instance_id="demo",
            private=["lan", "tailscale"],
            preview_digest=digest,
            confirmed=True,
            confirmation=good,
            gateway=gateway,
            workspace_root=str(ws.root),
        )
    assert getattr(exc.value, "code", "") == "stale_preview"

    # 过期摘要拒绝
    preview2 = agent_visibility_preview(
        ws,
        config,
        reg,
        action="set-private",
        instance_id="demo",
        private=["lan"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    digest2 = preview2["preview"]["confirmation_digest"]
    assert digest2 != digest
    with agent_mod._PREVIEW_LOCK:
        agent_mod._PREVIEW_GRANTS[digest2] = (0.0, str(ws.root))
    with pytest.raises(AgentVisibilityConfirmationError) as exc:
        agent_visibility_apply(
            ws,
            config,
            reg,
            action="set-private",
            instance_id="demo",
            private=["lan"],
            preview_digest=digest2,
            confirmed=True,
            confirmation=good,
            gateway=gateway,
            workspace_root=str(ws.root),
        )
    assert getattr(exc.value, "code", "") == "stale_preview"
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan", "tailscale"]


def test_agent_preview_forwards_lan_networks_alias_and_preserves_public(api_env__visibility_w10_round2_fixes) -> None:
    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import VisibilityPreviewInput
    from local_webpage_access.agent.service import AgentService
    from local_webpage_access.visibility_agent import _instance_target_policy

    client, ws, _token, _gateway, app = api_env__visibility_w10_round2_fixes
    reg = app.state.registry
    config = load_config(ws)

    # set-private 在省略 private 时保留既有私网范围，并保留已有公网授权与绑定
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(
            private=["lan", "tailscale"],
            public=PublicGrant(mode="loopback", protocol="http"),
            lanNetworks=["192.168.1.0/24"],
        ),
        public_binding={
            "mode": "loopback",
            "protocol": "http",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 41000,
        },
    )
    target, binding = _instance_target_policy(
        reg, "demo", private=None, lan_networks=None, preserve_public=True
    )
    assert target.private == ["lan", "tailscale"]
    assert target.lanNetworks == ["192.168.1.0/24"]
    assert target.public is not None
    assert target.public.mode == "loopback"
    assert target.public.listenPort == 41000
    assert binding is not None and binding["listen_port"] == 41000

    target2, binding2 = _instance_target_policy(
        reg,
        "demo",
        private=["lan"],
        lan_networks=["10.0.0.0/8"],
        preserve_public=True,
    )
    assert target2.private == ["lan"]
    assert target2.lanNetworks == ["10.0.0.0/8"]
    assert target2.public is not None and binding2 is not None

    svc = AgentService(
        ws, config, reg, Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES)
    )
    preview = svc.preview_visibility(
        VisibilityPreviewInput(
            action="set-private",
            instanceId="demo",
            private=["lan", "tailscale"],
            lanNetworks=["192.168.1.0/24"],
            alias="demo-alt",
            expectedRevision=2,
        )
    )
    assert preview["ok"] is True and preview["writesPerformed"] is False
    target_policy = preview["preview"]["target_policy"]
    assert target_policy["lanNetworks"] == ["192.168.1.0/24"]
    assert target_policy["private"] == ["lan", "tailscale"]
    assert target_policy["public"]["mode"] == "loopback"
    assert preview["preview"]["alias"] == "demo-alt"


# ---- 独立 Agent 凭据 ----------------------------------------------------------


def test_separate_agent_token_scope_and_mcp_bridge_prefers_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "token-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_w10_round2_fixes(reg, ws)
        mgmt_token = ensure_token(ws)
        agent_token = read_agent_token(ws)
        assert agent_token is not None
        assert agent_token != mgmt_token
        assert agent_token_path(ws).is_file()
        assert ensure_agent_token(ws) == agent_token
        assert read_token(ws) == mgmt_token

        app = create_app(ws, config, reg, token=mgmt_token)
        with TestClient(
            app,
            client=("127.0.0.1", 46000),
            base_url="http://127.0.0.1:17800",
        ) as local:
            # 独立 Agent 凭据可通过 Agent 通道（Bearer 与 X-LWA-Token）
            r = local.get(
                "/api/agent/v1/capabilities",
                headers={"Authorization": f"Bearer {agent_token}"},
            )
            assert r.status_code == 200, r.text
            r2 = local.get(
                "/api/agent/v1/visibility",
                headers={"X-LWA-Token": agent_token},
            )
            assert r2.status_code == 200, r2.text
            # 管理写接口不接受 Agent 凭据（无同源 Origin → 403）
            denied = local.post(
                "/api/visibility/outlet/preview",
                json={"enabled": True},
                headers={"Authorization": f"Bearer {agent_token}"},
            )
            assert denied.status_code == 403, denied.text
            assert denied.json()["error"]["code"] == "csrf_forbidden"
            # 同一跨源写请求携带管理 token 则被接受
            allowed = local.post(
                "/api/visibility/outlet/preview",
                json={"enabled": True},
                headers={"Authorization": f"Bearer {mgmt_token}"},
            )
            assert allowed.status_code == 200, allowed.text

        with TestClient(
            app,
            client=("10.0.0.5", 46000),
            base_url="http://127.0.0.1:17800",
        ) as remote:
            # 远程请求不能凭 Agent 凭据通过（本机管理范围门禁直接拒绝）
            r = remote.get(
                "/api/visibility",
                headers={"Authorization": f"Bearer {agent_token}"},
            )
            assert r.status_code in (401, 403), r.text
            assert r.json()["error"]["code"] != "ok"

        # MCP bridge 优先使用独立 Agent 凭据
        from local_webpage_access.mcp import client_bridge as bridge_mod

        bridge = bridge_mod.AgentBridge(ws)
        monkeypatch.setattr(
            "local_webpage_access.manager_service.is_running", lambda *a, **k: True
        )
        captured: list[str] = []

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"{}"

        def fake_open(req, timeout=None):
            captured.append(req.get_header("Authorization"))
            return _Resp()

        monkeypatch.setattr(bridge_mod, "urlopen_direct", fake_open)
        result, error = bridge.call_tool("lwa_get_instance", {"instanceId": "demo"})
        assert error is None and result == {}
        assert captured[-1] == f"Bearer {agent_token}"

        # 旧工作区没有 Agent 凭据文件时回退管理 token
        agent_token_path(ws).unlink()
        result, error = bridge.call_tool("lwa_get_instance", {"instanceId": "demo"})
        assert error is None and result == {}
        assert captured[-1] == f"Bearer {mgmt_token}"
    finally:
        reg.close()


# ---- 脱敏强化 -----------------------------------------------------------------


def test_redaction_covers_basic_x_token_url_userinfo_pem_and_resolved_root(
    tmp_path: Path,
) -> None:
    from local_webpage_access.visibility_status import _redact_payload, _redact_text

    root = tmp_path / "secret-root"
    root.mkdir()
    raw = (
        "Authorization: Basic dXNlcjpwYXNz\n"
        "X-LWA-Token: header-secret-value\n"
        "http://alice:supersecret@example.test/path?token=query-secret\n"
        "passphrase=hunter2-pass\n"
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC\n"
        "-----END PRIVATE KEY-----\n"
        f"workspace={root} resolved={root.resolve()}\n"
    )
    cleaned = _redact_text(raw)
    assert "dXNlcjpwYXNz" not in cleaned
    assert "header-secret-value" not in cleaned
    assert "supersecret" not in cleaned
    assert "query-secret" not in cleaned
    assert "hunter2-pass" not in cleaned
    assert "MIIEvQIBADAN" not in cleaned
    # URL userinfo 脱敏但 URL 保留
    assert "http://***:***@example.test/path" in cleaned

    cleaned_root = _redact_text(
        f"raw={root} resolved={root.resolve()}", workspace_root=str(root)
    )
    assert str(root) not in cleaned_root
    assert str(root.resolve()) not in cleaned_root

    payload = _redact_payload(
        {
            "signingKey": "sign-secret",
            "nested": {"note": "Authorization: Bearer bearer-secret"},
            "path": str(root.resolve()),
        },
        workspace_root=str(root),
    )
    dumped = json.dumps(payload, ensure_ascii=False)
    for secret in ("sign-secret", "bearer-secret", "secret-root"):
        assert secret not in dumped, (secret, dumped)


def test_error_channels_redact_sensitive_exception_text() -> None:
    from local_webpage_access.agent.contracts import AgentErrorCode
    from local_webpage_access.agent.http_api import agent_error_payload

    resp = error_response(
        "bad_request",
        "failed Authorization: Bearer topsecret123 at http://u:p@host/x?token=qsecret",
        detail={"note": "password=hunter2"},
    )
    dumped = resp.body.decode("utf-8")
    for secret in ("topsecret123", "qsecret", "hunter2", "u:p"):
        assert secret not in dumped, (secret, dumped)

    payload = agent_error_payload(
        AgentErrorCode.needs_input,
        "Bearer agentsecret999",
        detail={"url": "http://x.y/?access_token=accsecret"},
    )
    dumped_payload = json.dumps(payload, ensure_ascii=False)
    assert "agentsecret999" not in dumped_payload
    assert "accsecret" not in dumped_payload


# ---- Agent access-urls 扩展 ----------------------------------------------------


def test_agent_access_urls_visibility_metadata_and_perspective(tmp_path: Path) -> None:
    from local_webpage_access.agent.auth import M1_LOCAL_OWNER_SCOPES, Principal
    from local_webpage_access.agent.contracts import GetAccessUrlsInput
    from local_webpage_access.agent.service import AgentService

    root = tmp_path / "url-ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_w10_round2_fixes(reg, ws, private=("lan", "tailscale"))
        set_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(
                private=["lan", "tailscale"],
                public=PublicGrant(mode="loopback", protocol="http"),
            ),
            public_binding={
                "mode": "loopback",
                "protocol": "http",
                "address_family": "ipv4",
                "listen_host": "127.0.0.1",
                "listen_port": 41001,
            },
        )
        svc = AgentService(
            ws,
            load_config(ws),
            reg,
            Principal("local-owner", "local_owner", M1_LOCAL_OWNER_SCOPES),
        )
        public_view = svc.get_access_urls(
            GetAccessUrlsInput(instanceId="demo", perspective="public")
        )
        assert public_view.visibility is not None
        assert public_view.visibility["private"] == ["lan", "tailscale"]
        assert public_view.visibility["publicAuthorized"] is True
        assert public_view.visibility["publicMode"] == "loopback"
        assert public_view.visibility["requestedPerspective"] == "public"
        assert all(entry.audience == "public" for entry in public_view.urls)

        tailscale_view = svc.get_access_urls(
            GetAccessUrlsInput(instanceId="demo", perspective="tailscale")
        )
        assert tailscale_view.visibility is not None
        assert tailscale_view.visibility["requestedPerspective"] == "tailscale"
        assert all(entry.audience == "tailscale" for entry in tailscale_view.urls)

        with pytest.raises(Exception):
            GetAccessUrlsInput(instanceId="demo", perspective="bogus")
    finally:
        reg.close()


# ---- init / import / manager API 守卫 ----------------------------------------


def test_init_builtin_with_remote_management_rejected_before_writes(
    tmp_path: Path,
) -> None:
    root = tmp_path / "bad-init"
    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            str(root),
            "--profile",
            "minimal",
            "--static-gateway",
            "builtin",
            "--management-scope",
            "lan",
            "--management-network",
            "192.168.1.0/24",
        ],
    )
    assert res.exit_code == 2, res.output
    assert "Traceback" not in res.output
    assert not (root / "local-web.yml").exists()
    assert "builtin" in res.output


def test_legacy_workspace_import_visibility_rejects_with_migrate_hint(
    tmp_path: Path,
) -> None:
    root = tmp_path / "legacy-import-ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text("staticGateway: builtin\n", encoding="utf-8")
    zip_path = tmp_path / "site.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("index.html", "<h1>legacy</h1>")

    runner = CliRunner()
    res = runner.invoke(
        cli_app,
        [
            "--workspace",
            str(root),
            "import",
            str(zip_path),
            "--visibility",
            "lan",
        ],
    )
    assert res.exit_code != 0
    assert "Traceback" not in res.output
    assert "visibility-migrate-preview" in res.output
    assert not (ws.apps / "site").exists() if hasattr(ws, "apps") else True


def test_manager_import_dir_visibility_and_public_forbidden(
    api_env__visibility_w10_round2_fixes, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, ws, _token, _gateway, _app = api_env__visibility_w10_round2_fixes
    monkeypatch.setattr(
        "local_webpage_access.daemon.try_auto_start_after_import",
        lambda *a, **k: {"action": "skipped"},
    )
    src = tmp_path / "site-src"
    src.mkdir()
    (src / "index.html").write_text("<h1>dir</h1>", encoding="utf-8")

    bad = client.post(
        "/api/import-from-dir",
        json={"sourceDir": str(src), "name": "badpub", "visibility": "public"},
    )
    assert bad.status_code == 403, bad.text
    assert bad.json()["error"]["code"] == "public_forbidden"

    bad2 = client.post(
        "/api/import-from-git",
        json={"url": "https://github.com/example/repo", "visibility": {"public": {"mode": "direct"}}},
    )
    assert bad2.status_code == 403, bad2.text

    ok = client.post(
        "/api/import-from-dir",
        json={"sourceDir": str(src), "name": "dirsite", "visibility": ["lan", "tailscale"]},
    )
    assert ok.status_code == 200, ok.text
    body = ok.json()
    iid = body["instanceId"]
    assert body["visibility"] is not None
    assert "visibilityWarnings" in body
    assert get_instance_state(_app.state.registry, iid)["private_scope"] == ["lan", "tailscale"]


def test_manager_update_endpoints_forward_guard_flags_and_map_codes(
    api_env__visibility_w10_round2_fixes, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access.importer import Importer

    client, ws, _token, _gateway, _app = api_env__visibility_w10_round2_fixes
    calls: list[dict] = []

    def raise_guard(kind: str):
        def _inner(self, *args, **kwargs):
            calls.append({"kind": kind, "args": args, "kwargs": kwargs})
            exc = VisibilityBlockedError("需要维护者确认")
            exc.code = f"{kind}_confirm"  # type: ignore[attr-defined]
            raise exc

        return _inner

    monkeypatch.setattr(Importer, "update_zip", raise_guard("continue_public"))
    res = client.post(
        "/api/instances/demo/update",
        json={
            "zipPath": "x.zip",
            "allowSourceChange": True,
            "confirmContinuePublic": True,
        },
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "continue_public_confirm"
    assert calls[-1]["kwargs"]["allow_source_change"] is True
    assert calls[-1]["kwargs"]["confirm_continue_public"] is True

    monkeypatch.setattr(Importer, "update_from_git", raise_guard("source_change"))
    res = client.post(
        "/api/instances/demo/update-from-git",
        json={
            "url": "https://github.com/example/repo",
            "ref": "main",
            "subdir": "web",
            "allowSourceChange": True,
            "confirmContinuePublic": True,
        },
    )
    assert res.status_code == 409, res.text
    assert res.json()["error"]["code"] == "source_change_confirm"
    assert calls[-1]["kwargs"]["allow_source_change"] is True
    assert calls[-1]["kwargs"]["confirm_continue_public"] is True
    assert calls[-1]["kwargs"]["ref"] == "main"
    assert calls[-1]["kwargs"]["subdir"] == "web"


def test_manager_visibility_routes_strict_bodies_review_preflight_and_errors(
    api_env__visibility_w10_round2_fixes,
) -> None:
    from local_webpage_access.visibility_apply import (
        GatewayApplyError,
        GatewayIsolationError,
    )

    client, ws, _token, gateway, app = api_env__visibility_w10_round2_fixes
    reg = app.state.registry

    # 应用默认值禁止 public 与 mode；未知/大小写/空白变体归类为 400 而非 403 public
    r = client.post("/api/visibility/defaults/preview", json={"public": True})
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "public_forbidden"
    r = client.post("/api/visibility/defaults/preview", json={"private": ["public"]})
    assert r.status_code == 403, r.text
    for bad_scope in ("LAN", " lan ", "vpn", "PUBLIC"):
        r = client.post("/api/visibility/defaults/preview", json={"private": [bad_scope]})
        assert r.status_code == 400, (bad_scope, r.text)
        assert r.json()["error"]["code"] != "public_forbidden"
    r = client.post(
        "/api/visibility/defaults/preview", json={"private": ["lan"], "mode": "direct"}
    )
    assert r.status_code == 400, r.text
    r = client.post("/api/visibility/defaults/preview", json={"private": ["lan"]})
    assert r.status_code == 200, r.text

    # 管理范围严格字段：冲突结构/未知字段/自报会话字段混入未知都拒绝
    r = client.post(
        "/api/visibility/management/preview",
        json={"target": {"scope": "local"}, "scope": "local"},
    )
    assert r.status_code == 400, r.text
    r = client.post(
        "/api/visibility/management/preview",
        json={"target": {"scope": "local", "extra": 1}},
    )
    assert r.status_code == 400, r.text
    r = client.post(
        "/api/visibility/management/preview",
        json={"scope": "local", "sessionSource": "10.0.0.9"},
    )
    assert r.status_code == 200, r.text

    # outlet 允许 operationId 且拒绝未知字段 / 非布尔 enabled
    r = client.post(
        "/api/visibility/outlet/preview",
        json={"enabled": True, "operationId": "op-outlet-1"},
    )
    assert r.status_code == 200, r.text
    r = client.post("/api/visibility/outlet/preview", json={"enabled": "true"})
    assert r.status_code == 400, r.text
    r = client.post("/api/visibility/outlet/preview", json={"enabled": True, "x": 1})
    assert r.status_code == 400, r.text

    # complete-review API
    r = client.post("/api/visibility/instances/demo/complete-review", json={})
    assert r.status_code == 400, r.text
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET operation_stage = 'review_required' WHERE instance_id = 'demo'"
        )
    r = client.post(
        "/api/visibility/instances/demo/complete-review",
        json={"reviewedBy": "alice", "note": "checked"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert get_instance_state(reg, "demo")["operation_stage"] == "stable"

    # preflight: protocol/mode 严格，direct+https 明确 fail
    r = client.post(
        "/api/visibility/preflight",
        json={"instanceId": "demo", "protocol": "https", "mode": "direct"},
    )
    assert r.status_code == 200, r.text
    checks = {c["name"]: c for c in r.json()["checks"]}
    assert checks["encryption"]["status"] == "fail"
    r = client.post(
        "/api/visibility/preflight",
        json={"instanceId": "demo", "protocol": "bogus", "mode": "direct"},
    )
    assert r.status_code == 400, r.text
    r = client.post(
        "/api/visibility/preflight",
        json={"instanceId": "demo", "mode": "loopback", "extra": 1},
    )
    assert r.status_code == 400, r.text

    # 错误分类映射
    assert visibility_error_status(GatewayIsolationError("x", stage="isolation")) == 409
    assert visibility_error_status(GatewayApplyError("x", stage="apply")) == 500
    assert visibility_error_code(GatewayApplyError("x", stage="apply")) == "gateway_apply_error"
    gateway.recover_error = GatewayApplyError("boom", stage="recover")
    r = client.post("/api/visibility/recover", json={"confirmed": True})
    assert r.status_code == 500, r.text
    assert r.json()["error"]["code"] == "gateway_apply_error"

    # 热刷新：保留 app.state.config 对象引用，同时更新 visibility 与 gateway_tls
    original = app.state.config
    from local_webpage_access.config import tls_enabled
    from local_webpage_access.config_edit import save_workspace_visibility

    fresh = load_config(ws)
    policy = fresh.visibility.model_copy(deep=True)
    policy.applicationDefault.private = ["tailscale"]
    save_workspace_visibility(ws, policy)
    refresh_visibility_runtime_state(app, ws)
    assert app.state.config is original
    assert app.state.config.visibility.applicationDefault.private == ["tailscale"]
    assert app.state.gateway_tls == tls_enabled(load_config(ws))


def test_old_workspace_release_and_recover_return_old_workspace_not_500(
    tmp_path: Path,
) -> None:
    root = tmp_path / "legacy-release-ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text("staticGateway: builtin\nmanagerPort: 17800\n", encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        config = load_config(ws)
        token = ensure_token(ws)
        app = create_app(ws, config, reg, token=token)
        gateway = FakeGateway__visibility_w10_round2_fixes()
        import local_webpage_access.manager_visibility_routes as routes_mod

        original = routes_mod._api_gateway
        routes_mod._api_gateway = lambda _ws, _cfg: gateway
        try:
            with TestClient(
                app,
                client=("127.0.0.1", 47000),
                base_url="http://127.0.0.1:17800",
                headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
            ) as client:
                r = client.post(
                    "/api/visibility/reservations/release",
                    json={
                        "port": 41000,
                        "confirmed": True,
                        "confirmedBy": "alice",
                        "reason": "cleanup",
                        "activeConnections": 0,
                        "backendClear": True,
                        "externalMapping": "confirmed_removed",
                    },
                )
                assert r.status_code == 409, r.text
                assert r.json()["error"]["code"] == "old_workspace"
                r = client.post("/api/visibility/recover", json={"confirmed": True})
                assert r.status_code == 409, r.text
                assert r.json()["error"]["code"] == "old_workspace"
                assert "visibility-migrate-preview" in r.json()["error"]["message"]
        finally:
            routes_mod._api_gateway = original
    finally:
        reg.close()


# ---- AgentWorker 错误映射 / 来源身份 / 部署结果 -------------------------------


def test_agent_worker_visibility_error_mapping_and_source_identity() -> None:
    from local_webpage_access.agent.contracts import GitSource
    from local_webpage_access.agent.operations import AgentWorker
    from local_webpage_access.visibility_policy import VisibilityConflictError

    finished: list[dict] = []

    class DummyWorker:
        config = SimpleNamespace(agent=SimpleNamespace(allowedSourceRoots=[]))

        def _finish(self, op_id, **kwargs):
            finished.append({"op_id": op_id, **kwargs})

    worker = DummyWorker()
    conflict = VisibilityConflictError("Bearer secret123 conflict")
    AgentWorker._finish_visibility_error(worker, "op-1", conflict)
    assert finished[-1]["status"] == "failed"
    assert finished[-1]["error"]["code"] == "revision_conflict"
    assert "secret123" not in json.dumps(finished[-1], ensure_ascii=False)

    blocked = VisibilityBlockedError("source change requires confirmation")
    blocked.code = "source_change_confirm"  # type: ignore[attr-defined]
    AgentWorker._finish_visibility_error(worker, "op-2", blocked)
    assert finished[-1]["status"] == "needs_input"
    assert finished[-1]["error"]["code"] == "needs_input"
    detail = finished[-1]["error"].get("detail") or {}
    assert detail.get("handoffToMaintainer") is True
    assert detail.get("visibilityCode") == "source_change_confirm"

    # 临时 zip 传输仍用计划中的真实来源身份，而非临时 zip 路径
    plan = SimpleNamespace(
        source=GitSource(
            type="git",
            url="https://github.com/example/repo",
            ref="main",
            subdir="web",
        ),
        sourceDigest="abc123:digest",
    )
    from local_webpage_access.visibility_store import source_identity_for

    identity = AgentWorker._source_identity_for_plan(worker, plan)
    assert identity == source_identity_for(
        "git", repo="https://github.com/example/repo", subdir="web"
    )
    assert len(identity) == 64


def test_agent_worker_deploy_success_result_includes_visibility_snapshot() -> None:
    from local_webpage_access.agent.contracts import AccessUrlEntry, AccessUrlsResult
    from local_webpage_access.agent.operations import AgentWorker

    captured: list[dict] = []

    class RegistryStub:
        def get_instance(self, instance_id):
            return {"status": "running"}

        def get_revision(self, instance_id):
            return 3

    class ServiceStub:
        def get_access_urls(self, req):
            return AccessUrlsResult(
                instanceId=req.instanceId,
                urls=[
                    AccessUrlEntry(
                        url="http://127.0.0.1:21001/",
                        audience="localhost",
                        serverProbe="unknown",
                        clientReachability="unknown",
                        observedAt="2026-12-18T00:00:00Z",
                    )
                ],
                visibility={"model": "visibility-v1", "readOnly": True},
            )

        def get_visibility_snapshot(self, instance_id):
            return {"ok": True, "instanceId": instance_id, "readOnly": True}

    class DummyWorker:
        registry = RegistryStub()

        def _service(self):
            return ServiceStub()

        def _finish(self, op_id, **kwargs):
            captured.append({"op_id": op_id, **kwargs})

    AgentWorker._finish_deploy_success(DummyWorker(), "op-ok", "demo")
    result = captured[-1]["result"]
    assert result["visibility"]["model"] == "visibility-v1"
    assert result["visibility"]["snapshot"]["ok"] is True
    assert result["instanceId"] == "demo"
    assert captured[-1]["status"] == "succeeded"


# ---- manager CLI 入口展示 ------------------------------------------------------


def test_manager_entry_lines_local_scope_no_fake_lan(tmp_path: Path, monkeypatch) -> None:
    from local_webpage_access.cli.manager import _manager_entry_lines

    root = tmp_path / "mgr-ws"
    init_workspace(root, start_manager=False)
    config = load_config(Workspace(root))
    assert config.visibility is not None
    config.visibility.management.scope = "local"
    lines = _manager_entry_lines(config, 17800)
    flat = "\n".join(f"{label}:{url}" for label, url in lines)
    assert "http://127.0.0.1:17800/" in flat
    assert "visibility set lan" in flat
    assert "192.168." not in flat
    assert "0.0.0.0" not in flat


# ---- merged from test_visibility_w10_isolation.py ----


@contextmanager
def _w10_iso_workspace(root):
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    registry = Registry(ws.db_path)
    registry.open()
    try:
        yield ws, registry
    finally:
        registry.close()


def _w10_iso_release(ws, registry):
    from local_webpage_access import visibility_store as _store

    return _store.release_reservation(
        registry,
        workspace=ws,
        port=0,
        alias="album",
        verified_clear=True,
        confirmed_by="maintainer",
        release_reason="cleanup",
        release_evidence={
            "active_connections": 0,
            "backend_clear": True,
            "external_mapping": "confirmed_removed",
        },
    )


def _w10_iso_reserve(registry):
    from local_webpage_access import visibility_store as _store

    _store.reserve_resource(registry, port=0, alias="album", instance_id="demo", reason="retracted")


def _w10_iso_host_owner():
    from local_webpage_access import visibility_store as _store

    conn = _store._host_connect()
    try:
        row = conn.execute(
            "SELECT workspace_id FROM host_visibility_reservations "
            "WHERE alias='album' AND state='reserved'"
        ).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


@pytest.mark.parametrize("replay", [False, True])
def test_release_never_clears_other_workspace(tmp_path, replay):
    with _w10_iso_workspace(tmp_path / "a") as (a, ra), _w10_iso_workspace(tmp_path / "b") as (_, rb):
        if replay:
            _w10_iso_reserve(ra)
            _w10_iso_release(a, ra)
        _w10_iso_reserve(rb)
        if replay:
            assert _w10_iso_release(a, ra)["state"] == "released"
        else:
            with pytest.raises(VisibilityBlockedError):
                _w10_iso_release(a, ra)
        assert _w10_iso_host_owner() == rb.get_or_create_workspace_id()


def test_release_local_failure_keeps_host_reservation(tmp_path):
    with _w10_iso_workspace(tmp_path / "a") as (ws, reg):
        _w10_iso_reserve(reg)
        with reg.txn() as tx:
            tx.execute(
                "CREATE TEMP TRIGGER fail_release BEFORE UPDATE ON visibility_reservations "
                "BEGIN SELECT RAISE(ABORT, 'local failure'); END"
            )
        from local_webpage_access.errors import RegistryError

        with pytest.raises(RegistryError, match="local failure"):
            _w10_iso_release(ws, reg)
        assert _w10_iso_host_owner() == reg.get_or_create_workspace_id()
        with reg.txn() as tx:
            tx.execute("DROP TRIGGER fail_release")
        assert _w10_iso_release(ws, reg)["state"] == "released"
        assert _w10_iso_host_owner() is None


def test_release_blocks_corrupt_manifest(tmp_path):
    with _w10_iso_workspace(tmp_path / "a") as (ws, reg):
        _w10_iso_reserve(reg)
        manifest = ws.root / "static-gateway" / "visibility-routes.json"
        manifest.parent.mkdir(exist_ok=True)
        manifest.write_text("{", encoding="utf-8")
        with pytest.raises(VisibilityBlockedError, match="清单"):
            _w10_iso_release(ws, reg)
        assert _w10_iso_host_owner() == reg.get_or_create_workspace_id()


def test_management_rejects_unscoped_preview(tmp_path):
    with _w10_iso_workspace(tmp_path / "a") as (ws, _):
        current = load_config(ws).visibility.management
        preview = preview_management_change(current, current)
        with pytest.raises(VisibilityPolicyError, match="过期"):
            apply_management_change(ws, current, preview_digest=preview["confirmationDigest"])


@pytest.mark.parametrize("source", ["127.0.0.1%bad", "[127.0.0.1", "[[::1]]", "::1%bad"])
def test_agent_requires_well_formed_loopback(source):
    ctx = ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        request_source=source,
        loopback=True,
    )
    assert not validate_agent_confirmation(ctx)["allowed"]


@pytest.mark.parametrize("kind", ["management", "defaults", "outlet"])
def test_first_workspace_operation_replays_after_id_assignment(tmp_path, kind):
    from local_webpage_access import visibility_store as _store
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        preview_application_default_change,
    )
    from local_webpage_access.visibility_publish import apply_outlet_change, preview_outlet_change

    with _w10_iso_workspace(tmp_path / "a") as (ws, reg):
        if kind == "management":
            target = load_config(ws).visibility.management
            preview = preview_management_change(target, target, workspace=ws)
            fn, args = apply_management_change, (ws, target)
        elif kind == "defaults":
            preview = preview_application_default_change(ws, ["lan"])
            fn, args = apply_application_default_change, (ws, ["lan"])
        else:
            preview = preview_outlet_change(ws, reg, False)
            fn, args = apply_outlet_change, (ws, reg, False)
        kwargs = dict(operation_id="first", preview_digest=preview["confirmationDigest"])
        if kind == "outlet":
            kwargs["gateway"] = object()
        fn(*args, **kwargs)
        assert fn(*args, **kwargs)["idempotent"] is True
        assert len(_store.list_operations(reg)) == 1


# ---- W11 修复回归：公网保留 / 乐观锁 / 旧工作区只读 / API 版本 / 快照字段 ------


def test_w11_private_update_preserves_existing_public_grant(api_env) -> None:
    from local_webpage_access.visibility_store import list_grants

    client, ws, _token, _gateway, app = api_env
    _enable_outlet(client)
    publish = {
        "private": ["lan"],
        "mode": "loopback",
        "listenHost": "127.0.0.1",
        "listenPort": 43110,
    }
    pv = client.post("/api/visibility/instances/demo/preview", json=publish)
    assert pv.status_code == 200, pv.text
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            **publish,
            "previewDigest": pv.json()["preview"]["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert ap.status_code == 200, ap.text
    assert _api_state(ws)["public_mode"] == "loopback"

    # 私网变更（缺省 public/mode）必须保留现有公网绑定，不静默撤回。
    pv = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan", "tailscale"]},
    )
    assert pv.status_code == 200, pv.text
    preview = pv.json()["preview"]
    assert preview["target_policy"]["public"]["mode"] == "loopback"
    assert preview["current_public_binding"]["mode"] == "loopback"
    assert not any(item.get("kind") == "public" for item in preview["removed"])
    assert any(
        item.get("kind") == "private" and item.get("scope") == "tailscale"
        for item in preview["added"]
    )
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "previewDigest": preview["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert ap.status_code == 200, ap.text
    state = _api_state(ws)
    assert state["private_scope"] == ["lan", "tailscale"]
    assert state["public_mode"] == "loopback"
    grants = [
        g
        for g in list_grants(app.state.registry, instance_id="demo")
        if g.get("scope") == "public" and g.get("status") == "active"
    ]
    assert grants and int(grants[0]["listen_port"]) == 43110

    # requested 结构的缺省 public 同样保留。
    pv = client.post(
        "/api/visibility/instances/demo/preview",
        json={"requested": {"private": ["lan"]}},
    )
    assert pv.status_code == 200, pv.text
    preview = pv.json()["preview"]
    assert preview["target_policy"]["public"]["mode"] == "loopback"
    assert not any(item.get("kind") == "public" for item in preview["removed"])


def test_w12_cli_private_edit_preserves_public_same_instance_as_api(
    api_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """BUG-1421：同一实例上 CLI 局部 --private 与管理 API 都保留既有公网绑定；
    整组私网预设才是整组替换。"""
    client, ws, _token, gateway, fastapi_app = api_env
    monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
    runner = CliRunner()
    base = ["--workspace", str(ws.root), "access"]
    _enable_outlet(client)
    publish = {
        "private": ["lan"],
        "mode": "loopback",
        "listenHost": "127.0.0.1",
        "listenPort": 43121,
    }
    pv = client.post("/api/visibility/instances/demo/preview", json=publish)
    assert pv.status_code == 200, pv.text
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            **publish,
            "previewDigest": pv.json()["preview"]["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert ap.status_code == 200, ap.text
    assert _api_state(ws)["public_mode"] == "loopback"

    # CLI 局部私网编辑（不传 preset/public）：保留公开绑定。
    res = runner.invoke(
        app,
        [*base, "set", "demo", "--private", "tailscale", "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    cli_preview = json.loads(res.stdout)["preview"]
    assert cli_preview["target_policy"]["public"]["mode"] == "loopback"
    assert not any(item.get("kind") == "public" for item in cli_preview["removed"])
    res = runner.invoke(
        app,
        [
            *base,
            "set",
            "demo",
            "--private",
            "tailscale",
            "--preview-digest",
            cli_preview["confirmation_digest"],
            "--confirm",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    state = _api_state(ws)
    assert state["private_scope"] == ["tailscale"]
    assert state["public_mode"] == "loopback"
    grants = [
        g
        for g in list_grants(fastapi_app.state.registry, instance_id="demo")
        if g.get("scope") == "public" and g.get("status") == "active"
    ]
    assert grants and int(grants[0]["listen_port"]) == 43121

    # 管理 API 在同一实例上做同类私网编辑，公网绑定与端口一致保留。
    pv = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan"]},
    )
    assert pv.status_code == 200, pv.text
    preview = pv.json()["preview"]
    assert preview["target_policy"]["public"]["mode"] == "loopback"
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan"],
            "previewDigest": preview["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert ap.status_code == 200, ap.text
    state = _api_state(ws)
    assert state["private_scope"] == ["lan"]
    assert state["public_mode"] == "loopback"
    grants = [
        g
        for g in list_grants(fastapi_app.state.registry, instance_id="demo")
        if g.get("scope") == "public" and g.get("status") == "active"
    ]
    assert grants and int(grants[0]["listen_port"]) == 43121

    # 整组预设 local：明确整组替换，预览列出撤回公网并要求确认。
    res = runner.invoke(app, [*base, "set", "demo", "local", "--preview", "--json"])
    assert res.exit_code == 0, res.output
    local_preview = json.loads(res.stdout)["preview"]
    assert local_preview["requires_confirmation"] is True
    assert any(item.get("kind") == "public" for item in local_preview["removed"])
    res = runner.invoke(
        app,
        [
            *base,
            "set",
            "demo",
            "local",
            "--preview-digest",
            local_preview["confirmation_digest"],
            "--confirm",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    state = _api_state(ws)
    assert state["private_scope"] == []
    assert state["public_mode"] is None


def test_bug1347_management_preview_checks_target_tls(api_env) -> None:
    client, ws, *_ = api_env
    before = ws.config_path.read_bytes()
    preview = client.post(
        "/api/visibility/management/preview",
        json={"target": {"scope": "lan", "networks": ["192.168.1.0/24"]}},
    ).json()["preview"]
    assert preview["blocked"] and preview["blockedReasons"]
    transport = preview["managementTransport"]
    assert transport["requiresHttps"] and not transport["ready"]
    assert transport["port"] == load_config(ws).managerTlsPort
    assert "rootCertPath" not in transport
    assert ws.config_path.read_bytes() == before


def test_w11_workspace_revision_optimistic_lock_and_api_contract(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env
    res = client.get("/api/visibility")
    assert res.status_code == 200, res.text
    assert res.headers.get("X-LWA-API-Version") == "1"
    snap = res.json()
    rev = snap["workspaceRevision"]
    assert isinstance(rev, int) and rev >= 1
    assert snap["revision"] == rev and snap["visibilityRevision"] == rev
    assert snap["localRecoveryUrl"].startswith("http://127.0.0.1:")
    assert snap["localRecoveryAvailable"] is True and snap["localRecoveryHint"]
    transport = snap["managementTransport"]
    assert isinstance(transport, dict) and "requiresHttps" in transport
    demo = snap["instances"]["demo"]
    assert isinstance(demo["lanNetworks"], list)
    assert isinstance(demo["availableAliases"], list)
    assert "noRouteReason" in demo
    assert demo["policyRevision"] >= 1

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["apiVersion"] == "1"
    assert health.headers.get("X-LWA-API-Version") == "1"

    previews = (
        ("/api/visibility/defaults/preview", {"private": ["lan"]}),
        ("/api/visibility/management/preview", {"target": {"scope": "local", "networks": []}}),
        ("/api/visibility/outlet/preview", {"enabled": True}),
    )
    for path, payload in previews:
        ok = client.post(path, json={**payload, "expectedRevision": rev})
        assert ok.status_code == 200, (path, ok.text)
        stale = client.post(path, json={**payload, "expectedRevision": rev + 1})
        assert stale.status_code == 409, (path, stale.text)
        assert stale.json()["error"]["code"] == "stale_preview"

    bad = client.post(
        "/api/visibility/defaults/preview",
        json={"private": ["lan"], "expectedRevision": True},
    )
    assert bad.status_code == 400
    r = client.post(
        "/api/visibility/outlet/preview",
        json={"enabled": True, "expectedRevision": 0},
    )
    assert r.status_code == 400

    pv = client.post(
        "/api/visibility/defaults/preview",
        json={"private": ["lan", "tailscale"], "expectedRevision": rev},
    )
    assert pv.status_code == 200, pv.text
    digest = pv.json()["preview"]["confirmationDigest"]
    body = {
        "private": ["lan", "tailscale"],
        "previewDigest": digest,
        "expectedRevision": rev,
        "operationId": "op-w11-rev",
    }
    first = client.post("/api/visibility/defaults/apply", json=body)
    assert first.status_code == 200, first.text
    rev2 = client.get("/api/visibility").json()["workspaceRevision"]
    assert rev2 != rev
    replay = client.post("/api/visibility/defaults/apply", json=body)
    assert replay.status_code == 200 and replay.json().get("idempotent") is True

    stale_preview = client.post(
        "/api/visibility/defaults/preview",
        json={"private": ["lan"], "expectedRevision": rev},
    )
    assert stale_preview.status_code == 409
    fresh = client.post(
        "/api/visibility/defaults/preview",
        json={"private": ["lan"], "expectedRevision": rev2},
    )
    assert fresh.status_code == 200
    fresh_digest = fresh.json()["preview"]["confirmationDigest"]
    stale_apply = client.post(
        "/api/visibility/defaults/apply",
        json={
            "private": ["lan"],
            "previewDigest": fresh_digest,
            "expectedRevision": rev,
            "operationId": "op-w11-rev-stale",
        },
    )
    assert stale_apply.status_code == 409
    assert stale_apply.json()["error"]["code"] == "stale_preview"
    assert ws.config_path.exists()


def test_w11_legacy_readonly_gets_and_unified_old_workspace_errors(tmp_path: Path) -> None:
    import sqlite3

    from local_webpage_access.manager_visibility_routes import (
        visibility_error_code,
        visibility_error_status,
    )
    from local_webpage_access.visibility_policy import (
        VisibilityBlockedError,
        VisibilityPolicyError,
    )

    assert visibility_error_status(VisibilityPolicyError("旧工作区尚未启用可见范围新模型")) == 409
    assert visibility_error_code(VisibilityPolicyError("旧工作区尚未启用可见范围新模型")) == "old_workspace"
    assert visibility_error_status(VisibilityBlockedError("工作区未启用可见范围新模型")) == 409
    assert visibility_error_code(VisibilityBlockedError("工作区未启用可见范围新模型")) == "old_workspace"
    assert visibility_error_status(sqlite3.OperationalError("no such table: visibility_grants")) == 409
    assert visibility_error_code(sqlite3.OperationalError("no such table: visibility_grants")) == "old_workspace"

    root = tmp_path / "legacy-w11-ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text("staticGateway: builtin\nmanagerPort: 17800\n", encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(
            InstanceManifest(
                id="demo",
                name="Demo",
                version="1",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(hostPort=21001),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        )
        config = load_config(ws)
        token = ensure_token(ws)
        app = create_app(ws, config, reg, token=token)
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
            headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
        ) as client:
            snap = client.get("/api/visibility")
            assert snap.status_code == 200, snap.text
            assert snap.json()["model"] == "legacy"
            doctor = client.get("/api/visibility/doctor")
            assert doctor.status_code == 200, doctor.text
            outlet = client.get("/api/visibility/outlet")
            assert outlet.status_code == 200, outlet.text
            assert outlet.json()["legacy"] is True
            assert outlet.json()["enabled"] is False
            inst = client.get("/api/visibility/instances/demo")
            assert inst.status_code == 200, inst.text
            assert inst.json()["managed"] is False

            for path, payload in (
                ("/api/visibility/instances/demo/preview", {"private": ["lan"]}),
                (
                    "/api/visibility/instances/demo/apply",
                    {"private": ["lan"], "previewDigest": "x", "confirmed": True},
                ),
                ("/api/visibility/defaults/preview", {"private": ["lan"]}),
                ("/api/visibility/defaults/preview", {"private": ["lan"], "expectedRevision": 99}),
                ("/api/visibility/defaults/apply", {"private": ["lan"], "previewDigest": "x"}),
                ("/api/visibility/management/preview", {"target": {"scope": "local", "networks": []}}),
                (
                    "/api/visibility/management/apply",
                    {"target": {"scope": "local", "networks": []}, "previewDigest": "x", "confirmed": True},
                ),
                ("/api/visibility/outlet/preview", {"enabled": True}),
                ("/api/visibility/outlet/preview", {"enabled": True, "expectedRevision": 99}),
                ("/api/visibility/outlet/apply", {"enabled": True, "previewDigest": "x"}),
                ("/api/visibility/instances/demo/revoke", {"preview": True, "expectedRevision": 99}),
                ("/api/visibility/instances/demo/complete-review", {"reviewedBy": "alice"}),
                ("/api/visibility/reservations/release", {"port": 41000, "confirmed": True}),
                ("/api/visibility/preflight", {"instanceId": "demo"}),
            ):
                r = client.post(path, json=payload)
                assert r.status_code == 409, (path, r.status_code, r.text)
                assert r.json()["error"]["code"] == "old_workspace", (path, r.text)
            # 参数校验优先于旧工作区判断，仍返回 400。
            bad = client.post("/api/visibility/instances/demo/preview", json={"unknownField": 1})
            assert bad.status_code == 400
            assert client.get("/api/health").json()["apiVersion"] == "1"
    finally:
        reg.close()


def test_w11_readonly_get_catches_operational_error(api_env, monkeypatch) -> None:
    import sqlite3

    import local_webpage_access.visibility_status as status_mod
    from local_webpage_access.manager_api import create_app

    client, ws, token, _gateway, app = api_env
    # 复用现有 workspace/registry 创建一个新 app，并让快照采集抛出缺少旧表错误。
    monkeypatch.setattr(
        status_mod,
        "collect_visibility_snapshot",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            sqlite3.OperationalError("no such table: visibility_grants")
        ),
    )
    broken = create_app(ws, load_config(ws), app.state.registry, token=token)
    with TestClient(
        broken,
        client=("127.0.0.1", 45678),
        base_url="http://127.0.0.1:17800",
        headers={
            "Origin": "http://127.0.0.1:17800",
            "Authorization": f"Bearer {token}",
        },
    ) as c:
        for path in ("/api/visibility", "/api/visibility/doctor", "/api/visibility/outlet"):
            r = c.get(path)
            assert r.status_code == 409, (path, r.status_code, r.text)
            assert r.json()["error"]["code"] == "old_workspace"


def test_management_change_rollback_failure_does_not_claim_rolled_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from local_webpage_access import config_edit

    root = tmp_path / "ws-rollback-fail"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    _enable_management_tls(ws)
    config = load_config(ws)
    target = ManagementPolicy(scope="lan", networks=["192.168.1.0/24"])
    preview = preview_management_change(
        config.visibility.management,
        target,
        workspace=ws,
        session_source="127.0.0.1",
        session_kind="local",
    )
    real_save = config_edit.save_workspace_visibility
    calls = {"count": 0}

    def flaky_save(workspace, policy, *, expected_digest=None):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("disk full while restoring old management policy")
        return real_save(workspace, policy, expected_digest=expected_digest)

    monkeypatch.setattr(config_edit, "save_workspace_visibility", flaky_save)
    with pytest.raises(VisibilityPolicyError) as exc_info:
        apply_management_change(
            ws,
            target,
            preview_digest=preview["confirmationDigest"],
            confirmed=True,
            verify_entry=lambda entry: "new entry unreachable",
        )
    message = str(exc_info.value)
    assert "已回滚原管理范围" not in message
    assert "回滚未完全确认" in message
    assert "恢复原配置失败" in message
    assert getattr(exc_info.value, "code", "") == "management_rollback_unconfirmed"
    # 回滚写盘失败：配置停留在已写入的目标范围，错误文案必须如实提示。
    assert load_config(ws).visibility.management.scope == "lan"


# ---- W10-C03～C07：初始化、接口参数、错误分类与边界语义 --------------------


def test_w10_management_init_and_preview_share_tls_prechecks(tmp_path: Path) -> None:
    root = tmp_path / "remote-without-tls"
    with pytest.raises(ValueError, match="远程管理初始化前置条件"):
        init_workspace(
            root,
            start_manager=False,
            management_scope="lan",
            management_networks=["192.168.1.0/24"],
        )
    assert not root.exists()

    local_root = tmp_path / "local"
    init_workspace(local_root, start_manager=False)
    ws = Workspace(local_root)
    # 新装默认 gatewayTls=internal；此处显式关闭以覆盖“未启用内部 HTTPS”的阻断提示。
    import re as _re

    ws.config_path.write_text(
        _re.sub(
            r"(?m)^gatewayTls:\s*\S+",
            "gatewayTls: off",
            ws.config_path.read_text(encoding="utf-8"),
            count=1,
        ),
        encoding="utf-8",
    )
    cfg = load_config(ws)
    preview = preview_management_change(
        cfg.visibility.management,
        {"scope": "lan", "networks": ["192.168.1.0/24"]},
        workspace=ws,
        config=cfg,
    )
    assert preview["blocked"] is True
    assert any("gatewayTls=internal" in reason for reason in preview["blockedReasons"])
    assert any("CA" in reason for reason in preview["blockedReasons"])
    assert preview["managementTransport"]["ready"] is False
    # local 是始终保留的回环恢复通道，不应被列成已撤回的远程入口。
    assert preview["removedEntries"] == []
    assert preview["addedEntries"] == ["lan"]
    assert preview["localRecoveryRetained"] is True

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["--workspace", str(local_root), "manager", "visibility", "set", "lan", "--network", "192.168.1.0/24", "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    cli_preview = json.loads(res.stdout)["preview"]
    assert cli_preview["blocked"] is True
    assert cli_preview["confirmationDigest"] == preview["confirmationDigest"]

    res = runner.invoke(
        app,
        ["init", "-w", str(tmp_path / "bad-case"), "--management-scope", "LAN", "--no-install-caddy", "--no-install-docker"],
    )
    assert res.exit_code == 2
    assert "仅支持 local / lan / tailscale" in res.output
    assert not (tmp_path / "bad-case").exists()


def test_w10_cli_revision_alias_and_lan_network_only(cli_env) -> None:
    runner, base, ws, _gateway = cli_env
    manifest = InstanceManifest(
        id="demo",
        name="Demo",
        version="1",
        kind=Kind.STATIC,
        runtime=Runtime.SHARED_STATIC,
        servingMode=ServingMode.SHARED_STATIC,
        resourceProfile=ResourceProfile.TINY,
        static=StaticConfig(hostPort=21001, routeMode="name", routeHost="demo"),
        desiredState=DesiredState.STOPPED,
        status=Status.STOPPED,
    )
    manifest.save(ws.app_manifest_path("demo"))
    reg = Registry(ws.db_path)
    reg.open()
    try:
        reg.upsert_from_manifest(manifest)
    finally:
        reg.close()

    revision = int(_state(ws)["policy_revision"])
    target = [
        *base,
        "set",
        "demo",
        "--lan-network",
        "192.168.1.0/24",
        "--expected-revision",
        str(revision),
        "--alias",
        "demo",
    ]
    res, payload = _run_json(runner, [*target, "--preview", "--json"])
    assert res.exit_code == 0, res.output
    preview = payload["preview"]
    assert preview["target_policy"]["private"] == ["lan"]
    assert preview["target_lan_networks"] == ["192.168.1.0/24"]
    assert any(item["kind"] == "lan_network" for item in preview["added"])

    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "--lan-network", "10.0.0.0/24", "--expected-revision", str(revision + 1), "--preview", "--json"],
    )
    assert res.exit_code == 1
    assert payload["error"]["code"] == "stale_preview"

    res, payload = _run_json(
        runner,
        [*target, "--preview-digest", preview["confirmation_digest"], "--json"],
    )
    assert res.exit_code == 0, res.output
    updated = _state(ws)
    assert updated["lan_networks"] == ["192.168.1.0/24"]
    assert updated["private_scope"] == ["lan"]

    res, payload = _run_json(
        runner,
        [*base, "revoke", "demo", "--expected-revision", str(updated["policy_revision"] + 1), "--alias", "demo", "--preview", "--json"],
    )
    assert res.exit_code == 1
    assert payload["error"]["code"] == "stale_preview"
    res, payload = _run_json(
        runner,
        [*base, "revoke", "demo", "--expected-revision", str(updated["policy_revision"]), "--alias", "demo", "--preview", "--json"],
    )
    assert res.exit_code == 0, res.output
    revoke_preview = payload["preview"]
    res, payload = _run_json(
        runner,
        [*base, "revoke", "demo", "--expected-revision", str(updated["policy_revision"]), "--alias", "demo", "--preview-digest", revoke_preview["confirmation_digest"], "--json"],
    )
    assert res.exit_code == 0, res.output
    assert payload["changed"] is False


def test_w10_missing_instance_has_consistent_not_found(cli_env) -> None:
    runner, base, _ws, _gateway = cli_env
    res, payload = _run_json(runner, [*base, "show", "missing", "--json"])
    assert res.exit_code == 1
    assert payload["error"]["code"] == "not_found"
    res, payload = _run_json(runner, [*base, "set", "missing", "local", "--preview", "--json"])
    assert res.exit_code == 1
    assert payload["error"]["code"] == "not_found"


def test_w10_missing_instance_api_has_consistent_not_found(api_env) -> None:
    client, _ws, _token, _gateway, _app = api_env
    for path, body in (
        ("/api/visibility/instances/missing/preview", {"private": []}),
        ("/api/visibility/instances/missing/revoke", {"preview": True}),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 404, (path, response.text)
        assert response.json()["error"]["code"] == "not_found"


def test_w10_policy_default_redaction_and_shrinking_boundaries(api_env, tmp_path: Path) -> None:
    from local_webpage_access.redaction import redact_text
    from local_webpage_access.visibility_service import preview_instance_policy

    with pytest.raises(ValueError, match="private=tailscale/local"):
        InstanceVisibilityPolicy(private=["tailscale"], lanNetworks=["192.168.1.0/24"])
    with pytest.raises(ValueError, match="区分大小写"):
        ManagementPolicy(scope="LAN")  # type: ignore[arg-type]

    secrets = (
        "sk-abcdef0123456789",
        "ghp_abcdef0123456789",
        "AKIAABCDEFGHIJKLMNOP",
        "eyJabcdefgh.eyJabcdefgh.abcdefghijk",
        "tskey-abcdef0123456789",
    )
    redacted = redact_text(" ".join(secrets))
    assert all(secret not in redacted for secret in secrets)

    client, ws, _token, _gateway, _app = api_env
    top = client.post("/api/visibility/instances/demo/preview", json={"public": False})
    nested = client.post(
        "/api/visibility/instances/demo/preview",
        json={"requested": {"public": False}},
    )
    assert top.status_code == nested.status_code == 200
    assert top.json()["preview"]["target_policy"] == nested.json()["preview"]["target_policy"]
    assert top.json()["preview"]["removed"] == nested.json()["preview"]["removed"]

    # 无参数 defaults 预览表示保持现状，只有显式 private: [] 才请求清空。
    set_default = client.post("/api/visibility/defaults/preview", json={"private": ["lan"]})
    assert set_default.status_code == 200
    digest = set_default.json()["preview"]["confirmationDigest"]
    applied = client.post(
        "/api/visibility/defaults/apply",
        json={"private": ["lan"], "previewDigest": digest},
    )
    assert applied.status_code == 200, applied.text
    unchanged = client.post("/api/visibility/defaults/preview", json={})
    assert unchanged.status_code == 200
    assert unchanged.json()["preview"]["target"]["private"] == ["lan"]
    assert unchanged.json()["preview"]["changed"] is False

    # 停止实例的后端不可用时仍允许安全缩小范围；新增入口才要求可用目标。
    ws2, reg = _workspace_reg(tmp_path)
    try:
        path = ws2.app_manifest_path("demo")
        broken = InstanceManifest(
            id="demo",
            name="Demo",
            version="1",
            kind=Kind.STATIC,
            runtime=Runtime.SHARED_STATIC,
            servingMode=ServingMode.SHARED_STATIC,
            resourceProfile=ResourceProfile.TINY,
            static=StaticConfig(hostPort=None),
            desiredState=DesiredState.STOPPED,
            status=Status.STOPPED,
        )
        broken.save(path)
        cfg = load_config(ws2)
        gateway = FakeVisibilityGateway()
        shrink = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=[]),
            config=cfg,
            gateway=gateway,
        )
        assert shrink["blocked"] is False
        assert any(item["kind"] == "private" for item in shrink["removed"])
        expand = preview_instance_policy(
            reg,
            "demo",
            InstanceVisibilityPolicy(private=["lan", "tailscale"]),
            config=cfg,
            gateway=gateway,
        )
        assert expand["blocked"] is True
        assert any("hostPort" in reason for reason in expand["blocked_reasons"])
    finally:
        reg.close()


def test_w10_agent_validation_issues_are_redacted() -> None:
    from local_webpage_access.agent.contracts import json_safe_issues

    secret = "sk-abcdef0123456789"
    issues = json_safe_issues(
        [
            {
                "msg": f"invalid token {secret} at /Users/alice/project",
                "input": {"password": secret},
                "ctx": {"error": ValueError(f"bad {secret}")},
            }
        ]
    )
    serialized = json.dumps(issues)
    assert secret not in serialized
    assert "/Users/alice" not in serialized


# ---- P04：逐实例 HTTP 分享策略（API / CLI 缺省保留、显式替换/清空、非法拒绝） ----


def test_p04_http_share_api_preserves_on_omit_replaces_and_clears(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env

    def preview_apply(body: dict) -> dict:
        pv = client.post("/api/visibility/instances/demo/preview", json=body)
        assert pv.status_code == 200, pv.text + str(body)
        preview = pv.json()["preview"]
        ap = client.post(
            "/api/visibility/instances/demo/apply",
            json={
                **body,
                "previewDigest": preview["confirmation_digest"],
                "confirmed": True,
            },
        )
        assert ap.status_code == 200, ap.text + str(body)
        return preview

    # 建立双私网授权，默认无 HTTP 分享
    preview = preview_apply({"private": ["lan", "tailscale"]})
    assert preview["target_policy"]["httpShareScopes"] == []
    assert _api_state(ws)["http_share_scopes"] == []
    # 显式开启 LAN 分享：需确认，预览给出新增项
    preview = preview_apply(
        {"private": ["lan", "tailscale"], "httpShareScopes": ["lan"]}
    )
    assert preview["requires_confirmation"] is True
    assert preview["target_policy"]["httpShareScopes"] == ["lan"]
    assert _api_state(ws)["http_share_scopes"] == ["lan"]
    # 省略字段做无关/私网变更：保留合法分享交集
    preview = preview_apply({"private": ["lan", "tailscale"], "lanNetworks": ["192.168.1.0/24"]})
    assert preview["target_policy"]["httpShareScopes"] == ["lan"]
    assert _api_state(ws)["http_share_scopes"] == ["lan"]
    # 缩窄私网授权但省略分享：保留交集（tailscale 无分享、lan 仍在）
    preview = preview_apply({"private": ["tailscale"]})
    assert preview["target_policy"]["httpShareScopes"] == []
    assert _api_state(ws)["http_share_scopes"] == []
    preview_apply({"private": ["lan", "tailscale"], "httpShareScopes": ["lan", "tailscale"]})
    assert _api_state(ws)["http_share_scopes"] == ["lan", "tailscale"]
    # 显式替换为 tailscale
    preview_apply({"private": ["lan", "tailscale"], "httpShareScopes": ["tailscale"]})
    assert _api_state(ws)["http_share_scopes"] == ["tailscale"]
    # 显式空数组清空
    preview_apply({"private": ["lan", "tailscale"], "httpShareScopes": []})
    assert _api_state(ws)["http_share_scopes"] == []
    # 非法：null / 未知 / 越权 / 重复 / 冲突字段
    for bad_body in (
        {"private": ["lan"], "httpShareScopes": None},
        {"private": ["lan"], "httpShareScopes": ["unknown"]},
        {"private": ["lan"], "httpShareScopes": ["tailscale"]},
        {"private": ["lan"], "httpShareScopes": ["lan", "lan"]},
        {
            "private": ["lan"],
            "httpShareScopes": ["lan"],
            "http_share_scopes": [],
        },
    ):
        res = client.post("/api/visibility/instances/demo/preview", json=bad_body)
        assert res.status_code == 400, (bad_body, res.status_code, res.text)
    # alias 字段 http_share_scopes 在同一请求中生效与冲突拒绝
    pv = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan"], "http_share_scopes": ["lan"]},
    )
    assert pv.status_code == 200, pv.text
    assert pv.json()["preview"]["target_policy"]["httpShareScopes"] == ["lan"]
    # 预览阶段不写入
    assert _api_state(ws)["http_share_scopes"] == []


def test_p04_cli_access_http_share_preview_confirm_and_none(cli_env) -> None:
    runner, base, ws, _gateway = cli_env
    res, payload = _run_json(
        runner, [*base, "set", "demo", "--http-share", "lan", "--preview", "--json"]
    )
    assert res.exit_code == 0, res.output
    assert payload["preview"]["target_policy"]["httpShareScopes"] == ["lan"]
    assert _state(ws)["http_share_scopes"] == []
    digest = payload["preview"]["confirmationDigest"]
    res, payload = _run_json(
        runner,
        [
            *base,
            "set",
            "demo",
            "--http-share",
            "lan",
            "--preview-digest",
            digest,
            "--confirm",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert _state(ws)["http_share_scopes"] == ["lan"]
    # 非法未授权范围拒绝且不写入
    res, payload = _run_json(
        runner,
        [*base, "set", "demo", "--http-share", "tailscale", "--preview", "--json"],
    )
    assert res.exit_code == 1
    assert payload and payload.get("ok") is False
    assert _state(ws)["http_share_scopes"] == ["lan"]
    # 显式 none 清空
    res, payload = _run_json(
        runner, [*base, "set", "demo", "--http-share", "none", "--preview", "--json"]
    )
    assert res.exit_code == 0, res.output
    digest = payload["preview"]["confirmationDigest"]
    res, payload = _run_json(
        runner,
        [
            *base,
            "set",
            "demo",
            "--http-share",
            "none",
            "--preview-digest",
            digest,
            "--confirm",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert _state(ws)["http_share_scopes"] == []


# ---- P07：管理页数据契约、CLI 展示、Agent 透传与诊断接口 ----


def test_p07_api_snapshot_share_contract_and_diagnostics_endpoints(api_env) -> None:
    client, ws, _token, _gateway, _app = api_env

    def preview_apply(body: dict) -> dict:
        pv = client.post("/api/visibility/instances/demo/preview", json=body)
        assert pv.status_code == 200, pv.text + str(body)
        preview = pv.json()["preview"]
        ap = client.post(
            "/api/visibility/instances/demo/apply",
            json={
                **body,
                "previewDigest": preview["confirmation_digest"],
                "confirmed": True,
            },
        )
        assert ap.status_code == 200, ap.text + str(body)
        return preview

    preview_apply({"private": ["lan", "tailscale"], "httpShareScopes": ["lan"]})

    snap_res = client.get("/api/visibility")
    assert snap_res.status_code == 200, snap_res.text
    snap = snap_res.json()
    share_cap = snap.get("httpShare") or {}
    assert isinstance(share_cap.get("internalHttpsEnabled"), bool)
    assert "sharePort" in share_cap
    assert "available" in share_cap and isinstance(share_cap.get("reasons"), list)
    demo = snap["instances"]["demo"]
    assert demo["authorized"]["httpShareScopes"] == ["lan"]
    assert demo["httpShare"]["authorizedScopes"] == ["lan"]
    entries = demo["httpShare"]["entries"]
    assert entries and any(
        entry.get("scope") == "lan" and entry.get("expected") is True
        for entry in entries
    )
    # 旧字段/候选列表仍只承担 HTTPS 主入口，不把 HTTP 分享挤到首位或伪装成主地址。
    assert not any(
        str(item.get("kind") or "").startswith("http-share")
        for item in demo.get("recommendedUrls") or []
    )
    detail = client.get("/api/visibility/instances/demo").json()
    assert detail["authorized"]["httpShareScopes"] == ["lan"]
    assert detail["httpShare"]["entries"] == entries

    # 列表接口携带已核实的 HTTP 分享摘要，供列表行徽章/按钮与详情共用。
    rows = client.get("/api/instances").json()["instances"]
    demo_row = next(row for row in rows if row["id"] == "demo")
    assert demo_row["visibilityHttpShare"]["authorizedScopes"] == ["lan"]
    assert demo_row["visibilityHttpShare"]["entries"] == entries
    # visibility_private_urls/旧字段不因 HTTP 分享而出现明文地址。
    for url in (demo_row.get("visibilityPrivateUrls") or {}).values():
        assert not str(url).startswith("http://192.168.")
        assert not str(url).startswith("http://100.64.")

    # P07.03 端口池实际容量/冲突原因（探测模式）与只读迁移预览。
    pool_res = client.get("/api/port-pool?probe=1")
    assert pool_res.status_code == 200, pool_res.text
    pool = pool_res.json()["portPool"]
    assert pool["probeEnabled"] is True
    assert isinstance(pool["bindable"], int)
    assert isinstance(pool["conflicts"], list)
    for key in ("bookedFree", "occupancy", "capacity", "registryPorts", "reservedPorts"):
        assert key in pool
    assert "registered" not in str(pool.get("conflicts"))

    before_cfg = ws.config_path.read_bytes()
    mig_res = client.get("/api/visibility/port-migration")
    assert mig_res.status_code == 200, mig_res.text
    mig = mig_res.json()
    assert "links" in mig and "digest" in mig and "model" in mig
    alias_res = client.get("/api/port-migration/preview")
    assert alias_res.status_code == 200
    assert alias_res.json()["digest"] == mig["digest"]
    assert ws.config_path.read_bytes() == before_cfg


def test_p07_cli_show_distinguishes_primary_https_and_http_share(cli_env, monkeypatch) -> None:
    import local_webpage_access.visibility_status as status_mod

    runner, base, ws, _gateway = cli_env
    snapshot = {
        "ok": True,
        "model": "visibility-v1",
        "readOnly": True,
        "workspaceRevision": 7,
        "migrationRecovery": None,
        "gateway": {
            "expectedGateway": "caddy",
            "actualGateway": "caddy",
            "allowedGateway": "caddy",
            "blocked": False,
            "restricted": False,
            "running": True,
            "state": "recovering",
            "reasons": [],
            "steps": [],
            "recovery": {
                "failureCategory": "process_exit",
                "recoveryAttempts": 2,
                "recoveryNextRetryAt": "2026-12-28T10:00:30+08:00",
                "recoverySteps": ["检查 caddy 日志后刷新状态"],
            },
        },
        "httpShare": {
            "status": "risk",
            "detail": "存在待核实 HTTP 分享",
            "hint": "在私网设置中关闭或恢复",
            "reasons": ["存在未授权的 HTTP 分享路由"],
        },
        "outlet": {"enabled": False, "dependencies": []},
        "instances": {
            "demo": {
                "instanceId": "demo",
                "statusLabel": "已生效",
                "reason": "",
                "recommendedUrls": [
                    {"kind": "private-lan", "url": "https://192.168.1.10:17843/demo/"},
                    {"kind": "http-share-lan", "url": "http://192.168.1.10:17880/demo/"},
                ],
                "httpShare": {
                    "status": "unverified",
                    "entries": [
                        {
                            "scope": "tailscale",
                            "expected": True,
                            "verified": False,
                            "risk": "探针未通过",
                        }
                    ],
                },
            }
        },
    }
    monkeypatch.setattr(status_mod, "collect_visibility_snapshot", lambda *a, **k: snapshot)
    res = runner.invoke(app, [*base, "show", "demo"])
    assert res.exit_code == 0, res.output
    out = res.output
    assert "HTTPS 主地址 lan" in out and "https://192.168.1.10:17843/demo/" in out
    assert "HTTP 分享 lan（明文，额外入口）" in out and "http://192.168.1.10:17880/demo/" in out
    assert "HTTP 分享状态：unverified" in out
    assert "HTTP 分享风险（tailscale）：探针未通过" in out

    res_ws = runner.invoke(app, [*base, "show"])
    assert res_ws.exit_code == 0, res_ws.output
    ws_out = res_ws.output
    assert "网关状态：recovering" in ws_out
    assert "类别=process_exit" in ws_out
    assert "下次重试=2026-12-28T10:00:30+08:00" in ws_out
    assert "HTTP 分享：risk" in ws_out
    assert "存在未授权的 HTTP 分享路由" in ws_out


def test_p07_agent_set_private_preserves_and_updates_http_share(api_env) -> None:
    from local_webpage_access.visibility_agent import (
        ConfirmationContext,
        agent_visibility_apply,
        agent_visibility_preview,
    )

    client, ws, _token, gateway, app = api_env
    config = load_config(ws)
    registry = app.state.registry

    step = client.post(
        "/api/visibility/instances/demo/preview",
        json={"private": ["lan", "tailscale"], "httpShareScopes": ["lan"]},
    )
    assert step.status_code == 200, step.text
    preview = step.json()["preview"]
    applied = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            "private": ["lan", "tailscale"],
            "httpShareScopes": ["lan"],
            "previewDigest": preview["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert applied.status_code == 200, applied.text

    # 省略分享字段：保留既有分享
    omit = agent_visibility_preview(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert omit["preview"]["target_policy"]["httpShareScopes"] == ["lan"]
    # 显式设置/清空完整替换，且与既有授权求交集
    set_ts = agent_visibility_preview(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        http_share_scopes=["tailscale"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert set_ts["preview"]["target_policy"]["httpShareScopes"] == ["tailscale"]
    clear = agent_visibility_preview(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        http_share_scopes=[],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert clear["preview"]["target_policy"]["httpShareScopes"] == []

    # 可信本机维护者确认写入后，Agent 快照与旧字段均可读回分享授权。
    good = ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        loopback=True,
        request_source="127.0.0.1",
    )
    lan_preview = agent_visibility_preview(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        http_share_scopes=["lan"],
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert lan_preview["preview"]["target_policy"]["httpShareScopes"] == ["lan"]
    applied_agent = agent_visibility_apply(
        ws,
        config,
        registry,
        action="set-private",
        instance_id="demo",
        private=["lan", "tailscale"],
        http_share_scopes=["lan"],
        preview_digest=lan_preview["preview"]["confirmation_digest"],
        confirmed=True,
        confirmation=good,
        gateway=gateway,
        workspace_root=str(ws.root),
    )
    assert applied_agent["instance_id"] == "demo"
    state = _api_state(ws)
    assert state["http_share_scopes"] == ["lan"]
    snap = client.get("/api/visibility").json()
    assert snap["instances"]["demo"]["authorized"]["httpShareScopes"] == ["lan"]


def test_a05_share_only_change_changed_revision_and_same_target_no_reload(api_env) -> None:
    """A05：仅分享变化也须确认且修订各推进一次；相同健康目标不重载网关。"""
    client, ws, _token, gateway, _app = api_env

    def preview_apply(body: dict) -> tuple[dict, dict]:
        pv = client.post("/api/visibility/instances/demo/preview", json=body)
        assert pv.status_code == 200, pv.text
        preview = pv.json()["preview"]
        ap = client.post(
            "/api/visibility/instances/demo/apply",
            json={
                **body,
                "previewDigest": preview["confirmation_digest"],
                "confirmed": True,
            },
        )
        assert ap.status_code == 200, ap.text
        return preview, ap.json()

    base = {"private": ["lan", "tailscale"], "lanNetworks": ["192.168.1.0/24"]}
    preview_apply(base)
    before = _api_state(ws)
    assert before is not None
    applied0 = len(gateway.applied)

    # 新增分享：仅分享变化，仍需确认，策略/路由修订各推进一次并调用一次网关。
    enabled_body = {**base, "httpShareScopes": ["lan"]}
    preview, applied = preview_apply(enabled_body)
    assert preview["changed"] is True
    assert preview["requires_confirmation"] is True
    assert preview["http_share_added"] == ["lan"]
    assert preview["http_share_removed"] == []
    assert applied["changed"] is True
    after_enable = _api_state(ws)
    assert after_enable is not None
    assert int(after_enable["policy_revision"]) == int(before["policy_revision"]) + 1
    assert int(after_enable["route_version"]) == int(before["route_version"]) + 1
    assert len(gateway.applied) == applied0 + 1

    # 相同且健康目标：changed=false、不要求确认、不重复调用网关、修订不动。
    pv = client.post("/api/visibility/instances/demo/preview", json=enabled_body)
    assert pv.status_code == 200, pv.text
    same_preview = pv.json()["preview"]
    assert same_preview["changed"] is False
    assert same_preview["requires_confirmation"] is False
    ap = client.post(
        "/api/visibility/instances/demo/apply",
        json={
            **enabled_body,
            "previewDigest": same_preview["confirmation_digest"],
            "confirmed": True,
        },
    )
    assert ap.status_code == 200, ap.text
    same_result = ap.json()
    assert same_result["changed"] is False
    assert same_result["gateway"] is None
    assert len(gateway.applied) == applied0 + 1
    after_same = _api_state(ws)
    assert after_same is not None
    assert int(after_same["policy_revision"]) == int(after_enable["policy_revision"])
    assert int(after_same["route_version"]) == int(after_enable["route_version"])

    # 移除分享：再次 changed=true、要求确认、各修订推进一次且调用一次网关。
    removed_body = {**base, "httpShareScopes": []}
    preview, applied = preview_apply(removed_body)
    assert preview["changed"] is True
    assert preview["requires_confirmation"] is True
    assert preview["http_share_added"] == []
    assert preview["http_share_removed"] == ["lan"]
    assert applied["changed"] is True
    after_remove = _api_state(ws)
    assert after_remove is not None
    assert int(after_remove["policy_revision"]) == int(after_enable["policy_revision"]) + 1
    assert int(after_remove["route_version"]) == int(after_enable["route_version"]) + 1
    assert len(gateway.applied) == applied0 + 2

    # 重复相同移除目标：无变化、不调用网关。
    pv = client.post("/api/visibility/instances/demo/preview", json=removed_body)
    assert pv.status_code == 200, pv.text
    repeat_preview = pv.json()["preview"]
    assert repeat_preview["changed"] is False
    assert repeat_preview["requires_confirmation"] is False
    assert len(gateway.applied) == applied0 + 2


@pytest.mark.parametrize("kind, expected", [
    ("reset", 200), ("wrapped_reset", 503), ("invalid", 200), ("apply", 500),
])
def test_chk681_runtime_read_failure_contract(api_env, monkeypatch, kind, expected):
    """只允许可确定的临时传输故障触发重试。"""
    from local_webpage_access import visibility_routes, visibility_status
    from local_webpage_access.visibility_apply import GatewayApplyError

    client, ws, *_ = api_env
    visibility_routes.write_route_manifest(ws, visibility_routes.compile_route_plan("ws", []))

    def load():
        if kind == "reset":
            raise ConnectionResetError("reset")
        raise ValueError("invalid config")

    def probes(*args, **kwargs):
        if kind == "wrapped_reset":
            raise GatewayApplyError("read failed") from ConnectionResetError("reset")
        if kind == "apply":
            raise GatewayApplyError("apply failed")
        return {"runtime_loader": load, "gateway_running": True, "listener_checker": lambda _: True}

    monkeypatch.setattr(visibility_status, "build_visibility_probes", probes)
    response = client.get("/api/visibility")
    assert response.status_code == expected
    if expected == 200:
        runtime = response.json()["runtime"]
        assert runtime["status"] == "unknown"
        assert runtime["retryable"] is (kind == "reset")
    else:
        assert response.json()["error"]["code"] == (
            "gateway_read_unavailable" if expected == 503 else "gateway_apply_error"
        )
