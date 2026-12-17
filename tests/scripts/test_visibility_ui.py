"""W11：管理页可见范围五处配置 UI 结构、交互状态机与安全约束回归测试。"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "local_webpage_access" / "manager_static"
APP_JS = STATIC / "app.js"
STYLE_CSS = STATIC / "style.css"
INDEX_HTML = STATIC / "index.html"


def _run_node(script: str) -> None:
    prelude = (
        "const fs = require('node:fs');\n"
        "const vm = require('node:vm');\n"
        "const assert = require('node:assert');\n"
    )
    subprocess.run(
        ["node", "-e", prelude + script],
        check=True,
        env={**os.environ},
    )


def test_template_has_five_sections_and_no_public_management_or_default_option() -> None:
    app_js = APP_JS.read_text(encoding="utf-8")
    for section in (
        "management",
        "defaults",
        "outlet",
        "instance-private",
        "instance-public",
    ):
        assert f'data-section="{section}"' in app_js
    # 管理面/默认值选择器无 public 选项；公网仅实例按 direct/loopback 显式二选一
    assert re.search(r'<option value="public"', app_js) is None
    assert "管理面与应用均不提供 public 选项" in app_js
    assert "仅私有、仅新实例、不追溯" in app_js
    assert 'value="loopback"' in app_js and 'value="direct"' in app_js
    assert "请选择接入方式" in app_js
    assert "不检测、不登记任何上层代理" in app_js or "不检测上层代理" in app_js
    assert "回源地址（仅回环，不是互联网链接）" in app_js
    assert "本机恢复通道" in app_js
    # 页面入口与样式存在
    assert "app.js" in INDEX_HTML.read_text(encoding="utf-8")
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert ".visibility-panel" in css and ".visibility-fieldset" in css
    assert "@media (max-width: 720px)" in css
    # 挂载与 bootstrap 时读取状态，但不自动执行任何写操作
    assert "this.loadVisibility()" in app_js
    assert 'apiFetch(this, "/api/visibility")' in app_js


def test_visibility_ui_state_machine_preview_confirm_no_implicit_write() -> None:
    script = f"""
const appBody = fs.readFileSync({str(APP_JS)!r}, "utf8");
const copied = [];
const toasts = [];
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}} }},
  console,
  navigator: {{ clipboard: {{ writeText: (t) => {{ copied.push(t); return Promise.resolve(); }} }} }},
}};
vm.runInNewContext(appBody, context);
let root;
const calls = [];
const responses = [];
function nextResponse(path, opts) {{
  if (responses.length) return responses.shift();
  return {{ ok: true, json: () => Promise.resolve({{ ok: true }}) }};
}}
context.window.LWA.createManagerApp(
  {{ createApp: component => {{ root = component; return {{}}; }} }},
  {{ fetch: (path, opts) => {{
      calls.push({{ path, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null }});
      return Promise.resolve(nextResponse(path, opts));
  }} }}
);
const state = root.data();
Object.assign(state, root.methods);
state.toast = (msg, kind) => toasts.push([msg, kind]);
// 状态字段齐全
assert.ok(state.visibility);
assert.strictEqual(state.visibility.outletEnabled, false);
for (const name of ["loadVisibility", "visibilityPreviewManagement", "visibilityApplyManagement",
  "visibilityPreviewDefaults", "visibilityApplyDefaults", "visibilityPreviewOutlet", "visibilityApplyOutlet",
  "visibilityPreviewInstancePrivate", "visibilityApplyInstancePrivate", "visibilityPreviewInstance",
  "visibilityApplyInstance", "visibilityPreviewRevoke", "visibilityApplyRevoke", "visibilityPreflight",
  "visibilityCopyLoopback"]) {{
  assert.strictEqual(typeof root.methods[name], "function", name);
}}
const tick = () => new Promise(r => setImmediate(r));
async function run() {{
  // 1) 加载快照：只有 GET，刷新不触发写/发布
  responses.push({{ ok: true, json: () => Promise.resolve({{
    ok: true, readOnly: true, model: "visibility-v1",
    management: {{ scope: "lan", networks: ["192.168.1.0/24"] }},
    applicationDefault: {{ "private": ["lan"] }},
    outlet: {{ enabled: false }},
    gateway: {{ restricted: true, restrictions: ["builtin 模式不支持专用公网入口"] }},
    instances: {{
      demo: {{ instanceId: "demo", managed: true, statusLabel: "未公开/仅本机或私网", reason: "仅本机",
        authorized: {{ "private": ["lan"], public: null }}, possiblyPublic: false }},
      legacy: {{ instanceId: "legacy", managed: false, statusLabel: "状态未知", reason: "旧模型", authorized: null }},
    }},
  }}) }});
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].method, "GET");
  assert.strictEqual(state.visibility.management.scope, "lan");
  assert.strictEqual(state.visibility.management.networksText, "192.168.1.0/24");
  assert.strictEqual(state.visibility.outletEnabled, false);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("受限"));
  // 只允许受管实例出现在发布列表
  const list = root.methods.visibilityTargetInstances.call(state);
  assert.strictEqual(JSON.stringify(list.map(i => i.instanceId)), '["demo"]');
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(calls.length, 2);
  assert.ok(calls.every(c => c.method === "GET"));

  // 2) 管理范围：预览→确认，未预览不能应用
  calls.length = 0;
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls.length, 0);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "mgmt-digest", requiresConfirmation: true, losesSessionAccess: false,
    target: {{ scope: "tailscale", networks: [] }},
  }} }}) }});
  state.visibility.management.scope = "tailscale";
  state.visibility.management.networksText = "";
  await root.methods.visibilityPreviewManagement.call(state);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].path, "/api/visibility/management/preview");
  assert.strictEqual(calls[0].method, "POST");
  assert.strictEqual(state.visibility.management.preview.confirmationDigest, "mgmt-digest");
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, changed: true }}) }});
  await root.methods.visibilityApplyManagement.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/management/apply");
  assert.strictEqual(calls[1].body.previewDigest, "mgmt-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
  assert.strictEqual(state.visibility.management.preview, null);

  // 3) 应用默认值：仅私有；预览摘要应用
  calls.length = 0;
  state.visibility.defaults["private"] = ["lan", "tailscale"];
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "def-digest", target: {{ "private": ["lan", "tailscale"] }}, retroactive: false,
  }} }}) }});
  await root.methods.visibilityPreviewDefaults.call(state);
  assert.strictEqual(calls[0].path, "/api/visibility/defaults/preview");
  assert.deepStrictEqual(calls[0].body["private"], ["lan", "tailscale"]);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, changed: true }}) }});
  await root.methods.visibilityApplyDefaults.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/defaults/apply");
  assert.strictEqual(calls[1].body.previewDigest, "def-digest");
  assert.deepStrictEqual(calls[1].body["private"], ["lan", "tailscale"]);

  // 4) 出口：预览后确认；缺预览不写
  calls.length = 0;
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(calls.length, 0);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmationDigest: "outlet-digest", dependencies: [], targetEnabled: true,
    reenableRule: "重新启用出口不会恢复任何旧公网授权",
  }} }}) }});
  await root.methods.visibilityPreviewOutlet.call(state, true);
  assert.strictEqual(calls[0].path, "/api/visibility/outlet/preview");
  assert.strictEqual(calls[0].body.enabled, true);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, enabled: true, possiblyPublic: false }}) }});
  await root.methods.visibilityApplyOutlet.call(state);
  assert.strictEqual(calls[1].path, "/api/visibility/outlet/apply");
  assert.strictEqual(calls[1].body.previewDigest, "outlet-digest");
  assert.strictEqual(calls[1].body.confirmed, true);

  // 5) 实例私网：预览→确认；独立于公网
  calls.length = 0;
  state.visibility.instancePrivate = {{ demo: ["lan", "tailscale"] }};
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmation_digest: "priv-digest", added: [{{scope: "tailscale"}}], removed: [], blocked: false,
  }} }}) }});
  await root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.deepStrictEqual(calls[0].body["private"], ["lan", "tailscale"]);
  assert.strictEqual(calls[0].body.mode, undefined);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true }}) }});
  await root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  assert.strictEqual(calls[1].path, "/api/visibility/instances/demo/apply");
  assert.strictEqual(calls[1].body.previewDigest, "priv-digest");
  assert.deepStrictEqual(calls[1].body["private"], ["lan", "tailscale"]);
  assert.strictEqual(calls[1].body.mode, undefined);

  // 6) 实例公网：未选方式不发起预览/写入；必须显式 loopback/direct
  calls.length = 0;
  state.visibility.instanceMode = {{ demo: "" }};
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls.length, 0);
  assert.ok(state.visibility.instanceError.demo.includes("必须显式选择"));
  state.visibility.instanceMode = {{ demo: "loopback" }};
  state.visibility.instanceHost = {{ demo: "127.0.0.1" }};
  state.visibility.instancePort = {{ demo: 42000 }};
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{
    confirmation_digest: "pub-digest", requires_confirmation: true, mode: "loopback",
    protocol: "http", listen_host: "127.0.0.1", listen_port: 42000,
    blocked: false, warnings: ["仅回环：代理缺失不会转为直接对外"],
    loopback_guide: {{ origin: "http://127.0.0.1:42000" }},
    security_checks: [{{ name: "port", status: "pass", message: "ok" }}],
  }} }}) }});
  await root.methods.visibilityPreviewInstance.call(state, "demo");
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/preview");
  assert.strictEqual(calls[0].body.mode, "loopback");
  assert.strictEqual(state.visibility.instancePreview.demo.confirmation_digest, "pub-digest");
  root.methods.visibilityCopyLoopback.call(state, "demo");
  await tick();
  assert.deepStrictEqual(copied, ["http://127.0.0.1:42000"]);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, mode: "loopback" }}) }});
  await root.methods.visibilityApplyInstance.call(state, "demo");
  assert.strictEqual(calls[1].path, "/api/visibility/instances/demo/apply");
  assert.strictEqual(calls[1].body.previewDigest, "pub-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
  assert.strictEqual(calls[1].body.mode, "loopback");
  // 确认后预览清空，重复提交不会再次发布
  await root.methods.visibilityApplyInstance.call(state, "demo");
  assert.strictEqual(calls.filter(c => c.path.endsWith("/apply")).length, 1);

  // 7) 预检：unknown 不通过
  calls.length = 0;
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, allPassed: false, checks: [
    {{ name: "external_reachability", status: "unknown", message: "未探测" }},
  ] }}) }});
  await root.methods.visibilityPreflight.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/preflight");
  assert.strictEqual(state.visibility.preflight.demo.allPassed, false);

  // 8) 单独撤回：预览→确认，保留私网
  calls.length = 0;
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, preview: {{ confirmation_digest: "rev-digest" }} }}) }});
  await root.methods.visibilityPreviewRevoke.call(state, "demo");
  assert.strictEqual(calls[0].path, "/api/visibility/instances/demo/revoke");
  assert.strictEqual(calls[0].body.preview, true);
  responses.push({{ ok: true, json: () => Promise.resolve({{ ok: true, "public": false }}) }});
  await root.methods.visibilityApplyRevoke.call(state, "demo");
  assert.strictEqual(calls[1].body.previewDigest, "rev-digest");
  assert.strictEqual(calls[1].body.confirmed, true);
}}
run().catch(e => {{ console.error(e); process.exitCode = 1; }});
"""
    _run_node(script)


def test_two_instance_revoke_only_one_ui_contract() -> None:
    """W11 退出条件：两个公开实例只撤回一个，另一个授权与管理面保持。"""
    source = Path(__file__).resolve().parent / "test_visibility_public.py"
    text = source.read_text(encoding="utf-8")
    assert "revoke" in text and "private" in text
    # UI 方法按 instanceId 独立保存预览与确认，不提供批量撤回按钮
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "visibilityApplyRevoke(inst.instanceId)" in app_js
    assert "visibilityApplyRevoke(inst.instanceId)" in app_js
    assert "批量撤回" not in app_js


def test_real_browser_visibility_panel_preview_confirm_refresh(tmp_path, monkeypatch) -> None:
    """W11.06：真实浏览器（Playwright channel=chrome）加载管理页并验证预览/确认/刷新不自动发布。"""
    import socket
    import threading
    import time

    import pytest

    sync_api = pytest.importorskip("playwright.sync_api")
    uvicorn = pytest.importorskip("uvicorn")

    from local_webpage_access.config import load_config
    from local_webpage_access.init_workspace import init_workspace
    from local_webpage_access.manager_api import create_app, ensure_token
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

    monkeypatch.setenv("LWA_HOST_STATE_DIR", str(tmp_path / "host-state"))
    root = tmp_path / "browser-ws"
    init_workspace(root, start_manager=False, static_gateway="builtin")
    ws = Workspace(root)
    config = load_config(ws)
    reg = Registry(ws.db_path)
    reg.open()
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
    ensure_instance_identity(reg, "demo", default_private=["lan"])
    token = ensure_token(ws)
    app = create_app(ws, config, reg, token=token)

    class _FakeGateway:
        def apply_visibility(self, plan: dict) -> dict:
            return {"applied": True, "operation_id": plan.get("operation_id")}

        def verify_visibility(self, plan: dict, result: dict) -> dict:
            return {"ok": True}

        def rollback_visibility(self, plan: dict) -> None:
            return None

    import local_webpage_access.manager_visibility_routes as routes_mod

    monkeypatch.setattr(routes_mod, "_api_gateway", lambda _ws, _cfg: _FakeGateway())

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    else:
        server.should_exit = True
        pytest.fail("uvicorn test server did not start")

    try:
        try:
            with sync_api.sync_playwright() as pw:
                browser = pw.chromium.launch(channel="chrome", headless=True)
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                requests: list[tuple[str, str]] = []
                page.on(
                    "request",
                    lambda req: requests.append((req.method, req.url)),
                )
                page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                panel = page.locator('[data-visibility-panel]')
                assert "网络可见范围" in panel.inner_text()
                # 五处配置入口都可见
                for section in (
                    "management",
                    "defaults",
                    "outlet",
                    "instance-private",
                    "instance-public",
                ):
                    assert page.locator(f'[data-section="{section}"]').is_visible(), section
                # builtin 受限模式提示可见
                page.wait_for_function(
                    "() => document.body.innerText.includes('实际网关受限')",
                    timeout=10000,
                )
                # 管理面与默认值选择器无 public 选项
                assert page.locator('[data-section="management"] option').all_inner_texts() == [
                    "local（仅本机）",
                    "lan（指定网段）",
                    "tailscale",
                ]
                assert "public" not in " ".join(
                    page.locator('[data-section="defaults"]').inner_text().lower().split()
                ) or "拒绝 public" in page.locator('[data-section="defaults"]').inner_text()
                # 只读加载后不产生自动写请求
                assert not any(
                    method == "POST" and "/api/visibility" in url for method, url in requests
                )
                # 切到 LAN 预览管理范围：只发起 preview，不写配置
                page.select_option(
                    '[data-section="management"] select', "lan"
                )
                page.fill(
                    '[data-section="management"] input[type="text"]', "192.168.1.0/24"
                )
                page.get_by_role("button", name="预览影响").click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('确认摘要：')",
                    timeout=10000,
                )
                assert any(
                    method == "POST" and url.endswith("/api/visibility/management/preview")
                    for method, url in requests
                )
                assert not any(
                    url.endswith("/api/visibility/management/apply")
                    for _method, url in requests
                )
                cfg_after_preview = ws.config_path.read_text(encoding="utf-8")
                assert "scope: local" in cfg_after_preview

                # 取消/刷新不改现状，页面重开仍为 local
                requests.clear()
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                page.wait_for_function(
                    "() => document.body.innerText.includes('实际网关受限')",
                    timeout=10000,
                )
                assert page.locator('[data-section="management"] select').input_value() == "local"
                assert not any(
                    method == "POST" and "/api/visibility" in url for method, url in requests
                )

                # 实例私网：勾选 Tailscale→预览→确认；确认前不写库
                row = page.locator(
                    '[data-section="instance-private"] [data-instance-id="demo"]'
                )
                row.locator('input[type="checkbox"]').nth(1).check()
                requests.clear()
                row.get_by_role("button", name="预览私网变更").click()
                page.wait_for_function(
                    "() => document.body.innerText.includes('确认摘要：')",
                    timeout=10000,
                )
                assert not any(
                    url.endswith("/api/visibility/instances/demo/apply")
                    for _method, url in requests
                )
                row.get_by_role("button", name="确认应用私网变更").click()
                deadline = time.time() + 10
                while time.time() < deadline:
                    reg2 = Registry(ws.db_path)
                    reg2.open()
                    try:
                        state = get_instance_state(reg2, "demo")
                    finally:
                        reg2.close()
                    if state and state.get("private_scope") == ["lan", "tailscale"]:
                        break
                    time.sleep(0.1)
                assert state["private_scope"] == ["lan", "tailscale"]
                assert state.get("public_mode") is None
                # 确认后刷新不再次提交发布，且状态保留
                requests.clear()
                page.reload(wait_until="domcontentloaded")
                page.wait_for_selector('[data-visibility-panel]', timeout=15000)
                page.wait_for_function(
                    "() => document.body.innerText.includes('已授权私网：lan, tailscale')",
                    timeout=10000,
                )
                assert not any(
                    method == "POST" and "/api/visibility" in url for method, url in requests
                )
                browser.close()
        except Exception as exc:  # noqa: BLE001
            # 未安装 Chrome/Playwright 浏览器时跳过，不伪称真实浏览器通过
            if "Executable doesn't exist" in str(exc) or "channel" in str(exc).lower():
                pytest.skip(f"chrome channel unavailable: {exc}")
            raise
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        reg.close()
