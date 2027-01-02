"""W07：公网出口、逐实例 direct/loopback 发布、撤回与切换测试。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from local_webpage_access.config import load_config, new_workspace_config_text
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
    VisibilityBlockedError,
    VisibilityPolicyError,
)
from local_webpage_access.visibility_publish import (
    apply_outlet_change,
    apply_publish,
    loopback_connection_guide,
    outlet_capability,
    outlet_status,
    preflight_public_checks,
    preview_outlet_change,
    preview_publish,
    preview_revoke_public,
    revoke_public_instance,
    switch_public_mode,
)
from local_webpage_access.visibility_service import VisibilityServiceCode
from local_webpage_access.visibility_store import (
    ensure_instance_identity,
    get_instance_state,
    list_grants,
    reserved_ports,
)

# ---- merged imports ----
import json
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from typing import Any
import typer
from fastapi.testclient import TestClient
from typer.testing import CliRunner
from local_webpage_access import access as access_mod
from local_webpage_access import visibility_apply as apply_mod
from local_webpage_access import visibility_gateway_adapter as adapter_mod
from local_webpage_access import visibility_publish as publish_mod
from local_webpage_access.cli import app as cli_app
from local_webpage_access.cli import access as access_cli
from local_webpage_access.config import Config
from local_webpage_access.config import PortPool
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.lan_network import _netmask_prefix
from local_webpage_access.lan_network import _prefix_network
from local_webpage_access.manager_api import create_app
from local_webpage_access.manager_api import ensure_token
from local_webpage_access.manager_visibility_routes import _error_response
from local_webpage_access.manager_visibility_routes import visibility_error_status
from local_webpage_access.tailscale_network import _runtime_markers
from local_webpage_access.visibility_apply import GatewayApplyError
from local_webpage_access.visibility_apply import _default_probe
from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway
from local_webpage_access.visibility_policy import ManagementPolicy
from local_webpage_access.visibility_policy import OutletPolicy
from local_webpage_access.visibility_policy import WorkspaceVisibilityPolicy
from local_webpage_access.visibility_routes import RouteConflictError
from local_webpage_access.visibility_routes import compile_route_plan
from local_webpage_access.visibility_routes import compile_workspace_routes_from_state
from local_webpage_access.visibility_routes import render_plan_config
from local_webpage_access.visibility_routes import render_public_routes
from local_webpage_access.visibility_routes import validate_route_plan
from local_webpage_access.visibility_service import publish_public_visibility
from local_webpage_access.visibility_sources import tailscale_path_evidence
from local_webpage_access.visibility_store import list_operations
import sqlite3
from local_webpage_access import access_workflow
from local_webpage_access import visibility_routes as routes_mod
from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
from local_webpage_access.visibility_policy import PublicGrant
from local_webpage_access.visibility_routes import RoutePlan
from local_webpage_access.visibility_service import preview_instance_policy
from local_webpage_access.visibility_sources import candidate_network



class FakeGateway:
    def __init__(self, *, fail: bool = False, verify_ok: bool = True) -> None:
        self.fail = fail
        self.verify_ok = verify_ok
        self.applied: list[dict] = []
        self.verified: list[dict] = []
        self.rolled_back: list[dict] = []
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.applied.append(plan)
        if self.fail:
            raise RuntimeError("gateway reload failed")
        return {"applied": True, "operation_id": plan["operation_id"]}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        with self._lock:
            self.verified.append({"plan": plan, "result": result})
        return {"ok": self.verify_ok}

    def rollback_visibility(self, plan: dict) -> None:
        with self._lock:
            self.rolled_back.append(plan)


def _seed(registry: Registry, iid: str, *, private: list[str] | None = None) -> None:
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
    registry.upsert_from_manifest(manifest)
    ensure_instance_identity(registry, iid, default_private=list(private or ["lan"]))


@pytest.fixture()
def env(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed(reg, "demo")
    _seed(reg, "blog", private=["lan", "tailscale"])
    yield ws, reg, FakeGateway()
    reg.close()


def test_outlet_default_off_requires_capability_and_activates_empty(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    status = outlet_status(reg, config)
    assert status["enabled"] is False
    assert status["dependencies"] == []
    assert status["publicListening"] is False
    # 未激活出口时申请公开被阻止
    preview = preview_publish(
        ws,
        reg,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=41000,
        config=config,
        gateway=gateway,
    )
    assert preview["blocked"] is True
    assert any("出口未激活" in reason for reason in preview["blocked_reasons"])
    with pytest.raises(VisibilityBlockedError, match="出口未激活"):
        apply_publish(
            ws,
            reg,
            "demo",
            mode="direct",
            listen_host="203.0.113.10",
            listen_port=41000,
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=config,
        )
    # 缺少自身网关能力时激活被阻止
    blocked_open = preview_outlet_change(ws, reg, True, config=config)
    assert blocked_open["blocked"] is False  # FakeGateway 提供自身能力即可，无需代理
    assert blocked_open["capability"]["proxyIndependent"] is True
    preview_out = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    result = apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=preview_out["confirmationDigest"],
        config=config,
        gateway=gateway,
    )
    assert result["enabled"] is True and result["dependencies"] == []
    saved = load_config(ws)
    assert saved.visibility.outlet.enabled is True
    status2 = outlet_status(reg, saved)
    assert status2["publicListening"] is False and status2["empty"] is True
    # 无 Caddy 的 builtin 配置无法启用出口
    from local_webpage_access.config import Config

    builtin = Config(staticGateway="builtin", visibility=load_config(ws).visibility)
    cap = outlet_capability(builtin, caddy_bin=False)
    assert cap["ready"] is False


def test_preview_and_publish_direct_requires_mode_listen_confirmation(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    with pytest.raises(VisibilityPolicyError, match="显式选择"):
        preview_publish(
            ws, reg, "demo", mode=None, listen_host="203.0.113.10", listen_port=41000,
            config=config, gateway=gateway,
        )
    # direct 必须非回环地址；loopback 必须回环地址
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="direct", listen_host="127.0.0.1", listen_port=41000,
            config=config, gateway=gateway,
        )
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="203.0.113.10", listen_port=41000,
            config=config, gateway=gateway,
        )
    # 禁用端口 80 被阻止
    blocked_port = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=80,
        config=config, gateway=gateway,
    )
    assert blocked_port["blocked"] is True
    assert any("禁止" in reason for reason in blocked_port["blocked_reasons"])

    preview = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
        config=config, gateway=gateway,
    )
    assert preview["blocked"] is False
    assert preview["requires_confirmation"] is True
    assert preview["mode"] == "direct" and preview["protocol"] == "http"
    assert preview["public_binding"] == {
        "address_family": "ipv4",
        "listen_host": "203.0.113.10",
        "listen_port": 41000,
    }
    assert any("直接对外" in warning for warning in preview["warnings"])
    assert preview["all_checks_passed"] is False  # 未核实项目绝不算通过
    digest = preview["confirmation_digest"]
    # 缺确认/缺摘要/旧摘要均不写入
    with pytest.raises(VisibilityBlockedError) as exc:
        apply_publish(
            ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
            preview_digest=digest, confirmed=False, gateway=gateway, config=config,
        )
    assert getattr(exc.value, "code", None) == VisibilityServiceCode.CONFIRMATION_REQUIRED
    with pytest.raises(VisibilityBlockedError, match="预览"):
        apply_publish(
            ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
            preview_digest=None, confirmed=True, gateway=gateway, config=config,
        )
    with pytest.raises(VisibilityBlockedError):
        apply_publish(
            ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
            preview_digest="stale", confirmed=True, gateway=gateway, config=config,
        )
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert len(gateway.applied) == 0

    result = apply_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
        preview_digest=digest, confirmed=True, gateway=gateway, config=config,
        operation_id="op-pub-demo",
    )
    assert result["verified"] is True
    assert result["mode"] == "direct" and result["listen_port"] == 41000
    assert result["outlet_enabled"] is True
    state = get_instance_state(reg, "demo")
    assert state["public_mode"] == "direct"
    assert state["private_scope"] == ["lan"]
    assert reserved_ports(reg) >= {41000}


def test_loopback_mode_works_without_proxy_and_guide(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    preview = preview_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
        config=config, gateway=gateway,
    )
    assert preview["blocked"] is False
    assert preview["mode"] == "loopback"
    assert preview["loopback_guide"]["origin"] == "http://127.0.0.1:42000"
    assert preview["loopback_guide"]["proxyRequired"] is False
    assert preview["loopback_guide"]["detectProxy"] is False
    assert preview["loopback_guide"]["externalConfigModified"] is False
    result = apply_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
        preview_digest=preview["confirmation_digest"], confirmed=True, gateway=gateway,
        config=config,
    )
    assert result["verified"] is True
    assert "不是互联网链接" in result["warning"]
    assert result["loopback_guide"]["examples"]["caddy"] == "reverse_proxy http://127.0.0.1:42000"
    with pytest.raises(VisibilityPolicyError):
        loopback_connection_guide(ws, "203.0.113.10", 42000)


def test_revoke_single_instance_keeps_private_and_other_instance(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    for iid, host, port in (("demo", "203.0.113.10", 41000), ("blog", "127.0.0.1", 42000)):
        mode = "direct" if iid == "demo" else "loopback"
        preview = preview_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            config=config, gateway=gateway,
        )
        apply_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            preview_digest=preview["confirmation_digest"], confirmed=True,
            gateway=gateway, config=config,
        )
    # 仅撤回 demo 的公网，保留 LAN 私网与 blog
    revoke_preview = preview_revoke_public(reg, "demo", config=config, gateway=gateway)
    assert revoke_preview["requires_confirmation"] is True
    with pytest.raises(VisibilityBlockedError):
        revoke_public_instance(
            reg, "demo", preview_digest=revoke_preview["confirmation_digest"], confirmed=False,
            gateway=gateway, config=config,
        )
    revoke_args = dict(
        preview_digest=revoke_preview["confirmation_digest"], confirmed=True,
        gateway=gateway, config=config, operation_id="revoke-demo",
    )
    result = revoke_public_instance(reg, "demo", **revoke_args)
    replay = revoke_public_instance(reg, "demo", **revoke_args)
    assert replay["idempotent"] and replay["oldBindingRetained"]
    assert replay["policy_revision"] == result["policy_revision"]
    assert result["verified"] is True and result["public"] is False
    assert result["private"] == ["lan"]
    assert result["oldBindingRetained"] is True
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    assert get_instance_state(reg, "blog")["public_mode"] == "loopback"
    blog_grants = [g for g in list_grants(reg, instance_id="blog") if g["scope"] == "public"]
    assert len(blog_grants) == 1 and blog_grants[0]["status"] == "active"
    # 旧端口保留，阻止新实例复用
    assert 41000 in reserved_ports(reg)


def test_switch_mode_and_failure_keeps_old_state(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    p1 = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
        config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.10", listen_port=41000,
        preview_digest=p1["confirmation_digest"], confirmed=True, gateway=gateway, config=config,
    )
    # 切换预览必须显式新方式并重新确认
    p2 = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
        config=config, gateway=gateway,
    )
    assert p2["requires_confirmation"] is True
    assert p2["removed"] and p2["added"]
    with pytest.raises(VisibilityBlockedError):
        switch_public_mode(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
            preview_digest=p2["confirmation_digest"], confirmed=False, gateway=gateway, config=config,
        )
    assert get_instance_state(reg, "demo")["public_mode"] == "direct"
    # 先撤旧、再启新：撤旧失败时旧公网入口已持久化撤回并保持关闭（不复活旧端口）
    failing = FakeGateway(fail=True)
    with pytest.raises(VisibilityBlockedError, match="网关应用失败"):
        switch_public_mode(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
            preview_digest=p2["confirmation_digest"], confirmed=True, gateway=failing, config=config,
        )
    state = get_instance_state(reg, "demo")
    # W07-1：撤旧失败后旧授权保留为 revoking/public_mode 仍可见，供出口依赖与撤回重试发现。
    assert state["public_mode"] == "direct"
    assert state["policy_revision"] == 2  # 未提交新策略修订
    public_grants = [g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"]
    assert public_grants and public_grants[0]["status"] == "revoking"
    assert 41000 in reserved_ports(reg)
    assert 42000 not in reserved_ports(reg)
    # B06：先完成人工受保护恢复，再允许新预览；不得直接绕过 block_reuse。
    recovered = apply_mod.read_apply_state_strict(ws) or {}
    recovered.update({"status": "verified", "stage": "verified", "block_reuse": False, "error": None})
    apply_mod._write_state(ws, recovered)
    p3 = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42001,
        config=config, gateway=gateway,
    )
    assert p3["blocked"] is False
    result = switch_public_mode(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42001,
        preview_digest=p3["confirmation_digest"], confirmed=True, gateway=gateway, config=config,
    )
    assert result["verified"] is True and result["mode"] == "loopback"
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    assert {41000, 42001} <= reserved_ports(reg)
    assert 42000 not in reserved_ports(reg)


def test_disable_outlet_confirms_revokes_all_and_no_resurrection(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    for iid, host, port in (("demo", "203.0.113.10", 41000), ("blog", "127.0.0.1", 42000)):
        mode = "direct" if iid == "demo" else "loopback"
        p = preview_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            config=config, gateway=gateway,
        )
        apply_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            preview_digest=p["confirmation_digest"], confirmed=True, gateway=gateway, config=config,
        )
    off = preview_outlet_change(ws, reg, False, config=config, gateway=gateway)
    assert off["requiresConfirmation"] is True
    assert {d["instance_id"] for d in off["dependencies"]} == {"demo", "blog"}
    with pytest.raises(VisibilityBlockedError, match="确认"):
        apply_outlet_change(
            ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=False,
            config=config, gateway=gateway,
        )
    assert load_config(ws).visibility.outlet.enabled is True
    result = apply_outlet_change(
        ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=True,
        config=config, gateway=gateway,
    )
    assert result["enabled"] is False and result["revoked"] == ["blog", "demo"]
    assert result["possiblyPublic"] is False
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert get_instance_state(reg, "blog")["public_mode"] is None
    assert load_config(ws).visibility.outlet.enabled is False
    # 重新启用不复活任何公网授权
    config = load_config(ws)
    re_on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=re_on["confirmationDigest"], config=config, gateway=gateway
    )
    assert outlet_status(reg, load_config(ws))["dependencies"] == []
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert get_instance_state(reg, "blog")["public_mode"] is None


def test_disable_outlet_gateway_failure_reports_possibly_public(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    p = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
        config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1", listen_port=42000,
        preview_digest=p["confirmation_digest"], confirmed=True, gateway=gateway, config=config,
    )
    off = preview_outlet_change(ws, reg, False, config=config, gateway=gateway)
    failing = FakeGateway(fail=True)
    result = apply_outlet_change(
        ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=True,
        config=config, gateway=failing,
    )
    assert result["enabled"] is False
    assert result["failed"].keys() == {"demo"}
    assert result["possiblyPublic"] is True
    assert load_config(ws).visibility.outlet.enabled is False
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"


def test_preflight_sensitive_file_fails_and_unknowns_never_pass(env, tmp_path: Path) -> None:
    ws, reg, gateway = env
    app_dir = ws.app_current("demo")
    app_dir.mkdir(parents=True, exist_ok=True)
    (app_dir / "index.html").write_text("<h1>demo</h1>", encoding="utf-8")
    (app_dir / ".env").write_text("SECRET=1", encoding="utf-8")
    checks = preflight_public_checks(ws, "demo", protocol="http", mode="direct")
    by_name = {item["name"]: item for item in checks}
    assert by_name["sensitive_files"]["status"] == "fail"
    assert ".env" in by_name["sensitive_files"]["message"]
    for name in ("app_login", "default_credentials", "upload_limit", "response_headers", "cache"):
        assert by_name[name]["status"] == "unknown"
    assert by_name["encryption"]["status"] == "warn"
    observed = preflight_public_checks(
        ws,
        "demo",
        protocol="https",
        mode="loopback",
        observations={"app_login": {"status": "pass", "message": "ok"}},
    )
    assert {item["name"]: item for item in observed}["app_login"]["status"] == "pass"


# ---- merged from test_visibility_public_modes.py ----

class FakeGateway__visibility_public_modes:
    def __init__(self) -> None:
        self.fail = False
        self.applied: list[dict] = []
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.applied.append(plan)
        if self.fail:
            raise RuntimeError("gateway reload failed")
        return {"applied": True, "operation_id": plan["operation_id"]}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        return {"ok": True}

    def rollback_visibility(self, plan: dict) -> None:
        return None


@pytest.fixture()
def env__visibility_public_modes(tmp_path: Path):
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    for iid, port in (("demo", 21001), ("blog", 21002)):
        reg.upsert_from_manifest(
            InstanceManifest(
                id=iid,
                name=iid.title(),
                version="1",
                kind=Kind.STATIC,
                runtime=Runtime.SHARED_STATIC,
                servingMode=ServingMode.SHARED_STATIC,
                resourceProfile=ResourceProfile.TINY,
                static=StaticConfig(hostPort=port),
                desiredState=DesiredState.STOPPED,
                status=Status.STOPPED,
            )
        )
        ensure_instance_identity(reg, iid, default_private=["lan"])
    gateway = FakeGateway__visibility_public_modes()
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    yield ws, reg, gateway
    reg.close()


def test_direct_mode_uses_non_loopback_protocol_http_without_proxy(env__visibility_public_modes, monkeypatch) -> None:
    ws, reg, gateway = env__visibility_public_modes
    config = load_config(ws)
    # 无代理环境：即使代理变量不可用、网络探测函数被禁止，发布仍只依赖自身网关
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    import urllib.request

    def _forbidden(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("public publish must not probe proxies or external network")

    monkeypatch.setattr(urllib.request, "urlopen", _forbidden)
    preview = preview_publish(
        ws,
        reg,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=41000,
        config=config,
        gateway=gateway,
    )
    assert preview["blocked"] is False, preview["blocked_reasons"]
    assert preview["mode"] == "direct" and preview["protocol"] == "http"
    assert preview["address_family"] == "ipv4"
    assert "loopback_guide" not in preview
    assert any("不保证" in item or "不宣称" in item for item in preview["warnings"])
    assert preview["gateway_capability"]["proxyIndependent"] is True
    result = apply_publish(
        ws,
        reg,
        "demo",
        mode="direct",
        listen_host="203.0.113.10",
        listen_port=41000,
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert result["mode"] == "direct" and result["protocol"] == "http"
    assert result["listen_host"] == "203.0.113.10" and result["listen_port"] == 41000
    assert result["address_family"] == "ipv4"
    assert "loopback_guide" not in result
    assert "不保证" in result["warning"]
    state = get_instance_state(reg, "demo")
    assert state["public_mode"] == "direct"
    # 网关替换参数仅使用显式非回环地址，不隐式增加 IPv6/全网卡
    assert gateway.applied and gateway.applied[-1]["target_binding"]["listen_host"] == "203.0.113.10"
    assert gateway.applied[-1]["target_binding"]["address_family"] == "ipv4"
    # direct 拒绝回环地址与通配地址；loopback 拒绝非回环地址
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="direct", listen_host="127.0.0.1",
            listen_port=41001, config=config, gateway=gateway,
        )
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="direct", listen_host="0.0.0.0",
            listen_port=41001, config=config, gateway=gateway,
        )
    with pytest.raises(ValueError):
        preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="192.168.1.10",
            listen_port=41001, config=config, gateway=gateway,
        )


def test_loopback_mode_guide_is_loopback_only_and_kept_available_without_proxy(env__visibility_public_modes) -> None:
    ws, reg, gateway = env__visibility_public_modes
    config = load_config(ws)
    preview = preview_publish(
        ws,
        reg,
        "blog",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41010,
        config=config,
        gateway=gateway,
    )
    assert preview["blocked"] is False, preview["blocked_reasons"]
    guide = preview["loopback_guide"]
    assert guide["origin"] == "http://127.0.0.1:41010"
    assert guide["detectProxy"] is False and guide["proxyRequired"] is False
    assert guide["externalConfigModified"] is False
    result = apply_publish(
        ws,
        reg,
        "blog",
        mode="loopback",
        listen_host="127.0.0.1",
        listen_port=41010,
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert result["mode"] == "loopback" and result["protocol"] == "http"
    assert result["loopback_guide"]["origin"] == "http://127.0.0.1:41010"
    assert result["loopback_guide"]["detectProxy"] is False
    assert any("绝不自动转为直接对外" in note for note in result["loopback_guide"]["notes"])
    assert "不是互联网链接" in result["warning"]
    assert get_instance_state(reg, "blog")["public_mode"] == "loopback"
    # loopback 仅绑定明确回环地址，且其他实例不受影响
    assert gateway.applied[-1]["target_binding"]["listen_host"] == "127.0.0.1"
    assert get_instance_state(reg, "demo").get("public_mode") is None
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]


def test_switch_both_directions_failure_keeps_old_state_and_retry_succeeds(env__visibility_public_modes) -> None:
    ws, reg, gateway = env__visibility_public_modes
    config = load_config(ws)
    first = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41020, config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41020, preview_digest=first["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    # loopback -> direct；注入网关失败：旧状态保留，不双开，旧端口/新端口保留
    gateway.fail = True
    second = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41021, config=config, gateway=gateway,
    )
    assert second["blocked"] is False, second["blocked_reasons"]
    assert second["requires_confirmation"] is True
    with pytest.raises(Exception):
        apply_publish(
            ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
            listen_port=41021, preview_digest=second["confirmation_digest"],
            confirmed=True, gateway=gateway, config=config,
        )
    state = get_instance_state(reg, "demo")
    # W07-1：撤旧失败后旧公网授权保留 revoking 状态，public_mode 仍为旧值供依赖/重试发现
    assert state["public_mode"] == "loopback"
    # 原生效端口 41020 保留；尚未进入新绑定阶段 41021 未占用
    assert 41020 in reserved_ports(reg)
    assert 41021 not in reserved_ports(reg)
    # B06：先完成人工受保护恢复，再重试 direct（新端口）。
    gateway.fail = False
    recovered = apply_mod.read_apply_state_strict(ws) or {}
    recovered.update({"status": "verified", "stage": "verified", "block_reuse": False, "error": None})
    apply_mod._write_state(ws, recovered)
    third = preview_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41022, config=config, gateway=gateway,
    )
    assert third["blocked"] is False, third["blocked_reasons"]
    result = apply_publish(
        ws, reg, "demo", mode="direct", listen_host="203.0.113.20",
        listen_port=41022, preview_digest=third["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert result["mode"] == "direct"
    assert get_instance_state(reg, "demo")["public_mode"] == "direct"
    # direct -> loopback 再切回
    fourth = preview_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41023, config=config, gateway=gateway,
    )
    assert fourth["requires_confirmation"] is True
    apply_publish(
        ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
        listen_port=41023, preview_digest=fourth["confirmation_digest"],
        confirmed=True, gateway=gateway, config=config,
    )
    assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
    # 明确 mode 缺失时预览被拒绝，禁止无方式自动直开
    with pytest.raises(VisibilityPolicyError):
        preview_publish(
            ws, reg, "demo", mode=None, listen_host="127.0.0.1",
            listen_port=41024, config=config, gateway=gateway,
        )


def test_two_instances_mixed_modes_and_single_revoke_preserve_other(env__visibility_public_modes) -> None:
    from local_webpage_access.visibility_publish import revoke_public_instance

    ws, reg, gateway = env__visibility_public_modes
    config = load_config(ws)
    for iid, mode, host, port in (
        ("demo", "direct", "203.0.113.30", 41030),
        ("blog", "loopback", "127.0.0.1", 41031),
    ):
        preview = preview_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            config=config, gateway=gateway,
        )
        apply_publish(
            ws, reg, iid, mode=mode, listen_host=host, listen_port=port,
            preview_digest=preview["confirmation_digest"], confirmed=True,
            gateway=gateway, config=config,
        )
    rev = preview_publish  # 复用导入避免未使用告警
    from local_webpage_access.visibility_publish import preview_revoke_public

    revoke_preview = preview_revoke_public(reg, "demo", config=config, gateway=gateway)
    revoke_public_instance(
        reg,
        "demo",
        preview_digest=revoke_preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert get_instance_state(reg, "demo").get("public_mode") is None
    assert get_instance_state(reg, "demo")["private_scope"] == ["lan"]
    assert get_instance_state(reg, "blog")["public_mode"] == "loopback"
    assert 41030 in set(reserved_ports(reg))
    assert rev is preview_publish


# ---- merged from test_visibility_round5_bugfixes.py ----

def _seed__visibility_round5_bugfixes(
    reg: Registry,
    ws: Workspace,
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
    manifest.save(ws.app_manifest_path(iid))
    reg.upsert_from_manifest(manifest)
    ensure_instance_identity(
        reg, iid, default_private=list(private) if private is not None else ["lan"]
    )


def _candidate(address: str = "192.168.1.10", prefixlen: int = 24) -> dict[str, Any]:
    network = None
    if prefixlen == 24:
        network = "192.168.1.0/24"
    return {
        "interface": "eth0",
        "address": address,
        "prefixlen": prefixlen,
        "network": network,
        "source": "test",
        "trusted": True,
        "unavailableReason": None,
    }


def _route(
    entry_id: str,
    *,
    scope: str = "private",
    alias: str | None = "demo",
    port: int = 8443,
    listen_host: str = "192.168.1.10",
    protocol: str = "https",
    tls: str = "internal",
    identity: str | None = None,
    **overrides: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "entry_id": entry_id,
        "workspace_id": "ws",
        "scope": scope,
        "access_mode": "lan",
        "address_family": "ipv6" if ":" in listen_host else "ipv4",
        "listen_host": listen_host,
        "listen_port": port,
        "protocol": protocol,
        "tls": tls,
        "tls_names": (listen_host,),
        "upstream_port": 21001,
        "instance_id": entry_id.split(":")[-1],
        "instance_identity": identity or f"id-{entry_id}",
        **overrides,
    }
    if alias is not None:
        entry["aliases"] = (alias,)
    if scope == "private" and "allowed_sources" not in overrides:
        entry["allowed_sources"] = ("192.168.1.0/24",)
    return entry


class _FakeGateway:
    def __init__(self, *, listener_closed: bool = True) -> None:
        self.listener_closed = listener_closed
        self.calls: list[dict[str, Any]] = []
        self.rolled_back: list[dict[str, Any]] = []
        self.sync_calls: list[int] = []
        self.fail = False

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        if self.fail:
            raise RuntimeError("injected gateway failure")
        self.calls.append(dict(plan))
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        self.rolled_back.append(dict(plan))
        return {"ok": True, "verified": True, "rolledBack": True}

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        return self.listener_closed

    def sync_workspace_routes(self) -> dict[str, Any]:
        self.sync_calls.append(1)
        return {"ok": True}


# ---- W06-1 ---------------------------------------------------------------


def test_w06_1_management_local_keeps_app_lan_networks_and_rejects_fake_verify(
    tmp_path: Path,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22100, end=22120),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        private_routes = [r for r in plan.by_scope("private") if r.instance_id == "demo"]
        assert private_routes, plan.warnings
        assert private_routes[0].listen_host == "192.168.1.10"
        assert private_routes[0].allowed_sources == ("192.168.1.0/24",)

        # 目标声明了 LAN 私网但当前清单没有对应私网路由：verify 必须失败而非误报。
        local_only = compile_route_plan(
            "ws",
            [
                {
                    "entry_id": "local:demo",
                    "workspace_id": "ws",
                    "scope": "local",
                    "access_mode": "local",
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "listen_port": 21001,
                    "protocol": "http",
                    "instance_id": "demo",
                    "instance_identity": "id-demo",
                    "serve": "static",
                    "root": str(tmp_path),
                }
            ],
        )
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter._applied = {"op": local_only}
        adapter._apply_errors = {}
        monkeypatch_state = {
            "status": "verified",
            "applied_digest": local_only.digest(),
            "block_reuse": False,
        }
        orig = adapter_mod.read_apply_state
        try:
            adapter_mod.read_apply_state = lambda _ws: dict(monkeypatch_state)
            verdict = adapter.verify_visibility(
                {
                    "operation_id": "op",
                    "instance_id": "demo",
                    "target_policy": {"private": ["lan"]},
                },
                {"ok": True, "targetsVerified": True},
            )
        finally:
            adapter_mod.read_apply_state = orig
        assert verdict["ok"] is False
    finally:
        reg.close()


# ---- W06-2 ---------------------------------------------------------------


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_w06_2_multiple_https_hostless_sites_keep_all_internal_tls_subjects(
    tmp_path: Path,
) -> None:
    entries = [
        _route(
            "private:lan:a:ipv4:192.168.1.10:9443:a",
            alias="a",
            listen_host="192.168.1.10",
            allowed_sources=("192.168.1.0/24",),
        ),
        _route(
            "private:lan:b:ipv4:100.64.0.8:9443:b",
            alias="b",
            listen_host="100.64.0.8",
            allowed_sources=("100.64.0.0/10",),
        ),
    ]
    plan = compile_route_plan("ws", entries)
    text = render_plan_config(plan)
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(text, encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    actual = json.loads(adapted.stdout)
    policies = actual["apps"]["tls"]["automation"]["policies"]
    covered: set[str] = set()
    for policy in policies:
        if any(i.get("module") == "internal" for i in policy.get("issuers") or []):
            covered.update(policy.get("subjects") or [])
    assert {"192.168.1.10", "100.64.0.8"} <= covered
    ok, detail = apply_mod.runtime_config_matches(actual, plan)
    assert ok is True, detail
    # 运行配置缺少前序主体时也必须被核实拒绝。
    broken = json.loads(adapted.stdout)
    broken["apps"]["tls"]["automation"]["policies"] = [
        {
            "subjects": ["100.64.0.8"],
            "issuers": [{"module": "internal"}],
        }
    ]
    ok2, detail2 = apply_mod.runtime_config_matches(broken, plan)
    assert ok2 is False and "TLS internal" in detail2


# ---- W06-3 ---------------------------------------------------------------


def test_w06_3_new_model_sync_skips_reload_when_plan_digest_matches_and_refreshes_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = load_config(ws)
        plan = compile_workspace_routes_from_state(ws, cfg, reg)

        class _Static:
            def __init__(self, workspace: Any, config: Any) -> None:
                self.ws = workspace
                self.config = config

            def detect_backend(self) -> str:
                return "caddy"

            def _admin_alive(self) -> bool:
                return True

        called: list[int] = []
        monkeypatch.setattr(
            "local_webpage_access.static_gateway.StaticGateway", _Static
        )
        monkeypatch.setattr(
            apply_mod,
            "read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        monkeypatch.setattr(
            apply_mod,
            "apply_route_plan",
            lambda _gateway, _plan: called.append(1) or {"ok": True},
        )
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert reloaded is False and error is None and called == []

        # 摘要不一致（状态未核实）时 HTTP 新模型也应触发同步。
        monkeypatch.setattr(apply_mod, "read_apply_state", lambda _ws: {"status": "failed"})
        reloaded2, error2 = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert reloaded2 is True and error2 is None and called == [1]

        # 旧入口 sync_caddy_tls_bind 在新模型（即使 HTTP/无 LAN IP）走同一同步。
        monkeypatch.setattr(
            access_mod,
            "sync_visibility_model_routes",
            lambda *_a, **_k: (True, None),
        )
        assert access_mod.sync_caddy_tls_bind(ws, cfg, None) == (True, None)

        # 网络刷新在无 LAN IP 时也必须调用新模型同步。
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_ip", lambda _cfg: None
        )
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_resolution",
            lambda _cfg: type("R", (), {"reason": "no_lan", "probe_address": None})(),
        )
        report = access_mod.refresh_network_entries(ws, cfg, reg)
        assert report.caddy_reloaded is True
    finally:
        reg.close()


# ---- W06-4 ---------------------------------------------------------------


def test_w06_4_lan_mask_parsing_rejects_zero_and_overwide_masks() -> None:
    assert _prefix_network("192.168.1.10", 0) is None
    assert _prefix_network("192.168.1.10", 33) is None
    assert _prefix_network("192.168.1.10", 24) == "192.168.1.0/24"
    assert _netmask_prefix("0xffffff00") == 24
    assert _netmask_prefix("255.255.255.0") == 24
    assert _netmask_prefix("0x100000000") is None
    assert _netmask_prefix("0x00000000") is None
    assert _netmask_prefix("0xffff00ff") is None


# ---- W06-5 ---------------------------------------------------------------


def test_w06_5_tailscale_user_space_and_container_snapshots_fail_closed() -> None:
    markers = _runtime_markers({"TUN": False})
    assert markers["userSpace"] is True and markers["runtimePath"] == "user_space"
    base = {
        "available": True,
        "state": "Running",
        "ipv4": "100.64.0.8",
        "ipv6": None,
    }
    user_space = tailscale_path_evidence({**base, **markers}, platform="macos")
    assert user_space.allowed is False
    assert user_space.invalid_reason == "user_space_unverified"
    container_markers = _runtime_markers({"TUN": True})
    container_markers["container"] = True
    container_markers["runtimePath"] = "container"
    container = tailscale_path_evidence({**base, **container_markers}, platform="macos")
    assert container.allowed is False
    assert container.invalid_reason == "path_container"


# ---- W06-6 ---------------------------------------------------------------


def test_w06_6_private_port_is_persistent_registered_os_aware_and_respects_forbidden(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22110, end=22120),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        # 模拟操作系统占用除 22113 外的所有池端口；分配器必须跳过占用端口。
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: port != 22113,
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route = [r for r in plan.by_scope("private") if r.instance_id == "demo"][0]
        assert route.listen_port == 22113
        assert reg.port_owner(22113) == "demo"
        assert 22113 in reg.allocated_ports()
        # 持久映射：再次编译（且增删邻实例）端口不漂移，即使 OS 探测此时都忙。
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: True,
        )
        plan2 = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        route2 = [r for r in plan2.by_scope("private") if r.instance_id == "demo"][0]
        assert route2.listen_port == 22113
        # 管理员默认端口即使在池内也不得分配为私网专用端口。
        cfg_admin = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=2015, end=2025),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        monkeypatch.setattr(
            "local_webpage_access.visibility_routes.is_port_in_use",
            lambda port: False,
        )
        plan_admin = compile_workspace_routes_from_state(
            ws, cfg_admin, reg, lan_evidence=[_candidate()]
        )
        admin_route = [r for r in plan_admin.by_scope("private") if r.instance_id == "demo"][0]
        assert admin_route.listen_port != 2019
    finally:
        reg.close()


# ---- W06-7 ---------------------------------------------------------------


def test_w06_7_probes_accept_app_statuses_and_never_follow_redirect_or_proxy() -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/ok")
                self.end_headers()
                return
            if self.path == "/auth":
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        auth = {"url": f"http://127.0.0.1:{port}/auth", "accept_any_status": True}
        assert _default_probe(auth) is True
        assert _default_probe({**auth, "accept_any_status": False}) is False
        assert _default_probe({**auth, "accepted_statuses": [401]}) is True
        redirect = {"url": f"http://127.0.0.1:{port}/redirect", "expected_status": 200}
        assert _default_probe(redirect) is False
        assert _default_probe({**redirect, "accepted_statuses": [302]}) is True
    finally:
        server.shutdown()
        server.server_close()


# ---- W06-8 ---------------------------------------------------------------


def test_w06_8_private_listener_alias_exclusivity_and_identity_scoped_grants(
    tmp_path: Path,
) -> None:
    no_alias_a = _route(
        "private:a",
        alias=None,
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
    )
    plan_two = compile_route_plan("ws", [no_alias_a])
    # 两条无别名私网条目共享同一监听（同 IP/端口）必须被拒绝。
    dup = _route(
        "private:c",
        alias=None,
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    dup = {**dup, "access_mode": "lan"}
    from local_webpage_access.visibility_routes import RoutePlan

    dup_route = RoutePlan.from_dict({"workspace_id": "ws", "routes": [dup]}).routes[0]
    conflict_plan = RoutePlan(
        workspace_id="ws",
        routes=plan_two.routes + (dup_route,),
    )
    with pytest.raises(RouteConflictError):
        validate_route_plan(conflict_plan)
    mixed = _route(
        "private:mixed",
        alias="mixed",
        port=22200,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    mixed_route = RoutePlan.from_dict({"workspace_id": "ws", "routes": [mixed]}).routes[0]
    mixed_plan = RoutePlan(
        workspace_id="ws",
        routes=plan_two.routes + (mixed_route,),
    )
    with pytest.raises(RouteConflictError):
        validate_route_plan(mixed_plan)
    alias_b = _route(
        "private:aliasb",
        alias="b",
        port=22201,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    # 多别名共享同一监听允许合并
    alias_a = _route(
        "private:aliasa",
        alias="a",
        port=22201,
        protocol="http",
        tls="off",
        tls_names=(),
        listen_host="192.168.1.10",
    )
    validate_route_plan(compile_route_plan("ws", [alias_a, alias_b]))

    ws = Workspace(tmp_path / "ws2")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=[])
        workspace_id = reg.get_or_create_workspace_id()
        now = "2026-12-17T00:00:00Z"
        with reg.txn() as tx:
            tx.execute(
                "INSERT INTO visibility_grants(grant_id, workspace_id, instance_id, "
                "instance_identity, scope, public_mode, protocol, address_family, "
                "listen_host, listen_port, status, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "grant-old",
                    workspace_id,
                    "demo",
                    "old-identity",
                    "lan",
                    None,
                    "http",
                    "ipv4",
                    None,
                    None,
                    "active",
                    now,
                    now,
                ),
            )
        cfg = Config(
            staticGateway="caddy",
            gatewayTls="off",
            portPool=PortPool(start=22210, end=22220),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"],
                applicationDefault={"private": []},
            ),
        )
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
        assert [r for r in plan.by_scope("private") if r.instance_id == "demo"] == []
    finally:
        reg.close()

    captured: list[str | None] = []
    orig_apply = access_cli._apply_lan_policy
    try:
        access_cli._apply_lan_policy = lambda value: captured.append(value)  # type: ignore[assignment]
        with pytest.raises(typer.BadParameter):
            access_cli.lan_set("2001:db8::1")
        with pytest.raises(typer.BadParameter):
            access_cli.lan_set("192.168.1.0/24")
        access_cli.lan_set("192.168.1.20")
        assert captured == ["192.168.1.20"]
    finally:
        access_cli._apply_lan_policy = orig_apply


# ---- W07-1 / W07-3 -------------------------------------------------------


def _workspace_with_outlet(tmp_path: Path) -> tuple[Workspace, Registry, Config]:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
    cfg = load_config(ws)
    preview = preview_outlet_change(ws, reg, True, config=cfg, gateway=_FakeGateway())
    apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=preview["confirmationDigest"],
        config=cfg,
        gateway=_FakeGateway(),
    )
    return ws, reg, load_config(ws)


def test_w07_1_and_3_pure_revoke_verify_failure_stays_retryable_and_reserves(
    tmp_path: Path,
) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        gateway = _FakeGateway()
        first = preview_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43000,
            config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43000,
            preview_digest=first["confirmation_digest"], confirmed=True,
            config=cfg, gateway=gateway,
        )
        assert get_instance_state(reg, "demo")["public_mode"] == "loopback"
        assert 43000 in reserved_ports(reg)

        failing = _FakeGateway(listener_closed=False)
        pv = preview_revoke_public(reg, "demo", config=cfg, gateway=failing)
        with pytest.raises(VisibilityBlockedError, match="未能核实关闭"):
            revoke_public_instance(
                reg, "demo",
                preview_digest=pv["confirmation_digest"], confirmed=True,
                config=cfg, gateway=failing,
            )
        state = get_instance_state(reg, "demo")
        assert state["public_mode"] == "loopback"
        grants = [g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"]
        assert grants and grants[0]["status"] == "revoking"
        assert 43000 in reserved_ports(reg)
        reservation = reg._fetchone(
            "SELECT reason, purpose FROM visibility_reservations WHERE port = ?", (43000,)
        )
        assert reservation is not None
        assert "retract" in str(reservation["reason"])
        # 操作状态不得误报 rolled_back
        ops = list_operations(reg, instance_id="demo")
        assert ops
        assert any(
            op["stage"] == "retract_verify_failed" and op["status"] != "rolled_back"
            for op in ops
        )

        # 重试撤回：旧监听核实关闭后清理授权与 public_mode
        ok = _FakeGateway(listener_closed=True)
        retry_pv = preview_revoke_public(reg, "demo", config=cfg, gateway=ok)
        revoke_public_instance(
            reg, "demo",
            preview_digest=retry_pv["confirmation_digest"], confirmed=True,
            config=cfg, gateway=ok,
        )
        assert get_instance_state(reg, "demo")["public_mode"] is None
        assert not [
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public" and g["status"] in ("pending", "active", "revoking")
        ]
    finally:
        reg.close()


def test_w07_3_success_path_checks_withdrawn_listener_still_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _GW:
        def __init__(self) -> None:
            self.ws = Workspace(tmp_path / "gw")
            self.config = Config(
                staticGateway="caddy",
                portPool=PortPool(start=22300, end=22310),
                visibility=WorkspaceVisibilityPolicy(),
            )

        def main_config_path(self) -> Path:
            return self.ws.static_gateway / "Caddyfile"

        def inspect_caddy_owner(self) -> dict[str, Any]:
            return {
                "owner": "lwa_service_user",
                "workspace_match": True,
                "admin_alive": True,
                "pid": None,
            }

    gw = _GW()
    gw.ws.ensure_workspace_dirs()
    old_plan = compile_route_plan(
        "ws",
        [
            _route(
                "private:old",
                alias="old",
                port=22301,
                listen_host="127.0.0.1",
                protocol="http",
                tls="off",
                tls_names=(),
                allowed_sources=("127.0.0.0/8",),
            )
        ],
    )
    new_plan = compile_route_plan("ws", [])
    monkeypatch.setattr(apply_mod, "runtime_config_matches", lambda actual, plan: (True, "ok"))
    first = apply_mod.apply_route_plan(
        gw,
        old_plan,
        validator=lambda p, t: True,
        reloader=lambda: (True, ""),
        runtime_config_loader=lambda: {"apps": {"http": {}}},
        listener_verifier=lambda p: True,
    )
    assert first["ok"] is True
    monkeypatch.setattr(
        apply_mod,
        "_withdrawn_listeners_still_open",
        lambda previous, plan, rollback, **_kw: ["127.0.0.1:22301"] if rollback is plan else [],
    )
    with pytest.raises(GatewayApplyError) as exc:
        apply_mod.apply_route_plan(
            gw,
            new_plan,
            validator=lambda p, t: True,
            reloader=lambda: (True, ""),
            runtime_config_loader=lambda: {"apps": {"http": {}}},
            listener_verifier=lambda p: True,
        )
    assert exc.value.stage == "withdrawn_listener"


# ---- W07-2 ---------------------------------------------------------------


def test_w07_2_outlet_disable_requires_gateway_cleans_empty_and_capability_blocks_publish(
    tmp_path: Path,
) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        # 缺少网关适配器时停用必须先失败且不改写配置（顺序不可反过来）。
        on_cfg = cfg
        pv = preview_outlet_change(ws, reg, False, config=on_cfg, gateway=_FakeGateway())
        with pytest.raises(VisibilityBlockedError, match="缺少网关适配器"):
            apply_outlet_change(
                ws, reg, False,
                preview_digest=pv["confirmationDigest"], confirmed=True,
                config=on_cfg, gateway=None,
            )
        assert load_config(ws).visibility.outlet.enabled is True

        # 空出口停用也要 sync 网关清理 Caddy。
        gw = _FakeGateway()
        pv2 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gw)
        result = apply_outlet_change(
            ws, reg, False,
            preview_digest=pv2["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gw,
        )
        assert result["enabled"] is False and result["gatewaySynced"] is True
        assert gw.sync_calls == [1]
        assert load_config(ws).visibility.outlet.enabled is False

        # 再次停用（无变更）也调网关同步，防止残留监听未被清理。
        gw2 = _FakeGateway()
        pv3 = preview_outlet_change(ws, reg, False, config=load_config(ws), gateway=gw2)
        result3 = apply_outlet_change(
            ws, reg, False,
            preview_digest=pv3["confirmationDigest"], confirmed=True,
            config=load_config(ws), gateway=gw2,
        )
        assert result3["changed"] is False and gw2.sync_calls == [1]

        # builtin 后端不具备公网出口能力，apply_publish 必须在占用端口前拒绝。
        builtin_text = new_workspace_config_text(static_gateway="builtin")
        builtin_text = builtin_text.replace(
            "  outlet:\n    enabled: false", "  outlet:\n    enabled: true"
        )
        ws.config_path.write_text(builtin_text, encoding="utf-8")
        builtin_cfg = load_config(ws)
        assert builtin_cfg.staticGateway == "builtin"
        assert builtin_cfg.visibility.outlet.enabled is True
        with pytest.raises(VisibilityBlockedError, match="不具备公网出口能力"):
            apply_publish(
                ws, reg, "demo",
                mode="loopback", listen_host="127.0.0.1", listen_port=43050,
                preview_digest="ignored", confirmed=True,
                gateway=_FakeGateway(), config=builtin_cfg,
            )
        assert not [
            g for g in list_grants(reg, instance_id="demo")
            if g["scope"] == "public"
        ]
    finally:
        reg.close()


# ---- W07-4 ---------------------------------------------------------------


def test_w07_4_preflight_probes_headers_and_blocks_preview_and_apply(
    tmp_path: Path,
) -> None:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(401)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", host_port=port, private=["lan"])
        ws.app_current("demo").mkdir(parents=True, exist_ok=True)
        ws.app_public("demo").mkdir(parents=True, exist_ok=True)
        checks = preflight_public_checks(ws, "demo", protocol="http", mode="direct")
        by_name = {c["name"]: c for c in checks}
        assert by_name["app_login"]["status"] == "pass"
        assert by_name["response_headers"]["status"] == "pass"
        assert by_name["cache"]["status"] == "pass"
        assert by_name["sensitive_files"]["status"] == "pass"
        assert by_name["proxy_protection"]["status"] == "warn"
        assert by_name["long_connections"]["status"] == "unknown"

        ws.app_current("demo").joinpath(".env").write_text("SECRET=1\n", encoding="utf-8")
        gw = _FakeGateway()
        cfg = load_config(ws)
        on = preview_outlet_change(ws, reg, True, config=cfg, gateway=gw)
        apply_outlet_change(
            ws, reg, True, preview_digest=on["confirmationDigest"], config=cfg, gateway=gw
        )
        cfg = load_config(ws)
        preview = preview_publish(
            ws, reg, "demo",
            mode="loopback", listen_host="127.0.0.1", listen_port=43060,
            config=cfg, gateway=gw,
        )
        assert preview["blocked"] is True
        assert any("sensitive_files" in reason for reason in preview["blocked_reasons"])
        assert any("缓存" in w for w in preview["warnings"])
        assert any("长连接" in w for w in preview["warnings"])
        with pytest.raises(VisibilityBlockedError, match="公开前检查未通过"):
            apply_publish(
                ws, reg, "demo",
                mode="loopback", listen_host="127.0.0.1", listen_port=43060,
                preview_digest=preview["confirmation_digest"], confirmed=True,
                config=cfg, gateway=gw,
            )
        assert get_instance_state(reg, "demo")["public_mode"] is None
    finally:
        reg.close()
        server.shutdown()
        server.server_close()


def test_w07_4_new_model_route_hardening_and_rate_limit() -> None:
    plan = compile_route_plan(
        "ws",
        [
            _route(
                "private:demo",
                alias="demo",
                port=22350,
                listen_host="127.0.0.1",
                protocol="http",
                tls="off",
                tls_names=(),
                allowed_sources=("127.0.0.0/8",),
            )
        ],
    )
    default_cfg = Config(
        staticGateway="caddy",
        visibility=WorkspaceVisibilityPolicy(),
    )
    text = render_plan_config(plan, config=default_cfg)
    assert "request_body {" in text and "max_size" in text
    assert "header {" in text
    assert "X-Content-Type-Options nosniff" in text
    assert "X-Frame-Options SAMEORIGIN" in text
    assert "Referrer-Policy" in text
    assert "rate_limit" not in text

    rl_cfg = Config(
        staticGateway="caddy",
        visibility=WorkspaceVisibilityPolicy(),
    )
    from local_webpage_access.config import StaticRateLimit

    rl_cfg.staticRateLimit = StaticRateLimit(enabled=True, rps=5, burst=10)
    text_rl = render_plan_config(plan, config=rl_cfg, rate_limit_supported=True)
    assert "rate_limit {" in text_rl
    assert "events 10" in text_rl and "window 2s" in text_rl


# ---- W07-5 ---------------------------------------------------------------


def test_w07_5_api_validation_threadpool_and_partial_outlet_failure() -> None:
    assert visibility_error_status(ValueError("public bad")) == 400
    resp = _error_response(ValueError("public parameter invalid"))
    assert resp.status_code == 400


def test_w07_5_api_malformed_body_nested_public_private_string_and_partial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "ws"
    init_workspace(root, start_manager=False)
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
    token = ensure_token(ws)
    gateway = _FakeGateway()
    app = create_app(ws, config, reg, token=token)
    monkeypatch.setattr(adapter_mod, "StaticVisibilityGateway", lambda _ws, _cfg: gateway)
    # create_app 已在 routes 闭包导入函数；_api_gateway 内部再导入适配器，
    # 但这里直接替换 routes 模块的 _api_gateway 更稳妥。
    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    try:
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
            headers={
                "Origin": "http://127.0.0.1:17800",
                "Authorization": f"Bearer {token}",
            },
        ) as client:
            post_paths = [
                "/api/visibility/instances/demo/preview",
                "/api/visibility/instances/demo/apply",
                "/api/visibility/instances/demo/revoke",
                "/api/visibility/outlet/preview",
                "/api/visibility/outlet/apply",
                "/api/visibility/defaults/preview",
                "/api/visibility/defaults/apply",
                "/api/visibility/management/preview",
                "/api/visibility/management/apply",
                "/api/visibility/preflight",
            ]
            for path in post_paths:
                bad = client.post(
                    path, content="{bad",
                    headers={"content-type": "application/json"},
                )
                assert bad.status_code == 400, (path, bad.status_code, bad.text)
                arr = client.post(
                    path, content="[]",
                    headers={"content-type": "application/json"},
                )
                assert arr.status_code == 400, (path, arr.status_code, arr.text)

            # 非法 instanceId 不得吞成 sensitive_files pass。
            res = client.post("/api/visibility/preflight", json={"instanceId": "../x"})
            assert res.status_code == 400

            # 嵌套 public listenHost/listenPort 与字符串 private 必须被正确解析。
            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={
                    "private": "lan",
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43070,
                    },
                },
            )
            assert res.status_code == 200, res.text
            preview = res.json()["preview"]
            assert preview["listen_port"] == 43070
            assert preview.get("previewDigest") == preview["confirmation_digest"]

            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={"private": "lan"},
            )
            assert res.status_code == 200, res.text

            # 启用出口：预览返回 confirmationDigest，应用端同时接受各种摘要别名。
            pv = client.post("/api/visibility/outlet/preview", json={"enabled": True})
            assert pv.status_code == 200, pv.text
            digest = pv.json()["preview"]["confirmationDigest"]
            ap = client.post(
                "/api/visibility/outlet/apply",
                json={"enabled": True, "confirmationDigest": digest},
            )
            assert ap.status_code == 200, ap.text

            # 发布 demo 到 loopback，再让网关注入失败使停用部分失败 → 409 ok:false。
            res = client.post(
                "/api/visibility/instances/demo/preview",
                json={
                    "private": ["lan"],
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43071,
                    },
                },
            )
            assert res.status_code == 200, res.text
            pub_preview = res.json()["preview"]
            res = client.post(
                "/api/visibility/instances/demo/apply",
                json={
                    "private": ["lan"],
                    "public": {
                        "mode": "loopback",
                        "listenHost": "127.0.0.1",
                        "listenPort": 43071,
                    },
                    "previewDigest": pub_preview["confirmation_digest"],
                    "confirmed": True,
                },
            )
            assert res.status_code == 200, res.text
            assert get_instance_state(reg, "demo")["public_mode"] == "loopback"

            off = client.post("/api/visibility/outlet/preview", json={"enabled": False})
            assert off.status_code == 200, off.text
            off_digest = off.json()["preview"]["confirmationDigest"]
            gateway.fail = True
            failed = client.post(
                "/api/visibility/outlet/apply",
                json={"enabled": False, "previewDigest": off_digest, "confirmed": True},
            )
            assert failed.status_code == 409, failed.text
            failed_body = failed.json()
            assert failed_body["ok"] is False
            assert failed_body["possiblyPublic"] is True
            assert "demo" in failed_body["failed"]

            # GET /outlet 在旧工作区缺 visibility 模型时保持只读 200 安全空出口，
            # 与 GET /api/visibility 的 legacy 快照一致；写/预览仍返回 old_workspace。
            old_text = ws.config_path.read_text(encoding="utf-8")
            if "\nvisibility:" in old_text:
                old_text = old_text.split("\nvisibility:", 1)[0] + "\n"
            ws.config_path.write_text(old_text, encoding="utf-8")
            res = client.get("/api/visibility/outlet")
            assert res.status_code == 200, res.text
            legacy_outlet = res.json()
            assert legacy_outlet["model"] == "legacy" and legacy_outlet["legacy"] is True
            assert legacy_outlet["enabled"] is False and legacy_outlet["dependencies"] == []
    finally:
        reg.close()


def test_w07_5_cli_partial_outlet_failure_exit_and_publish_strictness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "ws"
    ws = Workspace(root)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
    try:
        gateway = _FakeGateway()
        monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
        monkeypatch.setattr(
            publish_mod,
            "preview_outlet_change",
            lambda *a, **k: {
                "currentEnabled": True,
                "targetEnabled": False,
                "dependencies": [{"instance_id": "demo"}],
                "requiresConfirmation": True,
                "confirmationDigest": "digest",
            },
        )
        monkeypatch.setattr(
            publish_mod,
            "apply_outlet_change",
            lambda *a, **k: {
                "changed": True,
                "enabled": False,
                "revoked": [],
                "failed": {"demo": "gateway failure"},
                "possiblyPublic": True,
            },
        )
        runner = CliRunner()
        import logging

        logging.disable(logging.CRITICAL)
        res = runner.invoke(
            cli_app,
            [
                "--workspace", str(root), "access", "outlet",
                "--disable", "--preview-digest", "digest", "--confirm", "--json",
            ],
        )
        logging.disable(logging.NOTSET)
        assert res.exit_code == 1, res.output
        payload = json.loads(res.output)
        assert payload["ok"] is False
        assert payload["failed"]["demo"] == "gateway failure"

        # publish_public_visibility 绕过出口/预览确认现在必须被拒绝。
        cfg = load_config(ws)
        with pytest.raises(VisibilityBlockedError, match="公网出口未激活"):
            publish_public_visibility(
                reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=43080, gateway=gateway, config=cfg, confirmed=True,
            )
        cfg_on = cfg.model_copy(
            update={
                "visibility": cfg.visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        from local_webpage_access.config_edit import save_workspace_visibility

        save_workspace_visibility(ws, cfg_on.visibility)
        with pytest.raises(VisibilityBlockedError, match="缺少预览确认摘要"):
            publish_public_visibility(
                reg, "demo", mode="loopback", listen_host="127.0.0.1",
                listen_port=43080, gateway=gateway, config=cfg_on, confirmed=True,
            )
    finally:
        reg.close()


def test_w07_5_public_hosts_render_hostless_fallback_and_switch_locked() -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "public:demo",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv4",
                "listen_host": "203.0.113.10",
                "listen_port": 43100,
                "protocol": "http",
                "hosts": ("example.com",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            }
        ],
    )
    text = "\n".join(render_public_routes(plan))
    assert "http://:43100 {" in text
    assert "@lwa_public_host host example.com" in text
    assert "respond 404" in text
    assert hasattr(switch_public_mode, "__wrapped__")

def test_w06_instance_lan_networks_override_workspace_default(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        _seed__visibility_round5_bugfixes(reg, ws, "other", host_port=21002, private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            portPool=PortPool(start=22400, end=22420),
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
            ),
        )
        from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
        from local_webpage_access.visibility_store import set_instance_policy

        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(
            private=["lan"], lanNetworks=["10.0.0.0/24"]
        ))
        evidence = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        demo = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        other = next(r for r in plan.by_scope("private") if r.instance_id == "other")
        assert demo.listen_host == "10.0.0.10"
        assert demo.allowed_sources == ("10.0.0.0/24",)
        assert other.listen_host == "192.168.1.10"
        assert other.allowed_sources == ("192.168.1.0/24",)

        # 普通私网/公网策略变更未携带 lanNetworks 时必须保留现有实例覆盖。
        set_instance_policy(reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"]))
        assert get_instance_state(reg, "demo")["lan_networks"] == ["10.0.0.0/24"]
        set_instance_policy(reg, "demo", {"private": ["lan"]})
        assert get_instance_state(reg, "demo")["lan_networks"] == ["10.0.0.0/24"]
    finally:
        reg.close()


def test_w06_private_gateway_port_conflicts_across_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.visibility_routes.is_port_in_use", lambda *_a, **_k: False
    )
    regs: list[Registry] = []
    ports_by_workspace: dict[str, int] = {}
    try:
        for name in ("a", "b"):
            ws = Workspace(tmp_path / name)
            ws.ensure_workspace_dirs()
            ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
            reg = Registry(ws.db_path)
            reg.open()
            regs.append(reg)
            _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
            cfg = Config(
                staticGateway="caddy", gatewayTls="off",
                portPool=PortPool(start=22430, end=22440),
                visibility=WorkspaceVisibilityPolicy(
                    management=ManagementPolicy(scope="local"),
                    lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
                ),
            )
            plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()])
            ports = [
                route.listen_port
                for route in plan.routes
                if route.scope == "private" and route.access_mode == "lan"
            ]
            assert ports, f"workspace {name} 应生成 LAN 私网入口"
            ports_by_workspace[name] = ports[0]
        assert ports_by_workspace["a"] != ports_by_workspace["b"], "冲突端口应跳过并顺延"
    finally:
        for reg in regs:
            reg.close()


def test_w06_private_reduction_interruption_never_restores_old_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import local_webpage_access.visibility_service as service
    from local_webpage_access.visibility_policy import InstanceVisibilityPolicy
    from local_webpage_access.visibility_service import apply_policy_change, preview_instance_policy

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24"], applicationDefault={"private": []},
            ),
        )
        cfg.save(ws.config_path)
        target = InstanceVisibilityPolicy(private=[])
        gateway = _FakeGateway()
        preview = preview_instance_policy(reg, "demo", target, config=cfg, gateway=gateway)
        monkeypatch.setattr(service, "set_instance_policy", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            apply_policy_change(
                reg, "demo", target, gateway=gateway,
                preview_digest=preview["confirmation_digest"], confirmed=True, config=cfg,
            )
        grant = next(g for g in list_grants(reg, instance_id="demo", include_revoked=True) if g["scope"] == "lan")
        assert grant["status"] == "revoking"
        assert compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=[_candidate()]).by_scope("private") == []
    finally:
        reg.close()


def test_w06_multiple_lan_interfaces_require_manual_selection(tmp_path: Path) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "10.0.0.0/24"], applicationDefault={"private": []},
            ),
        )
        evidence = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        with pytest.raises(RouteConflictError, match="多个"):
            compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        cfg.lanIpStrategy = "manual"
        cfg.manualLanIp = "10.0.0.10"
        plan = compile_workspace_routes_from_state(ws, cfg, reg, lan_evidence=evidence)
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "10.0.0.10"
    finally:
        reg.close()


def test_w06_tailscale_snapshot_rejects_non_tailscale_address() -> None:
    decision = tailscale_path_evidence(
        {"available": True, "state": "Running", "selectedIp": "192.168.1.10"},
        platform="macos",
    )
    assert decision.allowed is False
    assert decision.invalid_reason == "tailscale_address_invalid"


def test_w07_adapter_port_conflict_checks_local_bind_and_gateway_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    adapter = StaticVisibilityGateway(ws, load_config(ws))
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="203.0.113.10", listen_port=43120,
    )
    assert reason and ("本机" in reason or "占用" in reason)

    import socket

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    try:
        reason = adapter.port_conflict(
            instance_id="demo", address_family="ipv4", listen_host="127.0.0.1",
            listen_port=server.getsockname()[1],
        )
        assert reason and "占用" in reason
    finally:
        server.close()

    monkeypatch.setattr(adapter.static, "_admin_alive", lambda: True)
    monkeypatch.setattr(adapter.static, "inspect_caddy_owner", lambda: {"owner": "other", "workspace_match": False})
    assert adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43121,
    )

    monkeypatch.setattr(
        adapter.static,
        "inspect_caddy_owner",
        lambda: (_ for _ in ()).throw(OSError("admin ownership unavailable")),
    )
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43122,
    )
    assert reason and "无法核实" in reason and "拒绝发布" in reason

    monkeypatch.setattr(adapter.static, "inspect_caddy_owner", lambda: None)
    reason = adapter.port_conflict(
        instance_id="demo", address_family="ipv4", listen_host="127.0.0.1", listen_port=43123,
    )
    assert reason and "归属未知" in reason


def test_w07_route_response_marker_is_rendered_and_verified(tmp_path: Path) -> None:
    from local_webpage_access.visibility_routes import route_response_marker

    plan = compile_route_plan("ws", [{
        "entry_id": "public:demo", "workspace_id": "ws", "scope": "public",
        "access_mode": "loopback", "address_family": "ipv4", "listen_host": "127.0.0.1",
        "listen_port": 43130, "protocol": "http", "upstream_port": 21001,
        "instance_id": "demo", "instance_identity": "id-demo",
    }])
    marker = route_response_marker(plan.routes[0])
    assert marker in render_plan_config(plan)
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    adapter = StaticVisibilityGateway(ws, load_config(ws))
    probe = adapter._target_probes(plan)[0]
    assert probe["expected_headers"]["X-LWA-Route-Marker"] == marker

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            self.send_response(200)
            if self.path != "/wrong":
                self.send_header("X-LWA-Route-Marker", marker)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        port = server.server_address[1]
        probe = {**probe, "url": f"http://127.0.0.1:{port}/"}
        assert _default_probe(probe) is True
        assert _default_probe({**probe, "url": f"http://127.0.0.1:{port}/wrong"}) is False
    finally:
        server.shutdown()
        server.server_close()


def test_w07_release_requires_connection_backend_and_mapping_evidence(tmp_path: Path) -> None:
    from local_webpage_access.visibility_store import release_reservation, reserve_resource

    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=[])
        reserve_resource(reg, port=43140, instance_id="demo", reason="retracted")
        with pytest.raises(VisibilityBlockedError, match="长连接|后端|外部映射"):
            release_reservation(
                reg, port=43140, verified_clear=True, confirmed_by="maintainer", release_reason="cleanup",
            )
        released = release_reservation(
            reg, port=43140, verified_clear=True, confirmed_by="maintainer", release_reason="cleanup",
            release_evidence={"active_connections": 0, "backend_clear": True, "external_mapping": "confirmed_removed"},
        )
        assert released["state"] == "released"
    finally:
        reg.close()


def test_w07_pure_revoke_interruption_keeps_revoking_and_suppresses_route(tmp_path: Path) -> None:
    import local_webpage_access.visibility_service as service

    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        gateway = _FakeGateway()
        first = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43150, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43150, preview_digest=first["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(service, "set_instance_policy", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        try:
            preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
            with pytest.raises(KeyboardInterrupt):
                revoke_public_instance(
                    reg, "demo", preview_digest=preview["confirmation_digest"],
                    confirmed=True, config=cfg, gateway=gateway,
                )
        finally:
            monkeypatch.undo()
        grant = next(g for g in list_grants(reg, instance_id="demo", include_revoked=True) if g["scope"] == "public")
        assert grant["status"] == "revoked"
        assert compile_workspace_routes_from_state(ws, cfg, reg).by_scope("public") == []
    finally:
        reg.close()


def test_w06_network_refresh_replaces_stale_lan_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    current = {"address": "192.168.1.10"}
    seen: list[list[str]] = []
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        cfg = Config(
            staticGateway="caddy", gatewayTls="off",
            visibility=WorkspaceVisibilityPolicy(
                management=ManagementPolicy(scope="local"),
                lanNetworks=["192.168.1.0/24", "192.168.2.0/24"],
                applicationDefault={"private": []},
            ),
        )

        def candidates() -> list[dict[str, Any]]:
            address = current["address"]
            other = "192.168.2.10" if address.startswith("192.168.1.") else "192.168.1.10"
            return [
                {
                    **_candidate(address),
                    "network": f"{address.rsplit('.', 1)[0]}.0/24",
                },
                {
                    **_candidate(other),
                    "interface": "eth-other",
                    "network": f"{other.rsplit('.', 1)[0]}.0/24",
                },
            ]

        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", candidates)
        monkeypatch.setattr("local_webpage_access.ports.resolve_lan_ip", lambda _cfg: current["address"])
        monkeypatch.setattr(
            "local_webpage_access.ports.resolve_lan_resolution",
            lambda _cfg: type("R", (), {"ip": current["address"], "reason": "ok", "probe_address": current["address"]})(),
        )
        monkeypatch.setattr(
            "local_webpage_access.static_gateway.StaticGateway._admin_alive", lambda self: True
        )

        def sync(_gateway: Any, candidate: Any) -> dict[str, Any]:
            plan = compile_workspace_routes_from_state(ws, cfg, reg)
            seen.append([r.listen_host for r in plan.by_scope("private")])
            return {"ok": True, "status": "verified"}

        monkeypatch.setattr(apply_mod, "apply_route_plan", sync)
        cfg.lanIpStrategy = "manual"
        cfg.manualLanIp = current["address"]
        assert access_mod.refresh_network_entries(ws, cfg, reg).caddy_reload_error is None
        current["address"] = "192.168.2.10"
        cfg.manualLanIp = current["address"]
        assert access_mod.refresh_network_entries(ws, cfg, reg).caddy_reload_error is None
        assert seen == [["192.168.1.10"], ["192.168.2.10"]]
    finally:
        reg.close()


def test_w06_cli_access_set_threads_lan_networks_through_preview_and_apply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = Workspace(tmp_path / "ws")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        gateway = _FakeGateway()
        def open_registry() -> tuple[Workspace, Config, Registry]:
            if reg._conn is None:
                reg.open()
            return ws, load_config(ws), reg

        monkeypatch.setattr(access_cli, "open_workspace_registry", open_registry)
        monkeypatch.setattr(access_cli, "_visibility_gateway", lambda _ws, _cfg: gateway)
        calls: list[dict[str, Any]] = []

        def preview(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append({"phase": "preview", **kwargs})
            return {
                "confirmation_digest": "lan-digest",
                "mode": "loopback",
                "listen_host": "127.0.0.1",
                "listen_port": 43160,
                "requires_confirmation": True,
                "blocked": False,
            }

        def apply(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append({"phase": "apply", **kwargs})
            return {"operation_id": "op-lan", "policy_revision": 2, "verified": True}

        monkeypatch.setattr(publish_mod, "preview_publish", preview)
        monkeypatch.setattr(publish_mod, "apply_publish", apply)
        runner = CliRunner()
        common = [
            "--workspace", str(ws.root), "access", "set", "demo", "public",
            "--mode", "loopback", "--listen-host", "127.0.0.1", "--listen-port", "43160",
            "--lan-network", "10.0.0.0/24", "--lan-network", "192.168.1.0/24",
        ]
        previewed = runner.invoke(cli_app, [*common, "--preview"])
        assert previewed.exit_code == 0, previewed.output
        applied = runner.invoke(
            cli_app, [*common, "--preview-digest", "lan-digest", "--confirm"]
        )
        assert applied.exit_code == 0, applied.output
        assert [call["phase"] for call in calls] == ["preview", "preview", "apply"]
        assert all(
            call["lan_networks"] == ["10.0.0.0/24", "192.168.1.0/24"]
            for call in calls
        )
    finally:
        reg.close()


# ---- merged from test_visibility_round7_bugfixes.py ----

def _ws(tmp_path: Path, name: str = "ws") -> tuple[Workspace, Registry]:
    ws = Workspace(tmp_path / name)
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    return ws, reg


def _config() -> Config:
    return Config(
        staticGateway="caddy",
        gatewayTls="off",
        portPool=PortPool(start=22600, end=22620),
        visibility=WorkspaceVisibilityPolicy(
            management=ManagementPolicy(scope="local"),
            lanNetworks=["192.168.1.0/24", "192.168.2.0/24"],
            applicationDefault={"private": []},
        ),
    )


def test_sync_applies_pruned_plan_instead_of_recompiling_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    cfg = _config()
    plan = compile_route_plan(
        "ws",
        [
            _route("private:lan:demo", alias="demo", allowed_sources=("192.168.1.0/24",)),
            _route(
                "private:tailscale:other",
                alias="other",
                listen_host="100.64.0.8",
                allowed_sources=("100.64.0.0/10",),
                access_mode="tailscale",
            ),
            _route(
                "private:lan:third",
                alias="third",
                port=8444,
                allowed_sources=("192.168.1.0/24",),
            ),
        ],
    )
    seen: list[RoutePlan] = []

    class _Static:
        def __init__(self, workspace: Any, config: Any) -> None:
            self.ws = workspace
            self.config = config

        def detect_backend(self) -> str:
            return "caddy"

        def _admin_alive(self) -> bool:
            return True

    monkeypatch.setattr(access_mod, "StaticGateway", _Static) if hasattr(access_mod, "StaticGateway") else None
    monkeypatch.setattr("local_webpage_access.static_gateway.StaticGateway", _Static)
    monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: [_candidate()])
    monkeypatch.setattr("local_webpage_access.tailscale_network.cached_tls_snapshot", lambda: {})
    monkeypatch.setattr(access_mod, "compile_workspace_routes_from_state", lambda *a, **k: plan) if hasattr(access_mod, "compile_workspace_routes_from_state") else None
    monkeypatch.setattr("local_webpage_access.visibility_routes.compile_workspace_routes_from_state", lambda *a, **k: plan)
    monkeypatch.setattr(
        "local_webpage_access.visibility_sources.reconcile_private_routes",
        lambda *a, **k: {"revokedScopes": ["tailscale"], "fingerprint": "next"},
    )
    monkeypatch.setattr(apply_mod, "read_apply_state", lambda _ws: {"status": "failed"})
    monkeypatch.setattr(apply_mod, "apply_route_plan", lambda _gw, candidate: seen.append(candidate) or {"ok": True})
    try:
        reloaded, error = access_mod.sync_visibility_model_routes(ws, cfg, reg)
        assert error is None
        assert reloaded is True
        assert len(seen) == 1
        assert [route.access_mode for route in seen[0].by_scope("private")] == ["lan", "lan"]
    finally:
        reg.close()


def test_build_plan_uses_target_lan_networks_and_verify_checks_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter.config = _config()
        candidates = [
            _candidate(),
            {**_candidate("10.0.0.10"), "interface": "eth1", "network": "10.0.0.0/24"},
        ]
        monkeypatch.setattr("local_webpage_access.lan_network.lan_candidates", lambda: candidates)
        monkeypatch.setattr(routes_mod, "is_port_in_use", lambda port, **kwargs: False)
        plan = adapter._build_plan(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "route_version": 2,
                "target_policy": {"private": ["lan"], "lanNetworks": ["10.0.0.0/24"]},
                "target_binding": None,
            }
        )
        route = next(r for r in plan.by_scope("private") if r.instance_id == "demo")
        assert route.listen_host == "10.0.0.10"
        assert route.allowed_sources == ("10.0.0.0/24",)

        adapter._applied = {"op": plan}
        adapter._apply_errors = {}
        monkeypatch.setattr(
            "local_webpage_access.visibility_gateway_adapter.read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        verdict = adapter.verify_visibility(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "target_policy": {"private": ["lan"], "lanNetworks": ["192.168.1.0/24"]},
            },
            {"ok": True, "targetsVerified": True},
        )
        assert verdict["ok"] is False
    finally:
        reg.close()


def test_lazy_tailscale_snapshot_rechecks_runtime_and_prefix_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "local_webpage_access.tailscale_network.cached_tls_snapshot",
        lambda: {
            "available": True,
            "state": "Running",
            "ipv4": "100.64.0.8",
            "userSpace": True,
            "runtimePath": "user_space",
            "interfaceChecks": {
                "ipv4": {"address": "100.64.0.8", "owned": True, "interface": "tailscale0"}
            },
        },
    )
    decision = tailscale_path_evidence(platform="macos")
    assert decision.allowed is False
    assert decision.invalid_reason == "user_space_unverified"
    assert candidate_network({"trusted": True, "address": "192.168.1.10", "prefixlen": True}) is None
    assert candidate_network({"trusted": True, "address": "192.168.1.10", "prefixlen": 0}) is None


def test_private_port_is_stable_across_dhcp_and_skips_cross_workspace_conflicts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws_a, reg_a = _ws(tmp_path, "a")
    ws_b, reg_b = _ws(tmp_path, "b")
    try:
        for ws, reg in ((ws_a, reg_a), (ws_b, reg_b)):
            _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        _seed__visibility_round5_bugfixes(reg_b, ws_b, "v6app", private=["tailscale"])
        monkeypatch.setattr(routes_mod, "is_port_in_use", lambda port, **kwargs: False)
        cfg = _config().model_copy(
            update={"lanIpStrategy": "manual", "manualLanIp": "192.168.1.10"}
        )
        evidence = [
            _candidate(),
            {**_candidate("192.168.2.10"), "network": "192.168.2.0/24"},
        ]
        first = compile_workspace_routes_from_state(ws_a, cfg, reg_a, lan_evidence=evidence)
        moved = compile_workspace_routes_from_state(
            ws_a,
            cfg.model_copy(update={"manualLanIp": "192.168.2.10"}),
            reg_a,
            lan_evidence=evidence,
        )
        old = next(r for r in first.by_scope("private") if r.instance_id == "demo")
        new = next(r for r in moved.by_scope("private") if r.instance_id == "demo")
        assert new.listen_port == old.listen_port
        rows = reg_a._fetchall(
            "SELECT * FROM visibility_reservations WHERE purpose='private_dedicated' AND state='reserved'"
        )
        assert len(rows) == 1
        assert rows[0]["listen_host"] == "192.168.2.10"

        other = compile_workspace_routes_from_state(ws_b, cfg, reg_b, lan_evidence=evidence)
        other_port = next(r for r in other.by_scope("private") if r.instance_id == "demo").listen_port
        assert other_port != old.listen_port

        calls: list[tuple[int, str]] = []
        monkeypatch.setattr(
            routes_mod,
            "is_port_in_use",
            lambda port, **kwargs: calls.append((port, str(kwargs.get("host")))) or False,
        )
        v6 = routes_mod._allocate_private_gateway_port(
            reg_b,
            cfg,
            "v6app",
            "tailscale",
            listen_host="fd7a:115c:a1e0::8",
            forbidden=set(),
            instance_identity="v6-id",
        )
        assert v6 > 0
        assert calls and all(host == "fd7a:115c:a1e0::8" for _, host in calls)

        from local_webpage_access.config_edit import save_workspace_visibility

        public_cfg = cfg.model_copy(
            update={
                "visibility": cfg.visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        save_workspace_visibility(ws_b, public_cfg.visibility)
        override = compile_workspace_routes_from_state(
            ws_b,
            public_cfg,
            reg_b,
            override_instance_id="demo",
            override_public={
                "mode": "loopback",
                "listenHost": "127.0.0.1",
                "listenPort": other_port,
            },
            lan_evidence=evidence,
        )
        assert other_port in {r.listen_port for r in override.by_scope("public")}
        assert other_port not in {r.listen_port for r in override.by_scope("private")}
    finally:
        reg_a.close()
        reg_b.close()


def test_removed_private_route_noop_rollback_is_not_reported_verified(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        plan = compile_route_plan(
            "ws",
            [_route("private:demo", allowed_sources=("192.168.1.0/24",))],
        )
        adapter = StaticVisibilityGateway.__new__(StaticVisibilityGateway)
        adapter.ws = ws
        adapter._applied = {"op": plan}
        adapter._previous = {"op": plan}
        adapter._apply_errors = {}
        monkeypatch.setattr(
            "local_webpage_access.visibility_gateway_adapter.read_apply_state",
            lambda _ws: {
                "status": "verified",
                "applied_digest": plan.digest(),
                "block_reuse": False,
            },
        )
        # 合成路由测试替身：在测试层提供当前权威清单，不依赖生产回滚豁免缺失 manifest。
        monkeypatch.setattr(adapter, "_compile_latest_workspace", lambda **_kw: plan)
        result = adapter.rollback_visibility(
            {
                "operation_id": "op",
                "instance_id": "demo",
                "removed": [{"kind": "private", "scope": "lan"}],
            }
        )
        assert result["ok"] is False
        assert result["verified"] is False
        assert result["rolledBack"] is False
    finally:
        reg.close()


def test_pure_public_revoke_applies_only_retraction_once(tmp_path: Path) -> None:
    ws, reg, cfg = _workspace_with_outlet(tmp_path)
    try:
        from local_webpage_access.visibility_publish import apply_publish, preview_publish

        gateway = _FakeGateway()
        preview = preview_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43200, config=cfg, gateway=gateway,
        )
        apply_publish(
            ws, reg, "demo", mode="loopback", listen_host="127.0.0.1",
            listen_port=43200, preview_digest=preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        gateway.calls.clear()
        revoked_preview = preview_revoke_public(reg, "demo", config=cfg, gateway=gateway)
        revoke_public_instance(
            reg, "demo", preview_digest=revoked_preview["confirmation_digest"],
            confirmed=True, config=cfg, gateway=gateway,
        )
        assert len(gateway.calls) == 1
        assert gateway.calls[0]["phase"] == "retract"
    finally:
        reg.close()


def test_api_type_errors_are_400_and_service_publish_rechecks_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from local_webpage_access.manager_visibility_routes import visibility_error_status

    assert visibility_error_status(TypeError("bad revision")) == 400
    assert visibility_error_status(sqlite3.InterfaceError("bad operation id")) == 400

    ws = Workspace(tmp_path / "api")
    ws.ensure_workspace_dirs()
    ws.config_path.write_text(new_workspace_config_text(), encoding="utf-8")
    reg = Registry(ws.db_path)
    reg.open()
    gateway = _FakeGateway()
    try:
        _seed__visibility_round5_bugfixes(reg, ws, "demo", private=["lan"])
        token = ensure_token(ws)
        app = create_app(ws, load_config(ws), reg, token=token)
        import local_webpage_access.manager_visibility_routes as api_mod

        monkeypatch.setattr(api_mod, "_api_gateway", lambda _ws, _cfg: gateway)
        with TestClient(
            app,
            client=("127.0.0.1", 45678),
            base_url="http://127.0.0.1:17800",
            headers={
                "Origin": "http://127.0.0.1:17800",
                "Authorization": f"Bearer {token}",
            },
        ) as client:
            preview = client.post(
                "/api/visibility/instances/demo/preview", json={"private": ["lan"]}
            )
            assert preview.status_code == 200, preview.text
            digest = preview.json()["preview"]["confirmationDigest"]
            for body in (
                {"private": ["lan"], "previewDigest": digest, "expectedRevision": []},
                {"private": ["lan"], "previewDigest": digest, "operationId": {"bad": 1}},
            ):
                response = client.post("/api/visibility/instances/demo/apply", json=body)
                assert response.status_code == 400, response.text

        target = InstanceVisibilityPolicy(
            private=["lan"], public=PublicGrant(mode="loopback")
        )
        reg.open()
        binding = {
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 43210,
        }
        service_preview = preview_instance_policy(
            reg, "demo", target, config=load_config(ws), public_binding=binding, gateway=gateway,
        )
        monkeypatch.setattr(
            publish_mod,
            "outlet_capability",
            lambda *a, **k: {"ready": False, "reasons": ["injected unavailable"]},
        )
        monkeypatch.setattr(
            publish_mod,
            "preflight_public_checks",
            lambda *a, **k: [],
        )
        cfg = load_config(ws).model_copy(
            update={
                "visibility": load_config(ws).visibility.model_copy(
                    update={"outlet": OutletPolicy(enabled=True)}
                )
            }
        )
        with pytest.raises(VisibilityBlockedError, match="不具备公网出口能力"):
            publish_public_visibility(
                reg,
                "demo",
                mode="loopback",
                listen_host="127.0.0.1",
                listen_port=43210,
                gateway=gateway,
                config=cfg,
                preview_digest=service_preview["confirmation_digest"],
                confirmed=True,
            )
    finally:
        reg.close()


@pytest.mark.skipif(shutil.which("caddy") is None, reason="caddy not installed")
def test_ipv6_host_matchers_are_unbracketed_and_adaptable(tmp_path: Path) -> None:
    plan = compile_route_plan(
        "ws",
        [
            {
                "entry_id": "management:v6",
                "workspace_id": "ws",
                "scope": "management",
                "access_mode": "tailscale",
                "address_family": "ipv6",
                "listen_host": "fd7a:115c:a1e0::8",
                "listen_port": 9443,
                "protocol": "https",
                "tls": "internal",
                "hosts": ("fd7a:115c:a1e0::8",),
                "allowed_sources": ("fd7a:115c:a1e0::/48",),
                "upstream_port": 17800,
            },
            {
                "entry_id": "public:v6",
                "workspace_id": "ws",
                "scope": "public",
                "access_mode": "direct",
                "address_family": "ipv6",
                "listen_host": "2001:db8::10",
                "listen_port": 43220,
                "protocol": "http",
                "hosts": ("2001:db8::10",),
                "upstream_port": 21001,
                "instance_id": "demo",
                "instance_identity": "id-demo",
            },
        ],
    )
    text = render_plan_config(plan)
    assert "host [fd7a:115c:a1e0::8]" not in text
    assert "host [2001:db8::10]" not in text
    caddyfile = tmp_path / "Caddyfile"
    caddyfile.write_text(text, encoding="utf-8")
    adapted = subprocess.run(
        ["caddy", "adapt", "--config", str(caddyfile), "--adapter", "caddyfile"],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(adapted.stdout)
    hosts: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "host" and isinstance(item, list):
                    hosts.extend(str(v) for v in item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(payload)
    assert "fd7a:115c:a1e0::8" in hosts
    assert "2001:db8::10" in hosts


def test_manual_lan_refresh_calls_visibility_sync_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws, reg = _ws(tmp_path)
    try:
        cfg = _config().model_copy(update={"lanIpStrategy": "manual", "manualLanIp": "192.168.1.10"})
        monkeypatch.setattr(access_workflow, "config_with_latest_lan_policy", lambda _ws, value: value)
        monkeypatch.setattr(access_workflow, "cached_resolve_lan_ip", lambda _cfg: "192.168.1.10")
        calls: list[str] = []
        monkeypatch.setattr(
            "local_webpage_access.access.sync_caddy_tls_bind",
            lambda *_args: calls.append("caddy") or (True, None),
        )
        monkeypatch.setattr(
            "local_webpage_access.access.sync_visibility_model_routes",
            lambda *_args: calls.append("visibility") or (True, None),
        )
        access_workflow.maybe_throttled_lan_refresh(ws, cfg, reg)
        assert calls == ["caddy"]
    finally:
        reg.close()


# ---- W11 补充回归：出口依赖去重、纯私网空操作、私网来源元数据 ----


def test_w11_outlet_disable_dedupes_instance_with_retained_port_reservation(env) -> None:
    ws, reg, gateway = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    # 发布 -> 单独撤回（旧端口保留）-> 换端口再发布：同一实例存在生效入口与保留记录。
    p1 = preview_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=41444,
        config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=41444,
        preview_digest=p1["confirmation_digest"], confirmed=True, config=config, gateway=gateway,
    )
    revoke_preview = preview_revoke_public(reg, "blog", config=config, gateway=gateway)
    revoke_public_instance(
        reg, "blog", preview_digest=revoke_preview["confirmation_digest"], confirmed=True,
        gateway=gateway, config=config,
    )
    p2 = preview_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=41447,
        config=config, gateway=gateway,
    )
    apply_publish(
        ws, reg, "blog", mode="loopback", listen_host="127.0.0.1", listen_port=41447,
        preview_digest=p2["confirmation_digest"], confirmed=True, config=config, gateway=gateway,
    )
    off = preview_outlet_change(ws, reg, False, config=config, gateway=gateway)
    deps = [d for d in off["dependencies"] if d.get("instance_id") == "blog"]
    assert len(deps) >= 2
    assert any(d.get("residual") for d in deps)
    assert off["dependencyInstanceCount"] == 1
    result = apply_outlet_change(
        ws, reg, False, preview_digest=off["confirmationDigest"], confirmed=True,
        config=load_config(ws), gateway=gateway, operation_id="op-w11-outlet-dedupe",
    )
    assert result["possiblyPublic"] is False, result
    assert result["failed"] == {}
    assert result["revoked"] == ["blog"]
    assert get_instance_state(reg, "blog")["public_mode"] is None


def test_w11_private_noop_apply_returns_changed_false_without_revision_or_gateway(env) -> None:
    from local_webpage_access.visibility_service import apply_policy_change

    ws, reg, gateway = env
    config = load_config(ws)
    before = get_instance_state(reg, "blog")
    assert before is not None
    target = InstanceVisibilityPolicy(private=list(before["private_scope"]))
    preview = preview_instance_policy(reg, "blog", target, config=config, gateway=gateway)
    assert preview["changed"] is False
    assert preview["added"] == [] and preview["removed"] == []
    applied_before = len(gateway.applied)
    result = apply_policy_change(
        reg, "blog", target, gateway=gateway,
        preview_digest=preview["confirmation_digest"], confirmed=True, config=config,
    )
    assert result["changed"] is False
    assert result["policy_revision"] == before["policy_revision"]
    assert result["route_version"] == before["route_version"]
    assert len(gateway.applied) == applied_before
    after = get_instance_state(reg, "blog")
    assert after["policy_revision"] == before["policy_revision"]
    assert after["route_version"] == before["route_version"]


def test_w11_private_scope_source_tracks_default_import_manual(env) -> None:
    from local_webpage_access.visibility_status import collect_visibility_snapshot
    from local_webpage_access.visibility_store import set_instance_policy

    ws, reg, _gateway = env
    config = load_config(ws)
    default_state = get_instance_state(reg, "demo")
    assert default_state["private_scope_source"] == "default"
    set_instance_policy(
        reg, "demo", InstanceVisibilityPolicy(private=["lan", "tailscale"], public=None)
    )
    manual_state = get_instance_state(reg, "demo")
    assert manual_state["private_scope_source"] == "manual"
    ensure_instance_identity(
        reg, "imported", default_private=["tailscale"], private_source="import"
    )
    imported_state = get_instance_state(reg, "imported")
    assert imported_state["private_scope_source"] == "import"
    snap = collect_visibility_snapshot(
        ws, config=config, registry=reg, runtime_loader=lambda: {"digest": "none"},
        listener_checker=lambda _p: [], gateway_running=True,
    )
    demo_entry = snap["instances"]["demo"]
    assert demo_entry["writable"] is True
    assert demo_entry["privateScopeSource"] == "manual"
    assert demo_entry["privateScopeSourceLabel"] == "手动配置"
    imported_entry = snap["instances"]["imported"]
    assert imported_entry["privateScopeSource"] == "import"
    assert imported_entry["privateScopeSourceLabel"] == "导入参数"


def test_w11_private_only_change_does_not_claim_public_history(env) -> None:
    from local_webpage_access.visibility_service import apply_policy_change
    from local_webpage_access.visibility_status import collect_visibility_snapshot

    ws, reg, gateway = env
    config = load_config(ws)
    target = InstanceVisibilityPolicy(private=["lan", "tailscale"], public=None)
    preview = preview_instance_policy(reg, "demo", target, config=config, gateway=gateway)
    assert preview["changed"] is True
    assert all(item.get("kind") != "public" for item in preview["added"] + preview["removed"])
    applied = apply_policy_change(
        reg, "demo", target, gateway=gateway,
        preview_digest=preview["confirmation_digest"], confirmed=True, config=config,
    )
    assert applied["changed"] is True
    snap = collect_visibility_snapshot(
        ws, config=load_config(ws), registry=reg, runtime_loader=lambda: {"digest": "none"},
        listener_checker=lambda _p: [], gateway_running=True,
    )
    entry = snap["instances"]["demo"]
    assert entry["status"] == "not_published"
    assert entry["possiblyPublic"] is False
    assert "公网" not in entry["reason"] or "未授权公网入口" in entry["reason"]


def test_w11_review_p1_noop_operation_id_and_mismatch_reapply(env) -> None:
    from local_webpage_access.visibility_policy import VisibilityConflictError
    from local_webpage_access.visibility_service import apply_policy_change
    from local_webpage_access.visibility_store import get_operation

    ws, reg, gateway = env
    config = load_config(ws)
    before = get_instance_state(reg, "blog")
    assert before is not None
    target = InstanceVisibilityPolicy(private=list(before["private_scope"]))
    preview = preview_instance_policy(reg, "blog", target, config=config, gateway=gateway)
    assert preview["changed"] is False
    applied_before = len(gateway.applied)
    result = apply_policy_change(
        reg, "blog", target, gateway=gateway,
        preview_digest=preview["confirmation_digest"], confirmed=True,
        config=config, operation_id="op-noop-review",
    )
    assert result["changed"] is False
    assert result["operation_id"] == "op-noop-review"
    assert result["verified"] is False and result["gateway"] is None
    assert len(gateway.applied) == applied_before
    op = get_operation(reg, "op-noop-review")
    assert op is not None and op["status"] == "succeeded" and op["stage"] == "no_change"
    assert op["result"] and op["result"].get("changed") is False
    replay = apply_policy_change(
        reg, "blog", target, gateway=gateway,
        preview_digest=preview["confirmation_digest"], confirmed=True,
        config=config, operation_id="op-noop-review",
    )
    assert replay["idempotent"] is True and replay["changed"] is False
    # 同一 operationId 换参数（不同目标/摘要）必须冲突，不能重放旧空操作。
    other_target = InstanceVisibilityPolicy(private=["lan"])
    other_preview = preview_instance_policy(
        reg, "blog", other_target, config=config, gateway=gateway
    )
    with pytest.raises(VisibilityConflictError):
        apply_policy_change(
            reg, "blog", other_target, gateway=gateway,
            preview_digest=other_preview["confirmation_digest"], confirmed=True,
            config=config, operation_id="op-noop-review",
        )
    # 已保存策略与运行态失配（最近应用失败）时不得短路为无变化，必须允许重新应用修复。
    state_file = ws.root / "run" / "visibility-gateway-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"status": "failed", "stage": "apply_failed", "error": "boom"}),
        encoding="utf-8",
    )
    mismatch_preview = preview_instance_policy(
        reg, "blog", target, config=config, gateway=gateway
    )
    assert mismatch_preview["changed"] is True
    assert mismatch_preview["effectiveMismatch"] is True
    assert mismatch_preview["effectiveMismatchReasons"]
    repaired = apply_policy_change(
        reg, "blog", target, gateway=gateway,
        preview_digest=mismatch_preview["confirmation_digest"], confirmed=True,
        config=config, operation_id="op-reapply-review",
    )
    assert repaired["changed"] is True
    assert len(gateway.applied) == applied_before + 1


def test_w11_review_p1_null_public_clears_binding(env) -> None:
    from local_webpage_access.manager_visibility_routes import _parse_instance_payload
    from local_webpage_access.visibility_store import set_instance_policy

    _ws, reg, _gateway = env
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(private=["lan"], public={"mode": "loopback", "protocol": "http"}),
        public_binding={
            "mode": "loopback",
            "protocol": "http",
            "address_family": "ipv4",
            "listen_host": "127.0.0.1",
            "listen_port": 42000,
        },
    )
    for body in (
        {"requested": {"private": ["lan"], "public": None}},
        {"private": ["lan"], "public": None},
        {"private": ["lan"], "public": False},
    ):
        policy, binding, explicit_public, preserved = _parse_instance_payload(body, reg, "demo")
        assert policy.public is None, body
        assert binding is None and explicit_public is False and preserved is None
    with pytest.raises(ValueError):
        _parse_instance_payload(
            {"public": False, "mode": "loopback", "listenHost": "127.0.0.1", "listenPort": 42000},
            reg,
            "demo",
        )
    with pytest.raises(ValueError):
        _parse_instance_payload(
            {"public": None, "mode": "loopback", "listenHost": "127.0.0.1", "listenPort": 42000},
            reg,
            "demo",
        )


def test_w11_review_p1_outlet_dependency_precedence_and_uncertain_converges(env) -> None:
    from local_webpage_access.visibility_publish import _outlet_dependency_list
    from local_webpage_access.visibility_routes import RouteEntry, RoutePlan
    from local_webpage_access.visibility_store import (
        create_operation,
        reserve_resource,
    )

    ws, reg, gateway = env
    manifest = RoutePlan(
        workspace_id="ws",
        routes=(
            RouteEntry(
                entry_id="public-blog-41444",
                workspace_id="ws",
                scope="public",
                access_mode="direct",
                address_family="ipv4",
                listen_host="127.0.0.1",
                listen_port=41444,
                protocol="http",
                instance_id="blog",
                instance_identity="id-blog",
            ),
        ),
    )
    deps = _outlet_dependency_list(
        reg,
        preloaded={
            "grants": [],
            "identities": {},
            "operations": [{"kind": "visibility.set", "status": "failed"}],
            "applyState": {"status": "unknown"},
            "reservations": [
                {
                    "purpose": "public",
                    "instance_id": "blog",
                    "instance_identity": "id-blog",
                    "port": 41444,
                    "address_family": "ipv4",
                    "listen_host": "127.0.0.1",
                    "state": "reserved",
                }
            ],
            "manifest": manifest,
            "workspace": None,
        },
    )
    same_endpoint = [
        dep for dep in deps
        if dep.get("instance_id") == "blog"
        and dep.get("listen_port") == 41444
        and dep.get("listen_host") == "127.0.0.1"
    ]
    assert len(same_endpoint) == 1
    assert same_endpoint[0].get("reason") == "route_manifest_public"

    # state_uncertain 下仅剩端口保留记录时，停用出口必须收敛，不能 409 死循环。
    reserve_resource(
        reg,
        port=41445,
        address_family="ipv4",
        listen_host="127.0.0.1",
        instance_id="ghost",
        instance_identity="id-ghost",
        purpose="public",
        reason="old failed apply reservation",
    )
    create_operation(
        reg,
        operation_id="op-failed-set-review",
        kind="visibility.set",
        payload={"legacy": True},
        status="failed",
        stage="apply_failed",
    )
    state_file = ws.root / "run" / "visibility-gateway-state.json"
    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(
        json.dumps({"status": "unknown", "stage": "withdraw_failed"}),
        encoding="utf-8",
    )
    cfg = load_config(ws)
    off = preview_outlet_change(ws, reg, False, config=cfg, gateway=gateway)
    assert any(
        dep.get("instance_id") == "ghost"
        and dep.get("reason") == "public_port_reservation"
        for dep in off["dependencies"]
    )
    result = apply_outlet_change(
        ws,
        reg,
        False,
        preview_digest=off["confirmationDigest"],
        confirmed=True,
        config=load_config(ws),
        gateway=gateway,
        operation_id="op-outlet-reservation-converge",
    )
    assert result["failed"] == {}
    assert result["possiblyPublic"] is False
    assert result["revoked"] == []


def test_w11_review_p2_revoke_noop_operation_and_workspace_hashes(env) -> None:
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        preview_application_default_change,
    )
    from local_webpage_access.visibility_policy import (
        VisibilityConflictError,
        workspace_visibility_revision,
    )
    from local_webpage_access.visibility_publish import preview_revoke_public
    from local_webpage_access.visibility_store import get_operation, set_instance_policy

    ws, reg, gateway = env
    config = load_config(ws)
    preview = preview_revoke_public(reg, "demo", config=config, gateway=gateway)
    result = revoke_public_instance(
        reg,
        "demo",
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
        operation_id="op-revoke-noop-review",
    )
    assert result["changed"] is False
    assert result["operation_id"] == "op-revoke-noop-review"
    assert result["verified"] is False
    op = get_operation(reg, "op-revoke-noop-review")
    assert op is not None and op["status"] == "succeeded"
    replay = revoke_public_instance(
        reg,
        "demo",
        preview_digest=preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
        operation_id="op-revoke-noop-review",
    )
    assert replay["idempotent"] is True and replay["changed"] is False
    # 同一 operation_id 改参重放必须报冲突。
    with pytest.raises(VisibilityConflictError):
        revoke_public_instance(
            reg,
            "demo",
            preview_digest=preview["confirmation_digest"],
            confirmed=True,
            gateway=gateway,
            config=config,
            operation_id="op-revoke-noop-review",
            expected_revision=99,
        )

    # 无公网授权但路由清单残留公网路由时，revoke_public_instance 不得短路，必须进入网关清理。
    from local_webpage_access.visibility_routes import (
        RouteEntry,
        RoutePlan,
        write_route_manifest,
    )
    from local_webpage_access.visibility_service import preview_instance_policy

    demo_state = get_instance_state(reg, "demo")
    assert demo_state is not None
    write_route_manifest(
        ws,
        RoutePlan(
            workspace_id=demo_state["workspace_id"],
            routes=(
                RouteEntry(
                    entry_id="pub-stale-demo",
                    workspace_id=demo_state["workspace_id"],
                    scope="public",
                    access_mode="direct",
                    protocol="http",
                    address_family="ipv4",
                    listen_host="203.0.113.10",
                    listen_port=41234,
                    upstream_port=18001,
                    instance_id="demo",
                    instance_identity=demo_state["identity"],
                ),
            ),
        ),
    )
    stale_preview = preview_revoke_public(reg, "demo", config=config, gateway=gateway)
    assert stale_preview["changed"] is True
    before_calls = len(gateway.applied)
    cleanup = revoke_public_instance(
        reg,
        "demo",
        preview_digest=stale_preview["confirmation_digest"],
        confirmed=True,
        gateway=gateway,
        config=config,
    )
    assert cleanup["changed"] is True
    assert len(gateway.applied) > before_calls

    # 私网双范围（lan + tailscale）单边缺失路由时，preview 必须识别为失配（changed=True）。
    set_instance_policy(
        reg,
        "demo",
        {"private": ["lan", "tailscale"], "public": None},
        private_source="default",
    )
    # 仅改回相同 lanNetworks 不得覆写 private_scope_source；真实变更才标 manual。
    set_instance_policy(
        reg,
        "demo",
        {"private": ["lan", "tailscale"], "public": None, "lanNetworks": ["192.168.1.0/24"]},
        private_source="default",
    )
    assert get_instance_state(reg, "demo")["private_scope_source"] == "default"
    set_instance_policy(
        reg,
        "demo",
        {"private": ["lan", "tailscale"], "public": None, "lanNetworks": ["192.168.1.0/24"]},
    )
    assert get_instance_state(reg, "demo")["private_scope_source"] == "default"
    set_instance_policy(
        reg,
        "demo",
        {"private": ["lan", "tailscale"], "public": None, "lanNetworks": ["10.0.0.0/24"]},
    )
    assert get_instance_state(reg, "demo")["private_scope_source"] == "manual"
    demo_state2 = get_instance_state(reg, "demo")
    assert demo_state2 is not None
    write_route_manifest(
        ws,
        RoutePlan(
            workspace_id=demo_state2["workspace_id"],
            routes=(
                RouteEntry(
                    entry_id="priv-lan-only",
                    workspace_id=demo_state2["workspace_id"],
                    scope="private",
                    access_mode="lan",
                    protocol="http",
                    address_family="ipv4",
                    listen_host="192.168.1.2",
                    listen_port=18080,
                    upstream_port=18001,
                    instance_id="demo",
                    instance_identity=demo_state2["identity"],
                    allowed_sources=("10.0.0.0/24",),
                ),
            ),
        ),
    )
    priv_pv = preview_instance_policy(
        reg,
        "demo",
        {"private": ["lan", "tailscale"], "public": None, "lanNetworks": ["10.0.0.0/24"]},
        config=config,
        gateway=gateway,
    )
    assert priv_pv["changed"] is True
    assert priv_pv["effectiveMismatch"] is True
    assert any("tailscale" in w for w in (priv_pv.get("effectiveMismatchReasons") or []))

    # 工作区写入幂等哈希必须包含 expected_revision / confirmed。
    target_private = list(config.visibility.applicationDefault.private)
    defaults_preview = preview_application_default_change(ws, target_private, config=config)
    rev = workspace_visibility_revision(config)
    first = apply_application_default_change(
        ws,
        target_private,
        preview_digest=defaults_preview["confirmation_digest"],
        config=config,
        operation_id="op-defaults-hash-review",
        expected_revision=rev,
        confirmed=False,
    )
    assert first["operation_id"] == "op-defaults-hash-review"
    with pytest.raises(VisibilityConflictError):
        apply_application_default_change(
            ws,
            target_private,
            preview_digest=defaults_preview["confirmation_digest"],
            config=load_config(ws),
            operation_id="op-defaults-hash-review",
            expected_revision=rev + 1,
            confirmed=False,
        )
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws,
        reg,
        True,
        preview_digest=on["confirmationDigest"],
        confirmed=True,
        expected_revision=rev,
        config=config,
        gateway=gateway,
        operation_id="op-outlet-hash-review",
    )
    with pytest.raises(VisibilityConflictError):
        apply_outlet_change(
            ws,
            reg,
            True,
            preview_digest=on["confirmationDigest"],
            confirmed=True,
            expected_revision=rev + 1,
            config=load_config(ws),
            gateway=gateway,
            operation_id="op-outlet-hash-review",
        )

    # 仅修改 lanNetworks 也会把私网来源标记为手动配置。
    set_instance_policy(
        reg,
        "demo",
        InstanceVisibilityPolicy(private=["lan"], lanNetworks=["10.0.0.0/8"]),
    )
    state = get_instance_state(reg, "demo")
    assert state is not None and state["private_scope_source"] == "manual"


# ---- W01/H5 出口关闭：意图/清理状态/核实分离、原子续做与代次保护 --------------


class _H5Gateway:
    """可控失败与调用计数的网关替身。"""

    def __init__(self) -> None:
        self.apply_calls: list[str] = []
        self.verify_calls: list[str] = []
        self.sync_calls = 0
        self.fail_apply_instances: set[str] = set()
        self.fail_sync = False
        self.open_hosts: set[str] = set()
        self.listener_calls: list[tuple[str, int]] = []

    def apply_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        iid = str(plan.get("instance_id") or "")
        self.apply_calls.append(iid)
        if iid in self.fail_apply_instances:
            raise RuntimeError(f"injected apply failure for {iid}")
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
        self.verify_calls.append(str(plan.get("instance_id") or ""))
        return {"ok": True}

    def rollback_visibility(self, plan: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "verified": True, "rolledBack": True}

    def verify_retracted_listener(self, binding: dict[str, Any]) -> bool:
        host = str(binding.get("listen_host") or "").strip("[]")
        port = int(binding.get("listen_port") or 0)
        self.listener_calls.append((host, port))
        return host not in self.open_hosts

    def sync_workspace_routes(self) -> dict[str, Any]:
        self.sync_calls += 1
        if self.fail_sync:
            raise RuntimeError("injected gateway sync failure")
        return {"ok": True, "status": "verified"}


def _h5_prepare_two_public_entries(env, gateway: _H5Gateway):
    ws, reg, _ = env
    config = load_config(ws)
    on = preview_outlet_change(ws, reg, True, config=config, gateway=gateway)
    apply_outlet_change(
        ws, reg, True, preview_digest=on["confirmationDigest"], config=config, gateway=gateway
    )
    config = load_config(ws)
    for iid, mode, host, port in (
        ("demo", "direct", "203.0.113.10", 41000),
        ("blog", "loopback", "127.0.0.1", 42000),
    ):
        p = preview_publish(
            ws,
            reg,
            iid,
            mode=mode,
            listen_host=host,
            listen_port=port,
            config=config,
            gateway=gateway,
        )
        apply_publish(
            ws,
            reg,
            iid,
            mode=mode,
            listen_host=host,
            listen_port=port,
            preview_digest=p["confirmation_digest"],
            confirmed=True,
            config=config,
            gateway=gateway,
        )
    config = load_config(ws)
    off = preview_outlet_change(ws, reg, False, config=config, gateway=gateway)
    return ws, reg, config, off


def _h5_disable(
    ws, reg, config, off, gateway, *, operation_id: str, digest: str | None = None,
    confirmed: bool = True,
):
    return apply_outlet_change(
        ws,
        reg,
        False,
        preview_digest=digest or off["confirmationDigest"],
        confirmed=confirmed,
        config=config,
        gateway=gateway,
        operation_id=operation_id,
    )


def test_w01_1_h5_partial_failure_persists_cleanup_and_retry_cleans_only_remaining_once(
    env,
) -> None:
    from local_webpage_access.visibility_store import get_operation

    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    gateway = _H5Gateway()
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(
        ws, reg, config, off, gateway, operation_id="op-h5-partial"
    )
    assert first["enabled"] is False
    assert "demo" in first["failed"]
    assert first["possiblyPublic"] is True
    cleanup = first["cleanup"]
    assert [p["instance_id"] for p in cleanup["pending"]] == ["demo"]
    assert cleanup["complete"] is False
    assert cleanup["revoked"] == ["blog"]
    assert "demo" not in cleanup["revoked"]
    op = get_operation(reg, "op-h5-partial")
    assert op is not None
    assert op["status"] == "failed"
    assert op["stage"] == "partial_failure"
    assert (op.get("error") or {}).get("code") == "outlet_partial_failure"
    # 出口关闭意图已独立持久化，清理失败不得把出口重新打开
    assert load_config(ws).visibility.outlet.enabled is False
    assert get_instance_state(reg, "demo")["public_mode"] is not None
    # 未核实入口保留风险与占用（授权/保留记录仍在）
    demo_grants = [
        g for g in list_grants(reg, instance_id="demo") if g["scope"] == "public"
    ]
    assert any(g["status"] in ("pending", "active", "revoking") for g in demo_grants)

    # 同一操作 ID 重试：只清理仍失败的 demo 一次，博客不重复撤回
    gateway.fail_apply_instances.clear()
    before = list(gateway.apply_calls)
    retry = _h5_disable(
        ws, reg, config, off, gateway, operation_id="op-h5-partial"
    )
    added = gateway.apply_calls[len(before):]
    assert added == ["demo"], f"重试只应清理剩余入口，实际：{added}"
    assert retry["failed"] == {}
    assert retry["possiblyPublic"] is False
    assert set(retry["revoked"]) == {"demo", "blog"}
    assert retry["cleanup"]["complete"] is True
    assert retry["cleanup"]["pending"] == []
    op2 = get_operation(reg, "op-h5-partial")
    assert op2 is not None and op2["status"] == "succeeded"
    assert op2["stage"] == "verified"
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert get_instance_state(reg, "blog")["public_mode"] is None
    assert load_config(ws).visibility.outlet.enabled is False

    # 已完成后再重放同一 ID：幂等缓存，不再调用网关
    before_replay = len(gateway.apply_calls)
    replay = _h5_disable(
        ws, reg, config, off, gateway, operation_id="op-h5-partial"
    )
    assert replay.get("idempotent") is True
    assert len(gateway.apply_calls) == before_replay


def test_w01_1_h5_concurrent_retry_same_id_cleans_remaining_only_once(env) -> None:
    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    gateway = _H5Gateway()
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="op-h5-race")
    assert "demo" in first["failed"]
    gateway.fail_apply_instances.clear()
    before = len(gateway.apply_calls)
    barrier = threading.Barrier(2)
    results: list[object] = []
    errors: list[BaseException] = []

    def _retry() -> None:
        try:
            barrier.wait(timeout=5)
            results.append(
                _h5_disable(
                    ws, reg, config, off, gateway, operation_id="op-h5-race"
                )
            )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=_retry) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    assert not errors, errors
    added = gateway.apply_calls[before:]
    assert added == ["demo"], f"并发重试只应撤回一次剩余入口，实际：{added}"
    assert len(results) == 2
    assert any(r.get("idempotent") is True for r in results if isinstance(r, dict))
    assert all(
        r.get("failed") == {} for r in results if isinstance(r, dict)
    )
    assert get_instance_state(reg, "demo")["public_mode"] is None
    assert load_config(ws).visibility.outlet.enabled is False


def test_w01_1_h5_restart_resume_with_new_registry_and_gateway(env) -> None:
    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    failing = _H5Gateway()
    failing.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, failing, operation_id="op-h5-restart")
    assert "demo" in first["failed"]
    failing.fail_apply_instances.clear()
    applied_before = len(failing.apply_calls)
    # 模拟进程重启：重新打开 SQLite Registry，并使用新的网关对象续做
    reg2 = Registry(ws.db_path)
    reg2.open()
    fresh_gateway = _H5Gateway()
    try:
        resumed = _h5_disable(
            ws, reg2, config, off, fresh_gateway, operation_id="op-h5-restart"
        )
        assert resumed["failed"] == {}
        assert resumed["possiblyPublic"] is False
        assert fresh_gateway.apply_calls == ["demo"]
        assert len(failing.apply_calls) == applied_before  # 旧进程对象不再被调用
        assert load_config(ws).visibility.outlet.enabled is False
        assert get_instance_state(reg2, "demo")["public_mode"] is None
    finally:
        reg2.close()


def test_w01_1_h5_different_params_same_operation_id_rejected(env) -> None:
    from local_webpage_access.visibility_policy import VisibilityConflictError

    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    gateway = _H5Gateway()
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="op-h5-conflict")
    assert "demo" in first["failed"]
    before = list(gateway.apply_calls)
    with pytest.raises(VisibilityConflictError):
        _h5_disable(
            ws,
            reg,
            config,
            off,
            gateway,
            operation_id="op-h5-conflict",
            digest="different-preview-digest",
        )
    with pytest.raises(VisibilityConflictError):
        _h5_disable(
            ws,
            reg,
            config,
            off,
            gateway,
            operation_id="op-h5-conflict",
            confirmed=False,
        )
    assert gateway.apply_calls == before
    assert load_config(ws).visibility.outlet.enabled is False


def test_w01_1_h5_listener_verification_failure_keeps_pending_until_confirmed(env) -> None:
    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    gateway = _H5Gateway()
    gateway.open_hosts = {"127.0.0.1"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="op-h5-listener")
    assert first["failed"].keys() == {"blog"}
    assert "核实关闭" in first["failed"]["blog"]
    assert first["possiblyPublic"] is True
    assert any(
        item["instance_id"] == "blog"
        for item in first["cleanup"]["pending"] + first["cleanup"]["listeners"]
    )
    assert first["cleanup"]["complete"] is False
    assert load_config(ws).visibility.outlet.enabled is False
    assert any(
        g["status"] in ("pending", "active", "revoking")
        for g in list_grants(reg, instance_id="blog")
        if g["scope"] == "public"
    )

    gateway.open_hosts.clear()
    before_apply = list(gateway.apply_calls)
    before_listeners = len(gateway.listener_calls)
    retry = _h5_disable(
        ws, reg, config, off, gateway, operation_id="op-h5-listener"
    )
    added = gateway.apply_calls[len(before_apply):]
    assert added == ["blog"]  # 只重试未核实的 blog，不重复撤回 demo
    assert retry["failed"] == {}
    assert retry["possiblyPublic"] is False
    assert retry["cleanup"]["complete"] is True
    assert retry["cleanup"]["listeners"] == []
    assert retry["cleanup"]["pending"] == []
    assert len(gateway.listener_calls) > before_listeners  # 重新核实旧监听
    from local_webpage_access.visibility_store import get_operation

    assert get_operation(reg, "op-h5-listener")["status"] == "succeeded"


def test_w01_1_h5_reauthorized_new_generation_untouched_by_old_task(env) -> None:
    from local_webpage_access.visibility_store import get_operation

    ws, reg, config, off = _h5_prepare_two_public_entries(env, _H5Gateway())
    gateway = _H5Gateway()
    gateway.fail_apply_instances = {"demo"}
    first = _h5_disable(ws, reg, config, off, gateway, operation_id="op-h5-gen")
    assert "demo" in first["failed"]
    # 模拟 demo 在同一端点被重新授权为新代次：身份轮换 + 新公网授权记录
    old_grant = reg._fetchone(
        "SELECT * FROM visibility_grants WHERE instance_id = ? AND scope = 'public' "
        "ORDER BY created_at DESC LIMIT 1",
        ("demo",),
    )
    assert old_grant is not None
    new_identity = "new-generation-identity-h5"
    with reg.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET identity = ?, updated_at = ? "
            "WHERE instance_id = ?",
            (new_identity, "2027-01-01T00:00:00Z", "demo"),
        )
        row = dict(old_grant)
        row["grant_id"] = "grant-new-generation-h5"
        row["instance_identity"] = new_identity
        row["status"] = "active"
        cols = ", ".join(row.keys())
        placeholders = ", ".join("?" for _ in row)
        tx.execute(
            f"INSERT INTO visibility_grants ({cols}) VALUES ({placeholders})",
            tuple(row.values()),
        )
    before = list(gateway.apply_calls)
    gateway.fail_apply_instances.clear()
    retry = _h5_disable(ws, reg, config, off, gateway, operation_id="op-h5-gen")
    assert gateway.apply_calls == before, "旧任务不得触碰重新授权的新代次入口"
    assert "demo" in retry.get("superseded", [])
    assert retry["failed"] == {}
    # 新身份与新授权记录保持原样，出口保持关闭
    assert get_instance_state(reg, "demo")["identity"] == new_identity
    new_grant = reg._fetchone(
        "SELECT status FROM visibility_grants WHERE grant_id = ?",
        ("grant-new-generation-h5",),
    )
    assert new_grant is not None and new_grant["status"] == "active"
    assert load_config(ws).visibility.outlet.enabled is False
    assert get_operation(reg, "op-h5-gen")["status"] == "succeeded"
