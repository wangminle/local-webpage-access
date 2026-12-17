"""W07.08 / W08.06 / W10：access CLI 预览确认、JSON、退出码与只读查询测试。"""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest
from typer.testing import CliRunner

from local_webpage_access.cli import app
from local_webpage_access.cli import access as access_cli
from local_webpage_access.config import new_workspace_config_text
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
from local_webpage_access.visibility_store import ensure_instance_identity, get_instance_state


@pytest.fixture(autouse=True)
def isolated_host_ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))


class FakeGateway:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.applied: list[dict] = []
        self.verified: list[dict] = []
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
        return {"ok": True}

    def rollback_visibility(self, plan: dict) -> None:
        return None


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