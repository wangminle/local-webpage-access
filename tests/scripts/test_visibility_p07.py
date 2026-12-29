"""P07：管理页 HTTP 分享交互、统一地址展示、诊断/迁移预览与网关状态测试。

包含：
* Node VM 状态机测试（P07.01–P07.03、BUG-1542 回归）；
* 真实 Chrome 测试（窄屏、切换实例/视图、轮询、重复提交、地址顺序变化、剪贴板失败）；
* 模板/样式契约检查。

真实设备验证（A17/A18）不在此文件伪造通过，由 P08.02 记录待办。
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import subprocess
import threading
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "local_webpage_access" / "manager_static"
HELPERS_JS = STATIC / "helpers.js"
APP_JS = STATIC / "app.js"
STYLE_CSS = STATIC / "style.css"


def _run_node(script: str) -> None:
    prelude = (
        "const fs = require('node:fs');\n"
        "const vm = require('node:vm');\n"
        "const assert = require('node:assert');\n"
    )
    subprocess.run(["node", "-e", prelude + script], check=True, env={**os.environ})


_VM_SETUP = r"""
const helpersPath = __HELPERS_PATH__;
const appPath = __APP_PATH__;
const helpersBody = fs.readFileSync(helpersPath, "utf8");
const appBody = fs.readFileSync(appPath, "utf8");
const copied = [];
const toasts = [];
const calls = [];
let clipboardMode = "resolve";
const context = {
  window: { __LWA_TEST_HOOKS__: {} },
  console,
  URL,
  URLSearchParams,
  navigator: {
    clipboard: {
      writeText: (t) => {
        copied.push(t);
        if (clipboardMode === "reject") return Promise.reject(new Error("clipboard denied"));
        if (clipboardMode === "throw") throw new Error("clipboard unavailable");
        return Promise.resolve();
      },
    },
  },
};
vm.runInNewContext(helpersBody, context);
vm.runInNewContext(appBody, context);
const tick = () => new Promise((r) => setImmediate(r));
function jsonResponse(data, status, headers) {
  const code = status || 200;
  return {
    ok: code >= 200 && code < 300,
    status: code,
    statusText: code === 200 ? "OK" : "Error",
    headers: { get: (k) => (headers && headers[k]) || null },
    json: () => Promise.resolve(data),
  };
}
function makeInst(id, priv, shares, opts) {
  opts = opts || {};
  const base = "192.168.1.10";
  const rec = [];
  if (priv.indexOf("lan") >= 0) rec.push({ kind: "private-lan", url: "https://" + base + ":17843/" + id + "/" });
  if (priv.indexOf("tailscale") >= 0) rec.push({ kind: "private-tailscale", url: "https://100.64.0.9:17843/" + id + "/" });
  const entries = [];
  (shares || []).forEach(function (scope) {
    entries.push({
      scope: scope,
      protocol: "http",
      addressFamily: "ipv4",
      listenHost: scope === "tailscale" ? "100.64.0.9" : base,
      listenPort: 17880,
      aliases: [id],
      pathPrefix: "/" + id + "/",
      expected: true,
      actual: opts.actual !== false,
      verified: opts.verified !== false,
      httpsPreserved: true,
      url: "http://" + (scope === "tailscale" ? "100.64.0.9" : base) + ":17880/" + id + "/",
      risk: opts.verified === false ? "探针未通过" : "",
    });
  });
  return Object.assign({
    instanceId: id,
    instanceIdentity: "id-" + id,
    managed: true,
    orphan: false,
    writable: true,
    identityState: "active",
    status: "effective",
    statusLabel: "已生效",
    reason: "",
    policyRevision: 3,
    authorized: { private: priv.slice(), httpShareScopes: (shares || []).slice(), public: null },
    lanNetworks: ["192.168.1.0/24"],
    availableAliases: [id],
    recommendedUrls: opts.recommendedUrls || rec,
    addressWarnings: [],
    noRouteReason: "",
    possiblyPublic: false,
    httpShare: {
      status: opts.shareStatus || ((shares && shares.length) ? (opts.verified === false ? "unverified" : "verified") : "disabled"),
      authorizedScopes: (shares || []).slice(),
      corrupt: !!opts.corrupt,
      expected: !!(shares && shares.length),
      actual: !!(shares && shares.length) && opts.actual !== false,
      verified: !!(shares && shares.length) && opts.verified !== false,
      entries: entries,
      unverified: entries.filter(function (e) { return !e.verified; }),
      riskReasons: opts.riskReasons || [],
    },
  }, opts.extra || {});
}
function makeRow(id, priv, shares) {
  const urls = {};
  if (priv.indexOf("lan") >= 0) urls.lan = "https://192.168.1.10:17843/" + id + "/";
  if (priv.indexOf("tailscale") >= 0) urls.tailscale = "https://100.64.0.9:17843/" + id + "/";
  const entries = (shares || []).map(function (scope) {
    return { scope: scope, verified: true, expected: true, actual: true, url: "http://192.168.1.10:17880/" + id + "/" };
  });
  return {
    id: id,
    name: id,
    status: "running",
    desiredState: "running",
    kind: "static",
    runtime: "shared-static",
    stack: [],
    hostPort: 18000,
    routeHost: id,
    localhostUrl: "http://127.0.0.1:18000/",
    visibilityPrivateScopes: priv.slice(),
    visibilityPrivateUrls: urls,
    visibilityHttpShare: {
      status: (shares && shares.length) ? "verified" : "disabled",
      authorizedScopes: (shares || []).slice(),
      entries: entries,
    },
  };
}
function makeSnapshot(overrides) {
  const snap = {
    ok: true,
    model: "visibility-v1",
    readOnly: true,
    workspaceRevision: 11,
    visibilityRevision: 11,
    revision: 11,
    managerPort: 17800,
    localRecoveryUrl: "http://127.0.0.1:17800/",
    localRecoveryAvailable: false,
    localRecoveryHint: "",
    managementTransport: {
      scope: "lan", requiresHttps: true, tlsMode: "internal", port: 17843, ready: true,
      reasons: [], rootFingerprint: "AA:BB", exportCommand: "lwa ca export --out ca.crt",
    },
    gateway: {
      restricted: false, blocked: false, expectedGateway: "caddy", actualGateway: "caddy",
      allowedGateway: "caddy", running: true, state: "running",
      reasons: [], restrictions: [], steps: [], recovery: {},
    },
    management: { scope: "local", networks: [] },
    applicationDefault: { private: ["lan"] },
    outlet: { enabled: true, dependencies: [], empty: false, capability: { ready: true } },
    httpShare: {
      status: "disabled", detail: "", hint: "", verified: [],
      internalHttpsEnabled: true, sharePort: 17880, available: true, reasons: [],
    },
    instances: {
      demo: makeInst("demo", ["lan", "tailscale"], []),
      other: makeInst("other", ["tailscale"], []),
    },
  };
  return Object.assign(snap, overrides || {});
}
function createAppHarness(initial) {
  let current = initial;
  const deferred = {};
  let root = null;
  let previewHandler = null;
  let applyHandler = null;
  const fetchImpl = function (path, opts) {
    const method = (opts && opts.method) || "GET";
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    calls.push({ path, method, body });
    const send = (data) => Promise.resolve(jsonResponse(data, 200, path.indexOf("/api/visibility") === 0 ? { "X-LWA-API-Version": "1" } : null));
    if (path === "/api/visibility" && method === "GET") return send(current);
    if (path === "/api/instances" && method === "GET") return send({ ok: true, instances: [makeRow("demo", ["lan", "tailscale"], []), makeRow("other", ["tailscale"], [])] });
    if (path === "/api/stats") return send({ counts: { total: 2, running: 2 }, portPool: { allocated: 2, total: 1000, start: 18000, end: 18999 } });
    if (path === "/api/pageviews") return send({ ok: true, instances: {} });
    if (path === "/api/network-context") return send({ available: false });
    if (path === "/api/health") return send({ apiVersion: "1", overall: "ok" });
    if (path === "/api/port-pool?probe=1") return send({
      portPool: {
        start: 18000, end: 18999, total: 1000, allocated: 2, free: 998,
        bookedFree: 990, bindable: 988, probeEnabled: true,
        registryPorts: [18000], reservedPorts: [18001],
        occupancy: { registry: [18000], reserved: [18001], systemInUse: [18100], systemUnknown: [18200] },
        conflicts: [
          { port: 18100, reasons: ["system_in_use"] },
          { port: 18200, reasons: ["system_unknown"] },
        ],
      },
    });
    if (path === "/api/visibility/port-migration") return send({
      ok: true, model: "visibility-v1", digest: "mig-dig",
      capacity: { targetPoolStart: 18000, targetPoolEnd: 18999, total: 1000, occupiedAfterPlan: 5, renumberNeeded: 1, remainingFree: 995, sufficient: true },
      blockers: ["示例冲突"], links: [{ scope: "lan", protocol: "https", oldUrl: "https://old:9443/demo/", newUrl: "https://new:17843/demo/", status: "migrate", note: "换号" }],
      warnings: ["备份后执行"],
    });
    if (path.indexOf("/api/visibility/instances/") === 0 && path.endsWith("/preview")) {
      const iid = path.split("/")[4];
      if (previewHandler) return previewHandler(iid, body);
      return send({ ok: true, preview: previewFor(iid, body) });
    }
    if (path.indexOf("/api/visibility/instances/") === 0 && path.endsWith("/apply")) {
      const iid = path.split("/")[4];
      if (applyHandler) return applyHandler(iid, body);
      return send({ ok: true });
    }
    return send({ ok: true });
  };
  function previewFor(iid, body) {
    const inst = current.instances[iid];
    const currentShare = ((inst && inst.authorized && inst.authorized.httpShareScopes) || []).slice();
    const targetShare = Array.isArray(body && body.httpShareScopes) ? body.httpShareScopes.slice() : currentShare.slice();
    const added = targetShare.filter(function (s) { return currentShare.indexOf(s) < 0; }).map(function (s) {
      return { kind: "http_share", scope: s, listen_host: "192.168.1.10", listen_port: 17880, alias: iid };
    });
    const removed = currentShare.filter(function (s) { return targetShare.indexOf(s) < 0; }).map(function (s) {
      return { kind: "http_share", scope: s, listen_host: "192.168.1.10", listen_port: 17880, alias: iid };
    });
    const currentPriv = ((inst && inst.authorized && inst.authorized.private) || []).slice();
    const targetPriv = Array.isArray(body && body.private) ? body.private.slice() : currentPriv.slice();
    const privAdded = targetPriv.filter(function (s) { return currentPriv.indexOf(s) < 0; }).map(function (s) { return { kind: "private", scope: s }; });
    const privRemoved = currentPriv.filter(function (s) { return targetPriv.indexOf(s) < 0; }).map(function (s) { return { kind: "private", scope: s }; });
    const changed = added.length + removed.length + privAdded.length + privRemoved.length > 0;
    return {
      confirmation_digest: "dig-" + iid + "-" + targetShare.join("+") + "-" + targetPriv.join("+"),
      blocked: false,
      requires_confirmation: true,
      changed: changed,
      added: added.concat(privAdded),
      removed: removed.concat(privRemoved),
      current_http_share_scopes: currentShare,
      target_http_share_scopes: targetShare,
      target_policy: { private: targetPriv, httpShareScopes: targetShare },
      current_lan_networks: ["192.168.1.24"],
      target_lan_networks: ["192.168.1.24"],
    };
  }
  context.window.LWA.createManagerApp(
    { createApp: (component) => { root = component; return {}; } },
    {
      fetch: fetchImpl,
      document: {
        querySelector: () => ({ focus: () => {}, select: () => {}, addEventListener: () => {} }),
        querySelectorAll: () => [],
        addEventListener: () => {},
      },
      location: { hostname: "127.0.0.1", search: "", pathname: "/" },
      sessionStorage: { getItem: () => null, setItem: () => {}, removeItem: () => {} },
      history: { replaceState: () => {} },
      setInterval: () => 0,
      setTimeout: (fn) => { fn(); return 0; },
      clearTimeout: () => {},
      clearInterval: () => {},
    }
  );
  const state = root.data();
  Object.assign(state, root.methods);
  state.$nextTick = (fn) => fn();
  state.$refs = {};
  state.toast = (msg, kind) => toasts.push([msg, kind]);
  state.instances = [makeRow("demo", ["lan", "tailscale"], []), makeRow("other", ["tailscale"], [])];
  return {
    state,
    root,
    calls,
    toasts,
    setSnapshot: (s) => { current = s; },
    getSnapshot: () => current,
    setPreviewHandler: (fn) => { previewHandler = fn; },
    setApplyHandler: (fn) => { applyHandler = fn; },
  };
}
"""


def _vm_script(body: str) -> str:
    return (
        _VM_SETUP.replace("__HELPERS_PATH__", repr(str(HELPERS_JS)))
        .replace("__APP_PATH__", repr(str(APP_JS)))
        + body
    )


def test_p07_node_vm_share_toggle_preview_copy_and_clipboard_fallback() -> None:
    _run_node(
        _vm_script(
            r"""
async function run() {
  const h = createAppHarness(makeSnapshot());
  const state = h.state;
  await h.root.methods.loadVisibility.call(state);
  assert.strictEqual(h.root.methods.visibilityHttpShareSupported.call(state), true);
  assert.strictEqual(h.root.methods.visibilityInternalHttps.call(state), true);

  // 弹窗开启 LAN HTTP 分享：自动只读预览，不写入。
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  assert.strictEqual(state.visibility.dialogSeq, 1);
  await h.root.methods.visibilityToggleInstanceHttpShare.call(state, "demo", "lan", true);
  const previewCall = h.calls.filter((c) => c.path.endsWith("/demo/preview")).pop();
  assert.ok(previewCall, "toggle 应自动发起预览");
  assert.deepStrictEqual(previewCall.body.httpShareScopes, ["lan"]);
  assert.deepStrictEqual(previewCall.body.private, ["lan", "tailscale"]);
  const pv = state.visibility.instancePrivatePreview.demo;
  assert.ok(pv && pv.confirmation_digest === "dig-demo-lan-lan+tailscale");
  assert.ok(pv.added.some((x) => x.kind === "http_share" && x.scope === "lan"));
  assert.strictEqual(h.root.methods.visibilityPreviewCopyScopes.call(state, "demo").join(","), "lan");
  assert.strictEqual(h.calls.filter((c) => c.path.endsWith("/apply")).length, 0);
  const inst = h.root.methods.visibilityInstanceById.call(state, "demo");
  assert.strictEqual(h.root.methods.visibilityPrivateApplyDisabled.call(state, inst), false);
  assert.strictEqual(h.root.methods.visibilityPrivatePreviewDisabled.call(state, inst), false);

  // 确认开启并复制：写后按最新快照核实 URL，剪贴板成功后清空手工复制框。
  const verified = makeSnapshot();
  verified.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan"], { verified: true });
  assembled = null;
  h.setApplyHandler((iid, body) => {
    assembled = body;
    h.setSnapshot(verified);
    return Promise.resolve(jsonResponse({ ok: true }));
  });
  await h.root.methods.visibilityApplyInstancePrivate.call(state, "demo", "lan");
  assert.strictEqual(assembled.previewDigest, "dig-demo-lan-lan+tailscale");
  assert.strictEqual(assembled.confirmed, true);
  assert.deepStrictEqual(assembled.httpShareScopes, ["lan"]);
  assert.ok(assembled.operationId);
  assert.ok(copied.includes("http://192.168.1.10:17880/demo/"));
  assert.strictEqual(state.visibility.shareManual.show, false);
  assert.ok(toasts.some((t) => t[1] === "success" && t[0].includes("已复制")));

  // 未核实地址不可复制：不调用剪贴板、不写入。
  const unverified = makeSnapshot();
  unverified.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan"], { verified: false });
  h.setSnapshot(unverified);
  await h.root.methods.loadVisibility.call(state);
  const copiesBefore = copied.length;
  const appliesBefore = h.calls.filter((c) => c.path.endsWith("/apply")).length;
  await h.root.methods.visibilityCopyShareUrl.call(state, "demo", "lan");
  assert.strictEqual(copied.length, copiesBefore);
  assert.strictEqual(h.calls.filter((c) => c.path.endsWith("/apply")).length, appliesBefore);
  assert.ok(toasts.some((t) => t[1] === "error" && t[0].includes("不可复制")));

  // 剪贴板拒绝：提供手工复制框与错误提示，不重复写入。
  h.setSnapshot(verified);
  await h.root.methods.loadVisibility.call(state);
  clipboardMode = "reject";
  await h.root.methods.visibilityCopyShareUrl.call(state, "demo", "lan");
  await tick();
  assert.strictEqual(state.visibility.shareManual.show, true);
  assert.strictEqual(state.visibility.shareManual.url, "http://192.168.1.10:17880/demo/");
  assert.ok(toasts.some((t) => t[1] === "error" && t[0].includes("复制失败")));
  assert.strictEqual(h.calls.filter((c) => c.path.endsWith("/apply")).length, appliesBefore);
  clipboardMode = "resolve";

  // 网关受限时只允许关闭已有入口，禁止新开。
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  const closeInst = h.root.methods.visibilityInstanceById.call(state, "demo");
  state.visibility.snapshot.gateway.restricted = true;
  assert.strictEqual(h.root.methods.visibilityShareScopeEnabled.call(state, closeInst, "lan"), true);
  assert.strictEqual(h.root.methods.visibilityShareScopeEnabled.call(state, closeInst, "tailscale"), false);
  assert.ok(h.root.methods.visibilityShareOpenReason.call(state, closeInst, "tailscale").includes("网关受限"));

  // 关闭已有分享：预览列明失效链接，确认关闭仍保留 HTTPS 主入口。
  await h.root.methods.visibilityCloseShareDraft.call(state, "demo", "lan");
  const closePreview = state.visibility.instancePrivatePreview.demo;
  assert.ok(closePreview && closePreview.removed.some((x) => x.kind === "http_share" && x.scope === "lan"));
  assert.ok(h.root.methods.visibilityPreviewIsClosingOnly.call(state, closePreview));
  assert.ok(h.root.methods.visibilityPrivateDraftIsClosingOnly.call(state, closeInst));
  assert.strictEqual(h.root.methods.visibilityPrivatePreviewDisabled.call(state, closeInst), false);
  assert.strictEqual(h.root.methods.visibilityPrivateApplyDisabled.call(state, closeInst), false);
  const removedText = h.root.methods.visibilityShareRemovedText.call(state, closePreview.removed);
  assert.ok(removedText.includes("HTTP·LAN"));
  assert.ok(removedText.includes("192.168.1.10:17880/demo/"));
  assert.ok(h.root.methods.visibilityPrimaryHttpsUrl.call(state, closeInst, "lan").startsWith("https://"));
  h.root.methods.visibilityCancelInstancePrivate.call(state, "demo");
  assert.strictEqual(h.root.methods.visibilityPrivatePreviewDisabled.call(state, closeInst), true);

  // BUG-1574：使用工作区默认值同步收窄尚未授权的 HTTP 分享草稿。
  const defaultsSnap = makeSnapshot();
  defaultsSnap.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan", "tailscale"]);
  h.setSnapshot(defaultsSnap);
  await h.root.methods.loadVisibility.call(state);
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  state.visibility.instancePrivate.demo = ["lan", "tailscale"];
  state.visibility.instanceHttpShare.demo = ["lan", "tailscale"];
  h.root.methods.visibilityUseDefaults.call(state, "demo");
  assert.deepStrictEqual(state.visibility.instancePrivate.demo, ["lan"]);
  assert.deepStrictEqual(state.visibility.instanceHttpShare.demo, ["lan"]);
  const defaultsBody = h.root.methods.visibilityPrivateBody.call(state, "demo");
  assert.deepStrictEqual(defaultsBody.private, ["lan"]);
  assert.deepStrictEqual(defaultsBody.httpShareScopes, ["lan"]);
  h.root.methods.closeVisibilityDialog.call(state);

  // BUG-1542：延迟旧响应在改网段后返回，不得覆盖草稿/保存旧摘要。
  const snap2 = makeSnapshot();
  h.setSnapshot(snap2);
  await h.root.methods.loadVisibility.call(state);
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  let releasePreview;
  h.setPreviewHandler(() => new Promise((resolve) => { releasePreview = resolve; }));
  const pending = h.root.methods.visibilityToggleInstanceHttpShare.call(state, "demo", "lan", true);
  await tick();
  h.root.methods.visibilityInstancePrivateChanged.call(state, "demo");
  releasePreview(jsonResponse({ ok: true, preview: { confirmation_digest: "old-dig", blocked: false, changed: true, added: [{ kind: "http_share", scope: "lan" }], removed: [] } }, 200, { "X-LWA-API-Version": "1" }));
  await pending;
  assert.strictEqual(state.visibility.instancePrivatePreview.demo, null);
  h.setPreviewHandler(null);

  // 关闭/重开与切换实例：旧会话的在途预览不得串入新实例。
  let releaseOld;
  h.setPreviewHandler(() => new Promise((resolve) => { releaseOld = resolve; }));
  const pending2 = h.root.methods.visibilityPreviewInstancePrivate.call(state, "demo");
  await tick();
  h.root.methods.closeVisibilityDialog.call(state);
  h.root.methods.openVisibilityDialog.call(state, "private", "other");
  releaseOld(jsonResponse({ ok: true, preview: { confirmation_digest: "old-other", blocked: false, changed: true, added: [], removed: [] } }, 200, { "X-LWA-API-Version": "1" }));
  await pending2;
  assert.strictEqual(state.visibility.instancePrivatePreview.demo, null);
  assert.ok(!state.visibility.instancePrivatePreview.other);
  h.setPreviewHandler(null);

  // 轮询收到新修订：清空旧预览与草稿。
  await h.root.methods.visibilityPreviewInstancePrivate.call(state, "other");
  state.visibility.instanceHttpShare.other = ["tailscale"];
  const pollSnap = makeSnapshot({ workspaceRevision: 12, visibilityRevision: 12 });
  pollSnap.instances.other = makeInst("other", ["tailscale"], ["tailscale"]);
  h.setPreviewHandler(null);
  h.setSnapshot(pollSnap);
  await h.root.methods.loadVisibility.call(state, { poll: true });
  assert.ok(!state.visibility.instancePrivatePreview.other);
  assert.strictEqual(state.visibility.instanceHttpShare.other.join(","), "tailscale");

  // 重复提交：提交中再次点击只发一次 apply。
  h.root.methods.closeVisibilityDialog.call(state);
  h.setSnapshot(makeSnapshot());
  await h.root.methods.loadVisibility.call(state);
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  await h.root.methods.visibilityToggleInstanceHttpShare.call(state, "demo", "lan", true);
  let releaseApply;
  let applyCount = 0;
  h.setApplyHandler(() => { applyCount += 1; return new Promise((resolve) => { releaseApply = resolve; }); });
  const a1 = h.root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  const a2 = h.root.methods.visibilityApplyInstancePrivate.call(state, "demo");
  await tick();
  assert.strictEqual(applyCount, 1);
  releaseApply(jsonResponse({ ok: true }));
  await Promise.all([a1, a2]);
  await tick();

  // 跳转风险区：取消私网草稿并切换到工作区弹窗，旧预览失效。
  h.root.methods.closeVisibilityDialog.call(state);
  h.setApplyHandler(null);
  h.setSnapshot(makeSnapshot());
  await h.root.methods.loadVisibility.call(state);
  h.root.methods.openVisibilityDialog.call(state, "private", "demo");
  await h.root.methods.visibilityToggleInstanceHttpShare.call(state, "demo", "lan", true);
  assert.ok(state.visibility.instancePrivatePreview.demo);
  h.root.methods.openVisibilityRisks.call(state, {});
  assert.strictEqual(state.visibilityDialog.kind, "workspace");
  assert.strictEqual(state.visibility.instancePrivatePreview.demo, null);
  console.log("P07 share UI state machine OK");
}
let assembled;
run().catch((e) => { console.error(e); process.exitCode = 1; });
"""
        )
    )


def test_p07_node_vm_share_gating_risks_gateway_and_diagnostics() -> None:
    _run_node(
        _vm_script(
            r"""
async function run() {
  const h = createAppHarness(makeSnapshot());
  const state = h.state;
  const root = h.root;
  await root.methods.loadVisibility.call(state);
  const demo = root.methods.visibilityInstanceById.call(state, "demo");

  // 各阻断原因：旧模型/无能力/无内部 HTTPS/无端口/受限/身份/无可信 HTTPS/NIC/能力不可用。
  const cases = [
    [makeSnapshot({ model: "legacy" }), /旧工作区/],
    [(() => {
      const s = makeSnapshot();
      delete s.httpShare;
      delete s.instances.demo.authorized.httpShareScopes;
      delete s.instances.other.authorized.httpShareScopes;
      delete s.instances.demo.httpShare;
      delete s.instances.other.httpShare;
      return s;
    })(), /当前版本不支持/],
    [makeSnapshot({ httpShare: { status: "disabled", internalHttpsEnabled: false, sharePort: 17880, available: false, reasons: ["未启用内部 HTTPS"] } }), /未启用内部 HTTPS/],
    [makeSnapshot({ httpShare: { status: "disabled", internalHttpsEnabled: true, sharePort: null, available: false, reasons: ["未配置 HTTP 分享入口端口"] } }), /未配置 HTTP 分享入口端口/],
    [makeSnapshot({ gateway: { restricted: true, blocked: false, expectedGateway: "caddy", actualGateway: "builtin", reasons: ["builtin"], steps: ["安装 Caddy"] } }), /网关受限/],
    [makeSnapshot({ gateway: { restricted: false, blocked: true, expectedGateway: "caddy", reasons: ["缺少 Caddy"], steps: ["安装 Caddy"] } }), /网关受限/],
    [makeSnapshot({ httpShare: { status: "disabled", internalHttpsEnabled: true, sharePort: 17880, available: false, reasons: ["当前后端不是 Caddy"] } }), /不是 Caddy/],
  ];
  for (const [snap, pattern] of cases) {
    h.setSnapshot(snap);
    await root.methods.loadVisibility.call(state);
    const inst = root.methods.visibilityInstanceById.call(state, "demo") || demo;
    const reason = root.methods.visibilityShareOpenReason.call(state, inst, "lan");
    assert.match(reason, pattern, JSON.stringify({ reason, model: snap.model }));
  }
  // 实例身份无效/无 HTTPS 主入口
  const badIdentity = makeSnapshot();
  badIdentity.instances.demo.identityState = "stale";
  h.setSnapshot(badIdentity);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityShareOpenReason.call(state, root.methods.visibilityInstanceById.call(state, "demo"), "lan").includes("身份"));
  const noHttps = makeSnapshot();
  noHttps.instances.demo.recommendedUrls = [{ kind: "private-lan", url: "http://192.168.1.10:17880/demo/" }];
  h.setSnapshot(noHttps);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityShareOpenReason.call(state, root.methods.visibilityInstanceById.call(state, "demo"), "lan").includes("HTTPS 主入口"));
  const noNic = makeSnapshot();
  noNic.instances.demo.recommendedUrls = [];
  h.setSnapshot(noNic);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityShareOpenReason.call(state, root.methods.visibilityInstanceById.call(state, "demo"), "lan").includes("可信网卡"));

  // 待核实分享：列表行/详情/弹窗都不得渲染可复制链接。
  const unverified = makeSnapshot();
  unverified.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan"], { verified: false });
  unverified.instances.demo.httpShare.status = "unverified";
  h.setSnapshot(unverified);
  await root.methods.loadVisibility.call(state);
  const instU = root.methods.visibilityInstanceById.call(state, "demo");
  const info = context.window.LWA.httpShareInfo(instU, "lan");
  assert.strictEqual(info.verified, false);
  assert.strictEqual(info.url, "");
  const line = context.window.LWA.httpShareLineHtml(info, "lan");
  assert.ok(line.includes("待核实") && !line.includes("<a "), line);
  assert.ok(!line.includes("http://"));
  const uSummary = root.computed.visibilityRiskSummary.call(state);
  assert.strictEqual(uSummary.shareRiskCount, 1);
  assert.strictEqual(uSummary.shareRiskIds.join(","), "demo");
  const uRows = root.computed.visibilityHttpShareRisks.call(state);
  assert.strictEqual(uRows.length, 1);
  assert.strictEqual(uRows[0].status, "unverified");
  assert.ok(uRows[0].risk.includes("探针未通过"));
  const detailHtml = context.window.__LWA_TEST_HOOKS__.renderDetailHtml(
    { instance: Object.assign({ id: "demo" }, unverified.instances.demo), manifest: {} },
    "lan", null,
    root.methods.visibilityAddressFor.call(state, state.instances[0], "lan"),
    null
  );
  assert.ok(detailHtml.includes("data-detail-http-share=\"lan\""));
  assert.ok(detailHtml.includes("待核实") && detailHtml.includes("不可复制"));
  assert.ok(!detailHtml.includes("http://192.168.1.10:17880/demo/"));
  const optsU = root.methods.visibilityRowOptions.call(state, state.instances[0]);
  assert.ok(!optsU.badges.some((b) => b.label === "HTTP·LAN" || b.label === "HTTP·TS"));
  const rowUHtml = context.window.__LWA_TEST_HOOKS__.rowHtml(state.instances[0], {}, "lan", null, optsU);
  assert.ok(!rowUHtml.includes("network-copy-http") && !rowUHtml.includes("data-copy-http-share"));

  // BUG-1571：风险串按范围前缀匹配，仅 LAN 风险不得串到 Tailscale。
  const scoped = makeSnapshot();
  scoped.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan", "tailscale"], {
    riskReasons: ["lan: LAN 分享探测失败"],
  });
  h.setSnapshot(scoped);
  await root.methods.loadVisibility.call(state);
  const scopedInst = root.methods.visibilityInstanceById.call(state, "demo");
  assert.strictEqual(context.window.LWA.httpShareInfo(scopedInst, "lan").risk, "LAN 分享探测失败");
  assert.strictEqual(context.window.LWA.httpShareInfo(scopedInst, "tailscale").risk, "");
  // BUG-1573：LAN 待核实、Tailscale 已核实时，风险区只列 LAN。
  const mixed = makeSnapshot();
  mixed.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan", "tailscale"]);
  mixed.instances.demo.httpShare.status = "unverified";
  mixed.instances.demo.httpShare.riskReasons = ["lan: 探针未通过"];
  mixed.instances.demo.httpShare.entries = [
    { scope: "lan", expected: true, actual: true, verified: false, url: null, risk: "探针未通过" },
    { scope: "tailscale", expected: true, actual: true, verified: true, url: "http://100.80.1.20:17880/demo/", risk: "" },
  ];
  h.setSnapshot(mixed);
  await root.methods.loadVisibility.call(state);
  assert.strictEqual(root.computed.visibilityRiskSummary.call(state).shareRiskCount, 1);
  assert.strictEqual(
    root.computed.visibilityHttpShareRisks.call(state).map((x) => x.key).join(","),
    "demo:lan"
  );
  const globalRisk = makeSnapshot();
  globalRisk.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan", "tailscale"], {
    riskReasons: ["工作区未启用内部 HTTPS，私网 HTTP 分享未生效"],
  });
  h.setSnapshot(globalRisk);
  await root.methods.loadVisibility.call(state);
  const globalInst = root.methods.visibilityInstanceById.call(state, "demo");
  assert.ok(context.window.LWA.httpShareInfo(globalInst, "tailscale").risk.includes("未启用内部 HTTPS"));

  // 风险定位：列表徽章、风险摘要、风险区条目与打开处理入口。
  const risk = makeSnapshot();
  risk.instances.demo = makeInst("demo", ["lan", "tailscale"], ["lan"], { verified: false });
  risk.instances.demo.httpShare.status = "risk";
  risk.instances.demo.httpShare.entries[0].risk = "残留路由未授权";
  h.setSnapshot(risk);
  await root.methods.loadVisibility.call(state);
  const summary = root.computed.visibilityRiskSummary.call(state);
  assert.strictEqual(summary.shareRiskCount, 1);
  assert.strictEqual(summary.shareRiskIds.join(","), "demo");
  const riskRows = root.computed.visibilityHttpShareRisks.call(state);
  assert.strictEqual(riskRows.length, 1);
  assert.strictEqual(riskRows[0].scope, "lan");
  assert.strictEqual(riskRows[0].risk, "残留路由未授权");
  const riskInst = root.methods.visibilityInstanceById.call(state, "demo");
  assert.ok(root.methods.visibilityShareScopeHint.call(state, riskInst, "lan").includes("未授权") ||
            root.methods.visibilityShareOpenReason.call(state, riskInst, "lan"));

  // 诊断：容量/冲突/迁移前后地址与风险入口。
  await root.methods.visibilityLoadDiagnostics.call(state);
  const capText = root.methods.visibilityCapacityText.call(state);
  for (const bit of ["端口池 18000-18999", "账面余量 990", "可绑定 988", "系统已占用", "系统未知"]) {
    assert.ok(capText.includes(bit), capText);
  }
  assert.strictEqual(state.visibility.diagnostics.capacity.conflicts.length, 2);
  assert.strictEqual(
    root.methods.visibilityConflictReasonText.call(state, ["system_in_use", "system_unknown"]),
    "系统已占用、系统占用未知"
  );
  assert.strictEqual(state.visibility.diagnostics.migration.digest, "mig-dig");
  assert.strictEqual(root.methods.visibilityMigrationLinks.call(state).length, 1);
  assert.ok(root.methods.visibilityMigrationLinks.call(state)[0].oldUrl && root.methods.visibilityMigrationLinks.call(state)[0].newUrl);

  // 网关状态：恢复中/未运行/不可用/阻断/受限预览均展示原因和步骤，不用期望值冒充实际值。
  const base = makeSnapshot();
  base.gateway = {
    restricted: false, blocked: false, expectedGateway: "caddy", actualGateway: null,
    allowedGateway: "caddy", running: false, state: "recovering",
    reasons: [], steps: ["人工检查网关"],
    recovery: { failureCategory: "process_exit", recoveryAttempts: 2, recoveryNextRetryAt: "2026-12-28T10:00:30+08:00", recoverySteps: ["查看 caddy 日志"] },
  };
  h.setSnapshot(base);
  await root.methods.loadVisibility.call(state);
  const recText = root.methods.visibilityGatewayText.call(state);
  assert.ok(recText.includes("恢复中") && recText.includes("已尝试 2 次") && recText.includes("process_exit") && recText.includes("10:00:30"), recText);
  const steps = root.methods.visibilityGatewaySteps.call(state);
  assert.ok(steps.includes("人工检查网关") && steps.includes("查看 caddy 日志"));
  assert.strictEqual(root.methods.visibilityGatewayState.call(state), "recovering");
  base.gateway.state = "not_running";
  base.gateway.recovery.recoveryStoppedReason = "重试上限";
  h.setSnapshot(base);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("未运行") && root.methods.visibilityGatewayText.call(state).includes("重试上限"));
  base.gateway.state = "unavailable";
  base.gateway.actualGateway = "caddy";
  h.setSnapshot(base);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("不可用"));
  base.gateway = { restricted: true, expectedGateway: "caddy", actualGateway: null, reasons: ["缺少 Caddy"], restrictions: [], steps: ["安装 Caddy"], state: "restricted_preview" };
  h.setSnapshot(base);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("未核实进程"));
  base.gateway = { restricted: false, blocked: true, expectedGateway: "caddy", actualGateway: null, blockedReason: "Full 需要 Caddy", reasons: ["Full 需要 Caddy"], steps: ["安装 Caddy"], state: "blocked" };
  h.setSnapshot(base);
  await root.methods.loadVisibility.call(state);
  assert.ok(root.methods.visibilityGatewayText.call(state).includes("阻断") && root.methods.visibilityGatewayText.call(state).includes("Full 需要 Caddy"));
  // 未授权的 HTTP 残留：网关受限时仍可预览清理；主入口标签按实际协议。
  const residual = makeSnapshot();
  residual.gateway = { restricted: true, expectedGateway: "caddy", actualGateway: null, reasons: ["缺少 Caddy"], restrictions: [], steps: [], state: "restricted_preview" };
  residual.instances.demo = makeInst("demo", ["lan"], []);
  residual.instances.demo.httpShare.riskReasons = ["lan: 残留 HTTP 监听"];
  h.setSnapshot(residual);
  await root.methods.loadVisibility.call(state);
  root.methods.openVisibilityDialog.call(state, "private", "demo");
  const stale = root.methods.visibilityInstanceById.call(state, "demo");
  assert.strictEqual(root.methods.visibilityHasShareResidual.call(state, stale), true);
  assert.strictEqual(root.methods.visibilityPrivateDraftIsClosingOnly.call(state, stale), true);
  assert.strictEqual(root.methods.visibilityPrivatePreviewDisabled.call(state, stale), false);
  assert.strictEqual(root.methods.visibilityPrimaryLabel.call(state, stale, "lan"), "局域网 HTTPS 主入口（默认）");
  stale.recommendedUrls = [{ kind: "private-lan", url: "http://192.168.1.10:8080/demo/" }];
  assert.strictEqual(root.methods.visibilityPrimaryLabel.call(state, stale, "lan"), "局域网 HTTP 主入口（明文）");
  assert.strictEqual(root.methods.visibilityPrimaryCopyLabel.call(state, stale, "lan"), "HTTP 主入口（明文）");

  // 双范围新开分享：两个范围各有独立的确认复制目标。
  state.visibility.instancePrivatePreview.demo = { changed: true, blocked: false, added: [], http_share_added: ["lan", "tailscale"] };
  state.visibility.instanceHttpShare.demo = ["lan", "tailscale"];
  assert.strictEqual(root.methods.visibilityPreviewCopyScopes.call(state, "demo").join(","), "lan,tailscale");
  console.log("P07 gating/risk/gateway/diagnostics OK");
}
run().catch((e) => { console.error(e); process.exitCode = 1; });
"""
        )
    )


def test_p07_templates_and_styles_cover_share_ui_contracts() -> None:
    app_js = APP_JS.read_text(encoding="utf-8")
    helpers_js = HELPERS_JS.read_text(encoding="utf-8")
    css = STYLE_CSS.read_text(encoding="utf-8")
    for marker in ("data-manual-copy-global", "data-clean-http", "尚未开启，确认应用后生效"):
        assert marker in app_js
    assert ".visibility-manual-copy-floating" in css
    for marker in (
        'data-http-share="\'lan\'"',
        'data-http-share="\'tailscale\'"',
        "局域网额外开启 HTTP 分享",
        "Tailscale 额外开启 HTTP 分享",
        "data-http-share-hint",
        "data-http-share-unsupported",
        "data-share-links",
        "data-share-close-warning",
        "data-http-share-apply-copy",
        "data-http-share-apply-copy",
        "data-copy-http",
        "data-close-http",
        "data-manual-copy",
        "data-detail-http-share",
        "data-support-http-risks",
        "data-open-share-risk",
        "data-section=\"diagnostics\"",
        "data-port-capacity",
        "data-port-conflicts",
        "data-port-migration",
        "data-migration-blockers",
        "data-migration-links",
        "data-migration-warnings",
        "data-migration-recovery",
        "data-gateway-state",
        "确认开启并复制 {{",
    ):
        assert marker in app_js, marker
    for marker in ('data-op="copy-url"', "data-copy-http-share", "HTTP·LAN", "HTTP·TS", "httpShareLineHtml"):
        assert marker in helpers_js, marker
    for marker in (".network-badge-http", ".visibility-share-links", ".visibility-manual-copy", ".url-line-share", ".btn-url-copy"):
        assert marker in css, marker


# ---- 真实 Chrome 回归 ---------------------------------------------------------


class _QuietStaticHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: ANN002
        return


@pytest.fixture()
def p07_static_server():
    handler = functools.partial(_QuietStaticHandler, directory=str(STATIC))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield port
    finally:
        server.shutdown()
        server.server_close()


def _p07_row(iid: str, scopes: list[str], share_scopes: list[str], *, domain: str = "192.168.1.10") -> dict:
    urls = {}
    if "lan" in scopes:
        urls["lan"] = f"https://{domain}:17843/{iid}/"
    if "tailscale" in scopes:
        urls["tailscale"] = f"https://100.64.0.9:17843/{iid}/"
    entries = [
        {
            "scope": scope,
            "protocol": "http",
            "addressFamily": "ipv4",
            "listenHost": domain,
            "listenPort": 17880,
            "aliases": [iid],
            "pathPrefix": f"/{iid}/",
            "expected": True,
            "actual": True,
            "verified": True,
            "httpsPreserved": True,
            "url": f"http://{domain}:17880/{iid}/",
            "risk": "",
        }
        for scope in share_scopes
    ]
    return {
        "id": iid,
        "name": iid,
        "status": "running",
        "desiredState": "running",
        "kind": "static",
        "runtime": "shared-static",
        "servingMode": "shared-static",
        "stack": [],
        "redundant": False,
        "hostPort": 18000,
        "routeHost": iid,
        "updatedAt": "2026-12-28T10:00:00+08:00",
        "localhostUrl": "http://127.0.0.1:18000/",
        "visibilityPrivateScopes": list(scopes),
        "visibilityPrivateUrls": urls,
        "visibilityHttpShare": {
            "status": "verified" if share_scopes else "disabled",
            "authorizedScopes": list(share_scopes),
            "corrupt": False,
            "entries": entries,
            "riskReasons": [],
        },
    }


def _p07_snapshot(
    *,
    gateway: dict | None = None,
    demo_share: str = "verified",
    demo_share_url: str = "http://192.168.1.10:17880/demo/",
    demo_recommended_order: str = "tailscale-first",
    demo_lan_url: str = "https://192.168.1.10:17843/demo/",
) -> dict:
    entries = []
    if demo_share in ("verified", "risk", "unverified"):
        entries.append(
            {
                "scope": "lan",
                "protocol": "http",
                "addressFamily": "ipv4",
                "listenHost": "192.168.1.10",
                "listenPort": 17880,
                "aliases": ["demo"],
                "pathPrefix": "/demo/",
                "expected": True,
                "actual": True,
                "verified": demo_share == "verified",
                "httpsPreserved": True,
                "url": demo_share_url,
                "risk": "残留 HTTP 入口" if demo_share == "risk" else "",
            }
        )
    demo_rec = [
        {"kind": "private-lan", "url": demo_lan_url},
        {"kind": "private-tailscale", "url": "https://100.64.0.9:17843/demo/"},
    ]
    if demo_recommended_order == "tailscale-first":
        demo_rec.reverse()
    gw = gateway or {
        "restricted": False,
        "blocked": False,
        "expectedGateway": "caddy",
        "actualGateway": "caddy",
        "allowedGateway": "caddy",
        "running": True,
        "state": "running",
        "reasons": [],
        "restrictions": [],
        "steps": [],
        "recovery": {},
    }
    return {
        "ok": True,
        "model": "visibility-v1",
        "readOnly": True,
        "workspaceRevision": 21,
        "visibilityRevision": 21,
        "revision": 21,
        "managerPort": 17800,
        "localRecoveryUrl": "http://127.0.0.1:17800/",
        "localRecoveryAvailable": False,
        "localRecoveryHint": "",
        "managementTransport": {
            "scope": "lan",
            "requiresHttps": True,
            "tlsMode": "internal",
            "port": 17843,
            "ready": True,
            "reasons": [],
            "rootFingerprint": "AA:BB",
            "exportCommand": "lwa ca export --out ca.crt",
        },
        "gateway": gw,
        "management": {"scope": "local", "networks": []},
        "applicationDefault": {"private": ["lan"]},
        "outlet": {"enabled": True, "dependencies": [], "empty": False, "capability": {"ready": True}},
        "applyState": {"status": "ok", "stage": "applied", "blockReuse": False},
        "reservations": [],
        "httpShare": {
            "status": "risk" if demo_share == "risk" else ("verified" if demo_share == "verified" else "disabled"),
            "detail": "",
            "hint": "",
            "verified": [{"instanceId": "demo", "scope": "lan"}] if demo_share == "verified" else [],
            "internalHttpsEnabled": True,
            "sharePort": 17880,
            "available": True,
            "reasons": [],
        },
        "instances": {
            "demo": {
                "instanceId": "demo",
                "instanceIdentity": "id-demo",
                "managed": True,
                "orphan": False,
                "writable": True,
                "identityState": "active",
                "status": "effective",
                "statusLabel": "已生效",
                "reason": "",
                "policyRevision": 3,
                "authorized": {
                    "private": ["lan", "tailscale"],
                    "httpShareScopes": ["lan"] if demo_share != "disabled" else [],
                    "public": None,
                },
                "lanNetworks": ["192.168.1.0/24"],
                "availableAliases": ["demo"],
                "recommendedUrls": demo_rec,
                "addressWarnings": [],
                "noRouteReason": "",
                "possiblyPublic": False,
                "httpShare": {
                    "status": demo_share,
                    "authorizedScopes": ["lan"] if demo_share != "disabled" else [],
                    "corrupt": False,
                    "expected": demo_share != "disabled",
                    "actual": demo_share != "disabled",
                    "verified": demo_share == "verified",
                    "entries": entries,
                    "unverified": [e for e in entries if not e["verified"]],
                    "riskReasons": ["残留 HTTP 入口"] if demo_share == "risk" else [],
                },
            },
            "other": {
                "instanceId": "other",
                "instanceIdentity": "id-other",
                "managed": True,
                "orphan": False,
                "writable": True,
                "identityState": "active",
                "status": "effective",
                "statusLabel": "已生效",
                "reason": "",
                "policyRevision": 1,
                "authorized": {"private": ["lan"], "httpShareScopes": [], "public": None},
                "lanNetworks": ["192.168.1.0/24"],
                "availableAliases": ["other"],
                "recommendedUrls": [{"kind": "private-lan", "url": "https://192.168.1.10:17843/other/"}],
                "addressWarnings": [],
                "noRouteReason": "",
                "possiblyPublic": False,
                "httpShare": {
                    "status": "disabled",
                    "authorizedScopes": [],
                    "corrupt": False,
                    "expected": False,
                    "actual": False,
                    "verified": False,
                    "entries": [],
                    "unverified": [],
                    "riskReasons": [],
                },
            },
        },
    }


def _p07_preview_for(snapshot: dict, iid: str, body: dict) -> dict:
    inst = snapshot["instances"][iid]
    current_share = list((inst.get("authorized") or {}).get("httpShareScopes") or [])
    target_share = list(body.get("httpShareScopes") or [])
    added = [
        {"kind": "http_share", "scope": s, "listen_host": "192.168.1.10", "listen_port": 17880, "alias": iid}
        for s in target_share if s not in current_share
    ]
    removed = [
        {"kind": "http_share", "scope": s, "listen_host": "192.168.1.10", "listen_port": 17880, "alias": iid}
        for s in current_share if s not in target_share
    ]
    current_private = list((inst.get("authorized") or {}).get("private") or [])
    target_private = list(body.get("private") or current_private)
    changed = bool(added or removed) or current_private != target_private
    return {
        "confirmation_digest": f"dig-{iid}-{'+'.join(target_share) or 'none'}",
        "blocked": False,
        "requires_confirmation": True,
        "changed": changed,
        "added": added,
        "removed": removed,
        "current_http_share_scopes": current_share,
        "target_http_share_scopes": target_share,
        "target_policy": {"private": target_private, "httpShareScopes": target_share},
        "current_lan_networks": ["192.168.1.24"],
        "target_lan_networks": ["192.168.1.24"],
    }


def _p07_full_apply(snapshot: dict, iid: str, body: dict) -> None:
    inst = snapshot["instances"][iid]
    shares = list(body.get("httpShareScopes") or [])
    inst["authorized"]["httpShareScopes"] = shares
    entries = []
    for scope in shares:
        entries.append(
            {
                "scope": scope,
                "protocol": "http",
                "addressFamily": "ipv4",
                "listenHost": "192.168.1.10",
                "listenPort": 17880,
                "aliases": [iid],
                "pathPrefix": f"/{iid}/",
                "expected": True,
                "actual": True,
                "verified": True,
                "httpsPreserved": True,
                "url": f"http://192.168.1.10:17880/{iid}/",
                "risk": "",
            }
        )
    inst["httpShare"].update(
        {
            "status": "verified" if shares else "disabled",
            "authorizedScopes": shares,
            "expected": bool(shares),
            "actual": bool(shares),
            "verified": bool(shares),
            "entries": entries,
            "unverified": [],
            "riskReasons": [],
        }
    )


def _p07_serve_api_payloads(route, state: dict) -> bool:
    """处理通用 mock API；返回 True 表示已响应。"""
    parsed = urllib.parse.urlsplit(route.request.url)
    path = parsed.path
    method = route.request.method
    headers = {"X-LWA-API-Version": "1"} if path.startswith("/api/visibility") else {}
    if path == "/api/visibility" and method == "GET":
        state["polls"] += 1
        route.fulfill(status=200, json=state["snapshot"], headers=headers)
        return True
    if path == "/api/instances" and method == "GET":
        route.fulfill(status=200, json={"ok": True, "instances": state["rows"]})
        return True
    if path == "/api/network-context":
        route.fulfill(status=200, json={"available": True, "selectedIp": "100.64.0.1", "validForSeconds": 60})
        return True
    if path == "/api/health":
        route.fulfill(status=200, json={"ok": True, "version": "test", "apiVersion": "1", "overall": "ready", "capabilities": {}})
        return True
    if path == "/api/stats":
        route.fulfill(
            status=200,
            json={
                "counts": {"total": len(state["rows"]), "running": len(state["rows"])},
                "typeDistribution": {},
                "databaseCount": 0,
                "portPool": {"allocated": 2, "total": 1000, "start": 18000, "end": 18999},
                "host": {},
            },
        )
        return True
    if path == "/api/pageviews":
        route.fulfill(status=200, json={"ok": True, "instances": {}})
        return True
    if path == "/api/build-proxy":
        route.fulfill(status=200, json={"ok": True, "enabled": False, "url": "", "network": ""})
        return True
    if path.startswith("/api/instances/"):
        iid = urllib.parse.unquote(path.rsplit("/", 1)[-1])
        row = next((r for r in state["rows"] if r["id"] == iid), {})
        route.fulfill(status=200, json={"ok": True, "instance": row, "manifest": {}})
        return True
    if path == "/api/port-pool":
        route.fulfill(
            status=200,
            json={
                "portPool": {
                    "start": 18000,
                    "end": 18999,
                    "total": 1000,
                    "allocated": 2,
                    "free": 998,
                    "bookedFree": 990,
                    "bindable": 988,
                    "probeEnabled": True,
                    "registryPorts": [18000],
                    "reservedPorts": [18001],
                    "occupancy": {"registry": [18000], "reserved": [18001], "systemInUse": [18100], "systemUnknown": [18200]},
                    "capacity": {"poolStart": 18000, "poolEnd": 18999, "total": 1000, "bindable": 988},
                    "conflicts": [
                        {"port": 18100, "reasons": ["system_in_use"]},
                        {"port": 18200, "reasons": ["system_unknown"]},
                    ],
                    "reservedLedgerError": None,
                }
            },
        )
        return True
    if path in ("/api/visibility/port-migration", "/api/port-migration/preview"):
        route.fulfill(
            status=200,
            json={
                "ok": True,
                "model": "visibility-v1",
                "digest": "mig-dig",
                "capacity": {
                    "targetPoolStart": 18000,
                    "targetPoolEnd": 18999,
                    "total": 1000,
                    "occupiedAfterPlan": 5,
                    "renumberNeeded": 1,
                    "remainingFree": 995,
                    "sufficient": True,
                },
                "blockers": ["示例冲突"],
                "links": [
                    {
                        "scope": "lan",
                        "protocol": "https",
                        "oldUrl": "https://old:9443/demo/",
                        "newUrl": "https://new:17843/demo/",
                        "status": "migrate",
                        "note": "换号",
                    }
                ],
                "warnings": ["备份后执行"],
            },
        )
        return True
    if path.startswith("/api/visibility/instances/") and path.endswith("/preview") and method == "POST":
        iid = urllib.parse.unquote(path.split("/")[4])
        body = json.loads(route.request.post_data or "{}")
        state["preview_bodies"].append((iid, body))
        route.fulfill(status=200, json={"ok": True, "preview": _p07_preview_for(state["snapshot"], iid, body)})
        return True
    if path.startswith("/api/visibility/instances/") and path.endswith("/apply") and method == "POST":
        iid = urllib.parse.unquote(path.split("/")[4])
        body = json.loads(route.request.post_data or "{}")
        state["apply_bodies"].append((iid, body))
        _p07_full_apply(state["snapshot"], iid, body)
        for row in state["rows"]:
            if row["id"] == iid:
                shares = list(body.get("httpShareScopes") or [])
                row["visibilityHttpShare"] = {
                    "status": "verified" if shares else "disabled",
                    "authorizedScopes": shares,
                    "corrupt": False,
                    "entries": (
                        [
                            {
                                "scope": s,
                                "verified": True,
                                "expected": True,
                                "actual": True,
                                "url": f"http://192.168.1.10:17880/{iid}/",
                            }
                            for s in shares
                        ]
                    ),
                    "riskReasons": [],
                }
        route.fulfill(status=200, json={"ok": True, "changed": True})
        return True
    return False


def test_p07_real_browser_share_flow_narrow_polling_order_and_repeat_submit(p07_static_server) -> None:
    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    state: dict = {
        "snapshot": _p07_snapshot(),
        "rows": [
            _p07_row("demo", ["lan", "tailscale"], ["lan"]),
            _p07_row("other", ["lan"], []),
        ],
        "polls": 0,
        "preview_bodies": [],
        "apply_bodies": [],
    }
    def handler(route) -> None:
        if _p07_serve_api_payloads(route, state):
            return
        route.fulfill(status=200, json={"ok": True})

    browser = None
    try:
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.add_init_script(
                """
                Object.defineProperty(navigator, "clipboard", {
                  configurable: true,
                  value: { writeText: () => Promise.reject(new Error("clipboard denied")) },
                });
                const __si = window.setInterval.bind(window);
                window.setInterval = (fn, ms, ...args) => __si(fn, ms >= 10000 ? 400 : ms, ...args);
                """
            )
            page.route("**/api/**", handler)
            page.goto(f"http://127.0.0.1:{p07_static_server}/", wait_until="domcontentloaded")
            page.wait_for_selector('tr:has([data-detail="demo"]) .network-badges .network-badge', timeout=10000)
            row_demo = page.locator('tr:has([data-detail="demo"])')
            row_other = page.locator('tr:has([data-detail="other"])')

            # 地址顺序变化（推荐列表先 Tailscale 后 LAN）仍显示正确的 LAN 主入口与 HTTP·LAN 分享链接。
            # 网络范围列仅保留状态徽章与私网/公网核心按钮，不再塞入多余的复制/关闭分享按钮；复制按钮位于各地址行右侧。
            assert row_demo.locator('a[href="https://192.168.1.10:17843/demo/"]').count() == 1
            assert row_demo.locator('a[href="http://192.168.1.10:17880/demo/"]').count() == 1
            assert "HTTP·LAN" not in row_demo.locator(".network-badges").inner_text()
            assert row_demo.locator('[data-op="network-copy-http"]').count() == 0
            assert row_demo.locator('[data-op="network-close-http"]').count() == 0
            assert row_demo.locator('[data-copy-http-share="lan"]').count() == 1
            assert row_other.locator('[data-copy-http-share="lan"]').count() == 0
            assert "HTTP·LAN" not in row_other.locator(".network-badges").inner_text()

            # 切换到 Tailscale 视图：只显示 Tailscale 地址，不显示 LAN 的 HTTP 分享链接或复制按钮。
            picker = page.locator(".th-address .address-modes")
            picker.locator("label").nth(1).click()
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=tailscale]').checked"
            )
            assert row_demo.locator('a[href="https://100.64.0.9:17843/demo/"]').count() == 1
            assert row_demo.locator('a[href="http://192.168.1.10:17880/demo/"]').count() == 0
            assert row_demo.locator('[data-copy-http-share="lan"]').count() == 0
            picker.locator("label").nth(0).click()
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=lan]').checked"
            )

            # 轮询：服务端返回地址顺序与 LAN 主入口变化后，列表按修订更新为最新 HTTPS 主入口。
            polls_before = state["polls"]
            state["snapshot"] = _p07_snapshot(
                demo_recommended_order="lan-first",
                demo_lan_url="https://192.168.1.10:17843/demo-v2/",
            )
            state["rows"][0]["visibilityPrivateUrls"]["lan"] = "https://192.168.1.10:17843/demo-v2/"
            page.wait_for_function(
                """() => {
                  const row = document.querySelector('tr:has([data-detail="demo"])');
                  return row && row.querySelector('a[href="https://192.168.1.10:17843/demo-v2/"]');
                }""",
                timeout=10000,
            )
            assert state["polls"] > polls_before
            picker.locator("label").nth(1).click()
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=tailscale]').checked"
            )
            assert row_demo.locator('a[href="https://100.64.0.9:17843/demo/"]').count() == 1
            picker.locator("label").nth(0).click()
            page.wait_for_function(
                "() => document.querySelector('input[name=address-mode][value=lan]').checked"
            )

            # 窄屏：打开 other 私网设置，自动预览开启 LAN HTTP，重复点击只提交一次；剪贴板拒绝显示手工复制。
            page.set_viewport_size({"width": 390, "height": 844})
            row_other.locator('[data-op="network-private"]').click()
            panel = page.locator("[data-visibility-panel]")
            panel.wait_for(timeout=10000)
            private = page.locator('[data-section="instance-private"] [data-instance-id="other"]')
            private.wait_for(timeout=5000)
            assert private.evaluate("el => el.scrollWidth <= el.clientWidth")
            assert not page.locator('[data-visibility-panel]').evaluate(
                "el => el.scrollWidth > el.clientWidth + 1"
            )
            # 默认值按钮在 LAN/Tailscale 上方；LAN 与 Tailscale 分行展示；未勾选 Tailscale 时不显示其 HTTP 分享选项。
            defaults_box = private.locator("[data-private-defaults-row]").bounding_box()
            lan_box = private.locator('[data-private-scope-row="lan"]').bounding_box()
            ts_box = private.locator('[data-private-scope-row="tailscale"]').bounding_box()
            assert defaults_box and lan_box and ts_box
            assert defaults_box["y"] < lan_box["y"] < ts_box["y"]
            check = private.locator('[data-http-share="lan"]')
            assert check.is_enabled() and not check.is_checked()
            assert private.locator('[data-http-share="tailscale"]').count() == 0
            # 勾选 Tailscale 后，其 HTTP 分享选项才出现（因尚未生效 HTTPS 入口仍为禁用态），取消后再次隐藏。
            ts_primary = private.locator('[data-private-scope-row="tailscale"] .visibility-scope-primary input[type="checkbox"]')
            ts_primary.check()
            assert private.locator('[data-http-share="tailscale"]').is_disabled()
            ts_primary.uncheck()
            assert private.locator('[data-http-share="tailscale"]').count() == 0
            check.check()
            private.locator(".visibility-preview").wait_for(timeout=10000)
            assert state["preview_bodies"][-1][0] == "other"
            assert state["preview_bodies"][-1][1].get("httpShareScopes") == ["lan"]
            assert state["preview_bodies"][-1][1].get("private") == ["lan"]
            copy_apply = private.locator("[data-http-share-apply-copy]")
            copy_apply.wait_for(timeout=5000)
            assert "确认开启并复制 LAN HTTP 链接" in copy_apply.inner_text()
            assert len(state["apply_bodies"]) == 0
            copy_apply.evaluate("btn => { btn.click(); btn.click(); }")
            page.wait_for_selector("[data-manual-copy] input", timeout=10000)
            manual = page.locator("[data-manual-copy] input")
            assert manual.input_value() == "http://192.168.1.10:17880/other/"
            assert len(state["apply_bodies"]) == 1
            assert state["apply_bodies"][0][0] == "other"
            assert state["apply_bodies"][0][1].get("confirmed") is True
            assert state["apply_bodies"][0][1].get("httpShareScopes") == ["lan"]
            page.keyboard.press("Escape")

            # 弹窗已关闭时从地址行复制失败：手动复制框必须在页面上可见。
            row_copy = page.locator('[data-copy-http-share="lan"]').first
            row_copy.wait_for(timeout=10000)
            row_copy.click()
            floating = page.locator("[data-manual-copy-global] input")
            floating.wait_for(state="visible", timeout=5000)
            assert floating.input_value().startswith("http://192.168.1.10:17880/")
            page.locator("[data-manual-copy-global] button").click()
            floating.wait_for(state="detached", timeout=5000)

            # 切回 demo：已有 HTTP 分享勾选状态独立，显示 HTTPS 主入口与弹窗内关闭入口；关闭预览列出失效链接。
            page.set_viewport_size({"width": 1280, "height": 900})
            row_demo.locator('[data-op="network-private"]').click()
            panel.wait_for(timeout=10000)
            private_demo = page.locator('[data-section="instance-private"] [data-instance-id="demo"]')
            private_demo.wait_for(timeout=5000)
            assert private_demo.locator('[data-http-share="lan"]').is_checked()
            assert "192.168.1.10:17843/demo-v2/" in private_demo.locator('[data-primary-https="lan"]').inner_text()
            assert "http://192.168.1.10:17880/demo/" in private_demo.locator('[data-share-links]').inner_text()
            private_demo.locator('[data-close-http][data-scope="lan"]').click()
            warning = page.locator("[data-share-close-warning]")
            warning.wait_for(timeout=10000)
            assert "http://192.168.1.10:17880/demo/" in warning.inner_text()
            assert "HTTPS 主入口保留" in warning.inner_text()
            page.keyboard.press("Escape")
            assert not errors, errors
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass


def test_p07_real_browser_diagnostics_risk_gateway_and_share_risk_action(p07_static_server) -> None:
    from tests.scripts._browser import launch_chrome, require_playwright_sync

    sync_api = require_playwright_sync()
    recovering = {
        "restricted": False,
        "blocked": False,
        "expectedGateway": "caddy",
        "actualGateway": None,
        "allowedGateway": "caddy",
        "running": False,
        "state": "recovering",
        "reasons": [],
        "restrictions": [],
        "steps": ["人工检查网关"],
        "recovery": {
            "failureCategory": "process_exit",
            "recoveryAttempts": 2,
            "recoveryNextRetryAt": "2026-12-28T10:00:30+08:00",
            "recoverySteps": ["查看 caddy 日志"],
        },
    }
    snapshot = _p07_snapshot(gateway=recovering, demo_share="risk")
    rows = [
        _p07_row("demo", ["lan", "tailscale"], ["lan"]),
        _p07_row("other", ["lan"], []),
    ]
    rows[0]["visibilityHttpShare"]["status"] = "risk"
    rows[0]["visibilityHttpShare"]["entries"][0]["verified"] = False
    rows[0]["visibilityHttpShare"]["entries"][0]["risk"] = "残留 HTTP 入口"
    state: dict = {
        "snapshot": snapshot,
        "rows": rows,
        "polls": 0,
        "preview_bodies": [],
        "apply_bodies": [],
    }

    def handler(route) -> None:
        if _p07_serve_api_payloads(route, state):
            return
        route.fulfill(status=200, json={"ok": True})

    browser = None
    try:
        with sync_api.sync_playwright() as pw:
            browser = launch_chrome(pw)
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/api/**", handler)
            page.goto(f"http://127.0.0.1:{p07_static_server}/", wait_until="domcontentloaded")
            page.wait_for_selector("[data-gateway-banner]", timeout=10000)
            banner = page.locator("[data-gateway-banner]").first
            text = banner.inner_text()
            assert "恢复中" in text and "已尝试 2 次" in text
            assert "process_exit" in text and "10:00:30" in text
            assert page.locator('[data-gateway-banner]').first.get_attribute("data-gateway-state") == "recovering"
            risk_banner = page.locator("[data-open-risks]")
            risk_banner.wait_for(timeout=5000)
            assert "HTTP 分享风险：demo" in risk_banner.locator("xpath=ancestor::div[contains(@class,'capability-banner')]").inner_text()

            # 工作区网络设置：诊断区展示容量/冲突/迁移前后地址，风险区列出 HTTP 分享风险并可进入处理。
            page.locator(".topbar [data-network-settings]").click()
            panel = page.locator("[data-visibility-panel]")
            panel.wait_for(timeout=10000)
            panel_text = panel.inner_text()
            assert "人工检查网关" in page.locator("[data-visibility-panel]").inner_text()
            assert "查看 caddy 日志" in panel_text
            assert "恢复中" in panel_text
            diag = page.locator('[data-section="diagnostics"]')
            diag.wait_for(timeout=10000)
            cap = page.locator("[data-port-capacity]")
            cap.wait_for(timeout=10000)
            cap_text = cap.inner_text()
            for bit in ("账面余量 990", "可绑定 988", "系统已占用 1", "系统未知 1"):
                assert bit in cap_text, cap_text
            conflicts = page.locator("[data-port-conflicts]")
            assert conflicts.count() == 1
            conflict_text = conflicts.inner_text()
            assert "18100" in conflict_text and "系统已占用" in conflict_text
            assert "18200" in conflict_text and "系统占用未知" in conflict_text
            assert "registry_allocated" not in conflict_text
            mig = page.locator("[data-port-migration]")
            mig.wait_for(timeout=10000)
            mig_text = mig.inner_text()
            assert "mig-dig" in mig_text and "18000-18999" in mig_text
            assert "https://old:9443/demo/" in mig_text and "https://new:17843/demo/" in mig_text
            assert "示例冲突" in page.locator("[data-migration-blockers]").inner_text()
            assert "备份后执行" in page.locator("[data-migration-warnings]").inner_text()
            risk_rows = page.locator("[data-support-http-risks]")
            assert risk_rows.count() == 1
            risk_row = page.locator('[data-support-http-risk="demo:lan"]')
            assert "残留 HTTP 入口" in risk_row.inner_text()
            assert "未核实链接不可复制" in risk_row.inner_text()
            risk_row.locator("[data-open-share-risk]").click()
            private_demo = page.locator('[data-section="instance-private"] [data-instance-id="demo"]')
            private_demo.wait_for(timeout=10000)
            warning = page.locator("[data-share-close-warning]")
            warning.wait_for(timeout=10000)
            warn_text = warning.inner_text()
            assert "http://192.168.1.10:17880/demo/" in warn_text
            assert "HTTPS 主入口保留" in warn_text
            assert "192.168.1.10:17843/demo/" in private_demo.locator('[data-primary-https="lan"]').inner_text()
            # 窄屏不溢出
            page.set_viewport_size({"width": 390, "height": 844})
            assert private_demo.evaluate("el => el.scrollWidth <= el.clientWidth")
            assert not page.locator("[data-visibility-panel]").evaluate(
                "el => el.scrollWidth > el.clientWidth + 1"
            )
            assert not errors, errors
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass


def test_http_share_copy_helper_rejects_backend_primary_and_policy_risks() -> None:
    _run_node(
        f"""
const context = {{ window: {{}}, URL }};
vm.runInNewContext(fs.readFileSync({str(HELPERS_JS)!r}, "utf8"), context);
const LWA = context.window.LWA;
const entry = {{
  scope: "lan", expected: true, actual: true, verified: true,
  httpsPreserved: true, risk: "", url: "http://192.168.1.10:17880/demo/"
}};
assert.strictEqual(LWA.httpShareEntryUrl(entry), entry.url);
const inst = {{
  authorized: {{ httpShareScopes: ["lan"] }},
  hostPort: {{ status: "missing" }},
  httpShare: {{ status: "verified", authorizedScopes: ["lan"], entries: [entry], riskReasons: [] }}
}};
const down = LWA.httpShareInfo(inst, "lan");
assert.strictEqual(down.verified, false);
assert.strictEqual(down.url, "");
assert.ok(down.risk.includes("后端"));
assert.ok(!LWA.httpShareLineHtml(down, "lan").includes("<a "));
const noPrimary = Object.assign({{}}, entry, {{ httpsPreserved: false }});
assert.strictEqual(LWA.httpShareEntryUrl(noPrimary), "");
const drifted = Object.assign({{}}, entry, {{ risk: "实际 LAN 来源限制与当前授权不一致" }});
assert.strictEqual(LWA.httpShareEntryUrl(drifted), "");
"""
    )


@pytest.mark.parametrize("event", ["stale", "missing", "revoked", "disabled"])
def test_bug1618_1619_chrome_share_snapshot(p07_static_server, event: str) -> None:
    """从真实详情抽屉和私网弹窗验证失效链接和未开启分享的误报。"""
    from tests.scripts._browser import launch_chrome, require_playwright_sync

    row = _p07_row("demo", ["lan", "tailscale"], ["lan"])
    state = {"rows": [row], "snapshot": _p07_snapshot(), "polls": 0}
    if event == "disabled":
        row = _p07_row("demo", ["lan", "tailscale"], [])
        state["rows"] = [row]
        state["snapshot"] = _p07_snapshot(demo_share="disabled")
        state["snapshot"]["instances"]["demo"]["hostPort"] = {"status": "missing"}

    def handler(route):
        if route.request.url.endswith("/api/instances/demo"):
            route.fulfill(json={"ok": True, "instance": row})
        elif not _p07_serve_api_payloads(route, state):
            route.fulfill(json={"ok": True})

    with require_playwright_sync().sync_playwright() as pw:
        browser = launch_chrome(pw)
        try:
            page = browser.new_page()
            page.set_default_timeout(5000)
            page.route("**/api/**", handler)
            page.goto(f"http://127.0.0.1:{p07_static_server}/")
            page.wait_for_selector('tr:has([data-detail="demo"]) .network-badge')
            if event == "disabled":
                page.locator('tr:has([data-detail="demo"]) [data-op="network-private"]').click()
                page.wait_for_selector('[data-http-share="lan"]')
                assert page.locator("[data-http-share-info]").count() == 0
                assert "未授权的残留" not in page.locator("dialog[open]").inner_text()
                return
            page.locator('[data-detail="demo"]').click()
            share = page.locator('.drawer-body [data-detail-http-share="lan"]')
            share.locator("a").wait_for()
            assert share.locator("[data-copy-url]").count() == 1
            # 在两次轮询之间只替换一份状态，保留行和详情中的旧 URL。
            page.evaluate("""async (event) => {
                const vm = document.querySelector('#app')._vnode.component.proxy;
                if (event === 'stale') vm.visibility.stale = true;
                if (event === 'missing') vm.instances = [];
                if (event === 'revoked')
                    vm.visibility.snapshot.instances.demo.authorized.httpShareScopes = [];
                vm.refreshDetailAddressMode();
                await vm.$nextTick();
            }""", event)
            assert share.locator("a, [data-copy-url]").count() == 0
        finally:
            browser.close()
