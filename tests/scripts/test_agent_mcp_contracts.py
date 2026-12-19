"""Agent HTTP API / MCP 协议与桥接 / 可见范围 Agent 约束真实入口契约测试。

覆盖：
- ``local_webpage_access.mcp`` 惰性导出（``__getattr__``）
- ``local_webpage_access.mcp.server`` 进程内 lowlevel Server 全部 handler、指南资源与 ``run_stdio_server``
- ``local_webpage_access.mcp.client_bridge`` 路由编码、HTTP 错误映射、token 缺失、非 dict 响应与只读 DB 故障兜底
- ``local_webpage_access.agent.http_api`` 真实 FastAPI ``TestClient`` 契约（分页/限流/非法 JSON/可见范围别名/生命周期/取消/错误脱敏）
- ``local_webpage_access.visibility_agent`` 预览摘要生命周期、确认通道校验与全动作分发分支
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sqlite3
import time
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from local_webpage_access.agent.contracts import (
    TOOL_SPECS,
    AgentErrorCode,
    CancelResult,
    OperationAccepted,
    OperationStatus,
)
from local_webpage_access.config import Config
from local_webpage_access.errors import LwaError
from local_webpage_access.init_workspace import init_workspace
from local_webpage_access.manager_api import create_app, ensure_token
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry


@pytest.fixture()
def agent_workspace(tmp_path: Path) -> Workspace:
    root = tmp_path / "ws"
    init_workspace(root, static_gateway="builtin", start_manager=False)
    return Workspace(root)


# ---- 1. mcp/__init__.py & mcp/server.py 进程内真实协议入口 ----------------------


def test_mcp_package_lazy_exports_and_missing_attr() -> None:
    import local_webpage_access.mcp as mcp_pkg
    from local_webpage_access.mcp.client_bridge import AgentBridge
    from local_webpage_access.mcp.server import build_server, run_stdio_server

    assert mcp_pkg.AgentBridge is AgentBridge
    assert mcp_pkg.build_server is build_server
    assert mcp_pkg.run_stdio_server is run_stdio_server
    with pytest.raises(AttributeError, match="no_such_symbol"):
        getattr(mcp_pkg, "no_such_symbol")


def test_mcp_server_in_process_handlers_and_stdio_runner(
    monkeypatch: pytest.MonkeyPatch, agent_workspace: Workspace
) -> None:
    import importlib.resources

    from mcp import types
    from mcp.server.lowlevel import Server

    from local_webpage_access.mcp import server as mcp_server
    from local_webpage_access.mcp.client_bridge import AgentBridge

    server = mcp_server.build_server(agent_workspace)

    # tools/list
    list_tools_entry = server.get_request_handler("tools/list")
    assert list_tools_entry is not None
    tools_res = asyncio.run(list_tools_entry.handler(None, None))
    assert {t.name for t in tools_res.tools} == set(TOOL_SPECS)

    # resources/list & resources/read（全 3 份指南 + 未知 URI）
    list_res_entry = server.get_request_handler("resources/list")
    read_res_entry = server.get_request_handler("resources/read")
    assert list_res_entry is not None and read_res_entry is not None
    resources_res = asyncio.run(list_res_entry.handler(None, None))
    uris = [str(r.uri) for r in resources_res.resources]
    assert set(uris) == {
        "lwa://guide/quickstart",
        "lwa://guide/deploy",
        "lwa://guide/troubleshooting",
    }
    for uri in uris:
        content_res = asyncio.run(
            read_res_entry.handler(None, types.ReadResourceRequestParams(uri=uri))
        )
        assert content_res.contents[0].text
        assert "{{PRODUCT_VERSION}}" not in content_res.contents[0].text

    with pytest.raises(ValueError, match="未知资源"):
        asyncio.run(
            read_res_entry.handler(
                None, types.ReadResourceRequestParams(uri="lwa://guide/unknown")
            )
        )

    # _read_guide：覆盖含与不含 {{PRODUCT_VERSION}} 两个分支
    class _FakeGuideRef:
        def __init__(self, text: str) -> None:
            self._text = text

        def joinpath(self, _name: str) -> _FakeGuideRef:
            return self

        def read_text(self, encoding: str = "utf-8") -> str:  # noqa: ARG002
            return self._text

    monkeypatch.setattr(
        importlib.resources, "files", lambda _pkg: _FakeGuideRef("ver={{PRODUCT_VERSION}}")
    )
    rendered = mcp_server._read_guide("quickstart.md")
    assert "{{PRODUCT_VERSION}}" not in rendered and rendered.startswith("ver=")

    monkeypatch.setattr(importlib.resources, "files", lambda _pkg: _FakeGuideRef("plain guide"))
    assert mcp_server._read_guide("quickstart.md") == "plain guide"

    # tools/call：成功、业务错误、非 dict arguments
    call_entry = server.get_request_handler("tools/call")
    assert call_entry is not None

    monkeypatch.setattr(
        AgentBridge, "call_tool", lambda self, name, args: ({"ok": True, "echo": args}, None)
    )
    ok_res = asyncio.run(
        call_entry.handler(
            None, types.CallToolRequestParams(name="lwa_get_capabilities", arguments=None)
        )
    )
    assert not ok_res.is_error
    assert ok_res.structured_content == {"ok": True, "echo": {}}

    monkeypatch.setattr(
        AgentBridge,
        "call_tool",
        lambda self, name, args: (
            None,
            {"code": "busy", "message": "busy", "retryable": True},
        ),
    )
    err_res = asyncio.run(
        call_entry.handler(
            None, types.CallToolRequestParams(name="lwa_get_capabilities", arguments={})
        )
    )
    assert err_res.is_error is True
    assert json.loads(err_res.content[0].text)["error"]["code"] == "busy"

    # run_stdio_server / _run_stdio（mock stdio_server 与 Server.run）
    import mcp.server.stdio as mcp_stdio

    ran: list[tuple[Any, Any]] = []

    @contextlib.asynccontextmanager
    async def fake_stdio_server():
        yield ("r-stream", "w-stream")

    async def fake_run(self, read, write, _opts):  # noqa: ARG001
        ran.append((read, write))

    monkeypatch.setattr(mcp_stdio, "stdio_server", fake_stdio_server)
    monkeypatch.setattr(Server, "run", fake_run)
    mcp_server.run_stdio_server(agent_workspace)
    assert ran == [("r-stream", "w-stream")]


# ---- 2. mcp/client_bridge.py 全路径与错误映射 ---------------------------------


def test_agent_bridge_error_mapping_and_edge_cases(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from local_webpage_access.mcp import client_bridge as cb
    from local_webpage_access.registry import Registry as RealRegistry

    # urlopen_direct 直接委托给 _DIRECT_NO_REDIRECT_OPENER.open
    opened: list[tuple[Any, Any]] = []
    monkeypatch.setattr(
        cb._DIRECT_NO_REDIRECT_OPENER,
        "open",
        lambda url, timeout=None: (opened.append((url, timeout)), "resp")[1],
    )
    assert cb.urlopen_direct("http://127.0.0.1/ping", timeout=3.0) == "resp"
    assert opened == [("http://127.0.0.1/ping", 3.0)]

    # 尚无 db 的工作区：_local_workspace_id -> None；_check_workspace_id 放行
    ws_root = tmp_path / "bare"
    ws_root.mkdir()
    (ws_root / "local-web.yml").write_text("managerPort: 17899\n", encoding="utf-8")
    ws = Workspace(ws_root)
    bridge = cb.AgentBridge(ws)
    assert bridge._local_workspace_id() is None
    assert bridge._check_workspace_id({"workspaceId": "any"}) is None

    # db 存在但 open_readonly 抛 LwaError / conn.execute 抛 sqlite3.Error
    ws.ensure_workspace_dirs()
    ws.db_path.write_bytes(b"")
    monkeypatch.setattr(
        RealRegistry, "open_readonly", lambda self: (_ for _ in ()).throw(LwaError("bad db"))
    )
    assert bridge._local_workspace_id() is None

    class _BadConn:
        def execute(self, *_a, **_k):
            raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(
        RealRegistry, "open_readonly", lambda self: setattr(self, "_conn", _BadConn())
    )
    monkeypatch.setattr(RealRegistry, "close", lambda self: None)
    assert bridge._local_workspace_id() is None
    monkeypatch.undo()

    # _map_http_error：非 JSON / 非 dict JSON / 未知 code JSON 按状态码归类
    for status, body_bytes, expected_code in (
        (401, b"not json", "unauthenticated"),
        (403, b"[]", "permission_denied"),
        (429, json.dumps({"error": {"code": "unknown_code"}}).encode(), "busy"),
        (502, b"bad gateway", "manager_unavailable"),
        (400, b"bad request", "needs_input"),
    ):
        exc = urllib.error.HTTPError(
            "http://127.0.0.1/x", status, "Reason", hdrs=None, fp=io.BytesIO(body_bytes)
        )
        mapped = bridge._map_http_error(exc)
        assert mapped["code"] == expected_code

    # 未知工具名
    res, err = bridge.call_tool("lwa_does_not_exist", {})
    assert res is None and err is not None and err["code"] == "needs_input"
    assert "knownTools" in err["detail"]

    # manager 在线但 token 缺失
    monkeypatch.setattr("local_webpage_access.manager_service.is_running", lambda *_a: True)
    monkeypatch.setattr("local_webpage_access.manager_api.read_agent_token", lambda _w: None)
    monkeypatch.setattr("local_webpage_access.manager_api.read_token", lambda _w: None)
    res, err = bridge.call_tool("lwa_get_capabilities", {})
    assert res is None and err is not None and err["code"] == "manager_unavailable"
    assert "token" in err["message"]

    # POST 请求体 + 路径参数编码 + query 参数 + 网络异常 + 非 dict 响应
    monkeypatch.setattr("local_webpage_access.manager_api.read_agent_token", lambda _w: "ag-tok")
    captured: list[Any] = []

    class _RawResp:
        def __init__(self, payload: Any) -> None:
            self._payload = payload

        def read(self) -> bytes:
            return json.dumps(self._payload).encode("utf-8")

        def __enter__(self) -> _RawResp:
            return self

        def __exit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(
        cb,
        "urlopen_direct",
        lambda req, *, timeout=None: (captured.append((req, timeout)), _RawResp({"ok": True}))[1],
    )
    res, err = bridge.call_tool(
        "lwa_start_instance",
        {"instanceId": "demo/1", "expectedRevision": 2, "idempotencyKey": "k1"},
    )
    assert err is None and res == {"ok": True}
    req, _timeout = captured[-1]
    assert req.get_method() == "POST"
    assert "/instances/demo%2F1/start" in req.full_url
    assert req.headers["Content-type"] == "application/json"
    assert json.loads(req.data.decode("utf-8"))["expectedRevision"] == 2

    res, err = bridge.call_tool("lwa_get_logs", {"instanceId": "demo", "limit": 10})
    assert err is None
    assert "instanceId=demo" in captured[-1][0].full_url
    assert "limit=10" in captured[-1][0].full_url

    # URLError -> manager_unavailable
    monkeypatch.setattr(
        cb,
        "urlopen_direct",
        lambda req, *, timeout=None: (_ for _ in ()).throw(urllib.error.URLError("refused")),
    )
    res, err = bridge.call_tool("lwa_get_capabilities", {})
    assert res is None and err is not None and err["code"] == "manager_unavailable"

    # 非 dict JSON（如 list）-> manager_unavailable
    monkeypatch.setattr(cb, "urlopen_direct", lambda req, *, timeout=None: _RawResp([1, 2]))
    res, err = bridge.call_tool("lwa_get_capabilities", {})
    assert res is None and err is not None and err["code"] == "manager_unavailable"
    assert "非 JSON 对象" in err["message"]


# ---- 3. agent/http_api.py 真实 FastAPI TestClient 入口契约 --------------------


def test_agent_http_api_error_helpers_and_routes(
    monkeypatch: pytest.MonkeyPatch, agent_workspace: Workspace
) -> None:
    from local_webpage_access.agent import http_api
    from local_webpage_access.agent.operations import AgentOperationService
    from local_webpage_access.agent.service import AgentServiceError
    from local_webpage_access.config import load_config

    # agent_error_payload 脱敏 extra + agent_error_response 未知 code & retryAfterMs
    payload = http_api.agent_error_payload(
        AgentErrorCode.busy,
        "busy",
        detail={"secretToken": "tok-1"},
        extraNote="Bearer super-secret-token",
    )
    assert payload["error"]["code"] == "busy"
    assert "super-secret-token" not in json.dumps(payload)

    resp = http_api.agent_error_response(
        AgentServiceError("bad", code="not_a_known_code", retryAfterMs=1500)
    )
    assert resp.status_code == 422
    parsed = json.loads(resp.body.decode("utf-8"))
    assert parsed["error"]["code"] == "needs_input"
    assert parsed["error"]["retryAfterMs"] == 1500

    # 启动真实 FastAPI app + TestClient（回环地址 + 有效管理令牌）
    reg = Registry(agent_workspace.db_path)
    reg.open()
    try:
        token = ensure_token(agent_workspace)
        app = create_app(agent_workspace, load_config(agent_workspace), reg, token=token)
        client = TestClient(app, base_url="http://127.0.0.1:17800", client=("127.0.0.1", 54321))
        headers = {"Authorization": f"Bearer {token}"}

        # GET /instances：无 limit、合法 limit、非法 limit
        r1 = client.get("/api/agent/v1/instances", headers=headers)
        assert r1.status_code == 200 and "instances" in r1.json()
        r2 = client.get("/api/agent/v1/instances?limit=5", headers=headers)
        assert r2.status_code == 200
        r3 = client.get("/api/agent/v1/instances?limit=abc", headers=headers)
        assert r3.status_code == 422 and r3.json()["error"]["code"] == "needs_input"

        # GET /visibility/snapshot 别名 与 /instances/{id}/visibility
        r_snap = client.get("/api/agent/v1/visibility/snapshot", headers=headers)
        assert r_snap.status_code == 200 and r_snap.json()["ok"] is True
        r_inst_vis = client.get("/api/agent/v1/instances/missing-id/visibility", headers=headers)
        assert r_inst_vis.status_code == 404
        assert r_inst_vis.json()["error"]["code"] == "not_found"

        # POST /visibility/preview 非法 JSON 体 -> 422
        r_bad_json = client.post(
            "/api/agent/v1/visibility/preview",
            headers={**headers, "Content-Type": "application/json"},
            content=b"{not-valid-json",
        )
        assert r_bad_json.status_code == 422
        assert r_bad_json.json()["error"]["code"] == "needs_input"

        # GET /logs 带 limit 与非法 limit
        r_logs_bad = client.get("/api/agent/v1/logs?instanceId=demo&limit=xyz", headers=headers)
        assert r_logs_bad.status_code == 422
        r_logs = client.get("/api/agent/v1/logs?instanceId=no-such-inst&limit=10", headers=headers)
        assert r_logs.status_code == 422 and "error" in r_logs.json()

        # 生命周期 stop / restart / rebuild 与 cancel_operation（mock 操作受理，避免真实子进程）
        submitted: list[tuple[str, str]] = []

        def fake_submit(self, action, parsed_input):  # noqa: ARG001
            submitted.append((action.value, parsed_input.instanceId))
            return OperationAccepted(
                operationId=f"op-{action.value}",
                status=OperationStatus.queued,
                instanceId=parsed_input.instanceId,
            )

        def fake_cancel(self, op_id: str):  # noqa: ARG001
            return CancelResult(operationId=op_id, status=OperationStatus.cancelled)

        monkeypatch.setattr(AgentOperationService, "submit_lifecycle", fake_submit)
        monkeypatch.setattr(AgentOperationService, "cancel_operation", fake_cancel)

        for action in ("stop", "restart", "rebuild"):
            r_act = client.post(
                f"/api/agent/v1/instances/demo/{action}",
                headers=headers,
                json={"instanceId": "demo", "expectedRevision": 1, "idempotencyKey": f"k-{action}"},
            )
            assert r_act.status_code == 202
            assert r_act.json()["operationId"] == f"op-{action}"
        assert submitted == [("stop", "demo"), ("restart", "demo"), ("rebuild", "demo")]

        r_cancel = client.post("/api/agent/v1/operations/op-123/cancel", headers=headers)
        assert r_cancel.status_code == 200
        assert r_cancel.json() == {"operationId": "op-123", "status": "cancelled"}
    finally:
        reg.close()


# ---- 4. visibility_agent.py 确认闸门、预览摘要缓存与动作全分支 ----------------


def test_visibility_agent_confirmation_and_grant_lifecycle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from local_webpage_access import visibility_agent as va

    # _preview_scope
    assert va._preview_scope(SimpleNamespace(root=tmp_path), None) == str(tmp_path)
    assert va._preview_scope(SimpleNamespace(root=tmp_path), "/explicit") == "/explicit"

    # _register_preview_grant / _assert_preview_grant / _consume_preview_grant 边界与清理
    assert va._register_preview_grant("scope", None) is None
    with pytest.raises(va.AgentVisibilityConfirmationError) as exc:
        va._assert_preview_grant("scope", None)
    assert exc.value.code == "missing_confirmation"
    va._consume_preview_grant("")

    orig_grants = dict(va._PREVIEW_GRANTS)
    orig_consumed = set(va._CONSUMED_PREVIEWS)
    try:
        # 构造 >2048 条记录（含过期和未过期），触发清理分支
        now = time.time()
        va._PREVIEW_GRANTS.clear()
        for i in range(2048):
            va._PREVIEW_GRANTS[f"old-{i}"] = (now - 10 if i < 2040 else now + 300, "scope")
        va._register_preview_grant("scope", "fresh-digest")
        assert "fresh-digest" in va._PREVIEW_GRANTS
        assert "old-0" not in va._PREVIEW_GRANTS
        assert "old-2045" in va._PREVIEW_GRANTS

        # 构造 >4096 已消费集合，触发清空分支
        va._CONSUMED_PREVIEWS.clear()
        va._CONSUMED_PREVIEWS.update(f"c-{i}" for i in range(4097))
        va._consume_preview_grant("fresh-digest")
        assert len(va._CONSUMED_PREVIEWS) == 0
    finally:
        va._PREVIEW_GRANTS.clear()
        va._PREVIEW_GRANTS.update(orig_grants)
        va._CONSUMED_PREVIEWS.clear()
        va._CONSUMED_PREVIEWS.update(orig_consumed)

    # validate_agent_confirmation 未覆盖的拒绝分支
    assert va.validate_agent_confirmation("bad-type")["code"] == "invalid_confirmation_context"  # type: ignore[arg-type]
    assert (
        va.validate_agent_confirmation(va.ConfirmationContext(channel="none"))["code"]
        == "confirmation_channel_unavailable"
    )
    assert (
        va.validate_agent_confirmation(
            va.ConfirmationContext(
                channel="local_trusted",
                trusted_local=1,  # type: ignore[arg-type]
                operator_kind="maintainer",
                token_valid=True,
                request_source="127.0.0.1",
                loopback=True,
            )
        )["code"]
        == "invalid_confirmation_context"
    )
    assert (
        va.validate_agent_confirmation(
            va.ConfirmationContext(
                channel="local_trusted",
                trusted_local=True,
                operator_kind="maintainer",
                token_valid=True,
                request_source="   ",
                loopback=True,
            )
        )["code"]
        == "missing_request_source"
    )

    # _is_loopback_source：空串、IPv4-mapped 回环与非回环
    assert va._is_loopback_source("") is False
    assert va._is_loopback_source("::ffff:127.0.0.1") is True
    assert va._is_loopback_source("::ffff:192.168.1.10") is False


def test_visibility_agent_preview_and_apply_all_actions(
    monkeypatch: pytest.MonkeyPatch, agent_workspace: Workspace
) -> None:
    from local_webpage_access import visibility_agent as va
    from local_webpage_access import visibility_manager as vm
    from local_webpage_access import visibility_publish as vp
    from local_webpage_access import visibility_store as vs
    from local_webpage_access.config import load_config
    from local_webpage_access.visibility_policy import VisibilityBlockedError

    cfg = load_config(agent_workspace)
    reg = Registry(agent_workspace.db_path)
    reg.open()
    trusted = va.ConfirmationContext(
        channel="local_trusted",
        trusted_local=True,
        operator_kind="maintainer",
        token_valid=True,
        request_source="127.0.0.1",
        loopback=True,
    )
    dummy_gw = SimpleNamespace()
    called: list[str] = []

    try:
        # _instance_target_policy：public_mode 存在但无 grant / grant 缺端口
        monkeypatch.setattr(
            vs,
            "get_instance_state",
            lambda _r, _id: {"private_scope": ["lan"], "public_mode": "direct", "identity": "id-1"},
        )
        monkeypatch.setattr(vs, "list_grants", lambda _r, **_k: [])
        pol, binding = va._instance_target_policy(
            reg, "inst-1", private=None, lan_networks=None, preserve_public=True
        )
        assert pol.public is None and binding is None

        monkeypatch.setattr(
            vs,
            "list_grants",
            lambda _r, **_k: [
                {
                    "scope": "public",
                    "status": "active",
                    "instance_identity": "id-1",
                    "public_mode": "direct",
                    "listen_host": "0.0.0.0",
                    "listen_port": None,
                }
            ],
        )
        pol2, binding2 = va._instance_target_policy(
            reg, "inst-1", private=None, lan_networks=None, preserve_public=True
        )
        assert pol2.public is None and binding2 is None

        # stub 下层 preview/apply 函数，覆盖全动作分发与参数校验
        monkeypatch.setattr(
            vp,
            "preview_outlet_change",
            lambda *a, **k: (called.append("prev:outlet"), {"confirmation_digest": "d-outlet"})[1],
        )
        monkeypatch.setattr(
            vp,
            "preview_revoke_public",
            lambda *a, **k: (called.append("prev:revoke"), {"confirmation_digest": "d-revoke"})[1],
        )
        monkeypatch.setattr(
            vm,
            "preview_management_change",
            lambda *a, **k: (called.append("prev:mgmt"), {"confirmation_digest": "d-mgmt"})[1],
        )
        monkeypatch.setattr(
            vp,
            "apply_outlet_change",
            lambda *a, **k: (called.append("apply:outlet"), {"ok": True})[1],
        )
        monkeypatch.setattr(
            vp,
            "apply_publish",
            lambda *a, **k: (called.append("apply:publish"), {"ok": True})[1],
        )
        monkeypatch.setattr(
            vp,
            "revoke_public_instance",
            lambda *a, **k: (called.append("apply:revoke"), {"ok": True})[1],
        )
        monkeypatch.setattr(
            vm,
            "apply_application_default_change",
            lambda *a, **k: (called.append("apply:defaults"), {"ok": True})[1],
        )
        monkeypatch.setattr(
            vm,
            "apply_management_change",
            lambda *a, **k: (called.append("apply:mgmt"), {"ok": True})[1],
        )

        # preview 参数校验失败分支
        with pytest.raises(ValueError, match="enabled"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="outlet", enabled=None)
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="set-private")
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="publish")
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="revoke")
        with pytest.raises(ValueError, match="private"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="defaults", private=None)
        with pytest.raises(VisibilityBlockedError):
            va.agent_visibility_preview(
                agent_workspace, Config(visibility=None), reg, action="management"
            )
        with pytest.raises(ValueError, match="未知可见范围预览动作"):
            va.agent_visibility_preview(agent_workspace, cfg, reg, action="bogus")

        # preview 成功路径
        p_out = va.agent_visibility_preview(
            agent_workspace, cfg, reg, action="outlet", enabled=True, gateway=dummy_gw
        )
        p_rev = va.agent_visibility_preview(
            agent_workspace, cfg, reg, action="revoke", instance_id="inst-1", gateway=dummy_gw
        )
        p_mgmt = va.agent_visibility_preview(
            agent_workspace, cfg, reg, action="management", mode="local", gateway=dummy_gw
        )
        assert p_out["ok"] and p_rev["ok"] and p_mgmt["ok"]

        def _grant(tag: str) -> str:
            digest = f"dg-{tag}"
            va._register_preview_grant(str(agent_workspace.root), digest)
            return digest

        # apply 参数校验失败分支
        with pytest.raises(ValueError, match="enabled"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="outlet", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e1"), enabled=None, gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="set-private", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e2"), gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="publish", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e3"), gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="mode"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="publish", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e4"), instance_id="inst-1", gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="instance_id"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="revoke", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e5"), gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="private"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="defaults", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e6"), private=None, gateway=dummy_gw,
            )
        with pytest.raises(VisibilityBlockedError):
            va.agent_visibility_apply(
                agent_workspace, Config(visibility=None), reg, action="management",
                confirmation=trusted, confirmed=True, preview_digest=_grant("e7"), gateway=dummy_gw,
            )
        with pytest.raises(ValueError, match="未知可见范围写入动作"):
            va.agent_visibility_apply(
                agent_workspace, cfg, reg, action="bogus", confirmation=trusted,
                confirmed=True, preview_digest=_grant("e8"), gateway=dummy_gw,
            )

        # apply 全动作成功路径（含 set-private 保留公网绑定走 apply_publish）
        monkeypatch.setattr(
            vs,
            "list_grants",
            lambda _r, **_k: [
                {
                    "scope": "public",
                    "status": "active",
                    "instance_identity": "id-1",
                    "public_mode": "direct",
                    "protocol": "http",
                    "address_family": "ipv4",
                    "listen_host": "203.0.113.10",
                    "listen_port": 19999,
                }
            ],
        )
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="outlet", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a1"), enabled=True, gateway=dummy_gw,
        )["ok"]
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="set-private", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a2"), instance_id="inst-1",
            private=["lan"], gateway=dummy_gw,
        )["ok"]
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="publish", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a3"), instance_id="inst-1",
            mode="direct", listen_host="203.0.113.10", listen_port=19999, gateway=dummy_gw,
        )["ok"]
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="revoke", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a4"), instance_id="inst-1", gateway=dummy_gw,
        )["ok"]
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="defaults", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a5"), private=["lan"], gateway=dummy_gw,
        )["ok"]
        assert va.agent_visibility_apply(
            agent_workspace, cfg, reg, action="management", confirmation=trusted,
            confirmed=True, preview_digest=_grant("a6"), mode="local", gateway=dummy_gw,
        )["ok"]
        assert called == [
            "prev:outlet",
            "prev:revoke",
            "prev:mgmt",
            "apply:outlet",
            "apply:publish",
            "apply:publish",
            "apply:revoke",
            "apply:defaults",
            "apply:mgmt",
        ]
    finally:
        reg.close()
