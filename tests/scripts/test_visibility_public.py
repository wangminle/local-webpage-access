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


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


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
    result = revoke_public_instance(
        reg, "demo", preview_digest=revoke_preview["confirmation_digest"], confirmed=True,
        gateway=gateway, config=config,
    )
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