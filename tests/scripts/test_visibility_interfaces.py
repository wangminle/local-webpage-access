"""W10.03 / W10.05：管理 API 可见范围接口闭环与来源守卫测试。"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.config import load_config
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.manager_visibility_routes import (
    visibility_error_code,
    visibility_error_status,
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
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
)
from local_webpage_access.visibility_store import ensure_instance_identity, get_instance_state


class FakeGateway:
    def __init__(self) -> None:
        self.applied: list[dict] = []
        self._lock = threading.Lock()

    def apply_visibility(self, plan: dict) -> dict:
        with self._lock:
            self.applied.append(plan)
        return {"applied": True, "operation_id": plan.get("operation_id")}

    def verify_visibility(self, plan: dict, result: dict) -> dict:
        return {"ok": True}

    def rollback_visibility(self, plan: dict) -> None:
        return None

    def apply_management_route(self, *, target_policy=None) -> dict:
        scope = getattr(target_policy, "scope", None) or (target_policy or {}).get("scope", "local")
        self.applied.append({"kind": "management", "scope": scope})
        return {
            "applied": True,
            "newEntryVerified": True,
            "oldEntryCleanup": "verified_removed",
            "planDigest": "fake",
        }


def _api_state(ws: Workspace, iid: str = "demo") -> dict | None:
    reg = Registry(ws.db_path)
    reg.open()
    try:
        return get_instance_state(reg, iid)
    finally:
        reg.close()


@pytest.fixture()
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))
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
    gateway = FakeGateway()

    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: gateway)
    with TestClient(
        app,
        client=("127.0.0.1", 45678),
        base_url="http://127.0.0.1:17800",
        headers={"Origin": "http://127.0.0.1:17800"},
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
    assert doctor["overall"] == "unknown"
    assert any(
        item["status"] == "unknown" for item in doctor["checks"]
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
    assert res.status_code == 400 and res.json()["ok"] is False
    res = client.post(
        "/api/visibility/defaults/apply",
        json={"private": ["lan", "tailscale"], "previewDigest": "stale"},
    )
    assert res.status_code == 400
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
    assert res.status_code == 400
    res = client.post(
        "/api/visibility/management/apply",
        json={"target": target, "previewDigest": "stale", "confirmed": True},
    )
    assert res.status_code == 400
    assert ws.config_path.read_bytes() == before

    text = ws.config_path.read_text(encoding="utf-8")
    text = text.replace("gatewayTls: off", "gatewayTls: internal", 1)
    ws.config_path.write_text(text, encoding="utf-8")
    from local_webpage_access.static_gateway import caddy_root_cert_path

    root_cert = caddy_root_cert_path(ws)
    root_cert.parent.mkdir(parents=True, exist_ok=True)
    root_cert.write_text("test CA presence marker", encoding="utf-8")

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
    assert res.status_code in (400, 409)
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
    assert res.status_code in (400, 409)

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
    assert res.status_code in (200, 400, 409)
    # 只要状态被改变，stale_digest 就不能再应用为旧目标之外的其它目标；
    # 明确验证过期摘要不会把策略改回 lan 以外或绕过摘要校验。
    state_before = _api_state(ws)["private_scope"]
    res = client.post(
        "/api/visibility/instances/demo/apply",
        json={"private": ["tailscale"], "previewDigest": stale_digest, "confirmed": True},
    )
    assert res.status_code in (400, 409)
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

    ok = tmp_path / "ok-ws"
    init_workspace(
        ok,
        start_manager=False,
        management_scope="lan",
        management_networks=["192.168.1.0/24", "10.0.0.5/32"],
        application_default_private=["lan", "tailscale"],
    )
    cfg = load_config(Workspace(ok))
    assert cfg.visibility.management.scope == "lan"
    assert cfg.visibility.management.networks == ["192.168.1.0/24", "10.0.0.5/32"]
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
