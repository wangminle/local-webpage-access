"""管理页前端脚本测试（DEV-046 Vue 3 重构后）。

DEV-046 把纯渲染函数抽到 ``helpers.js``（``window.LWA`` / ``__LWA_TEST_HOOKS__``），
``app.js`` 改为 Vue 3 工厂（``createManagerApp``，依赖注入）。本测试：

* 在 Node vm 中加载 helpers.js，验证纯函数输出（无 DOM/Vue 依赖）；
* 加载 app.js，用桩 createApp + 桩 deps 构造组件，验证响应式结构与方法挂接
  （冒烟测试：模板/数据/方法齐全，不真正挂载）。
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "local_webpage_access" / "manager_static"
HELPERS_JS = STATIC / "helpers.js"
APP_JS = STATIC / "app.js"
STYLE_CSS = STATIC / "style.css"


# 共享的 vm 上下文骨架（window/document/location 等桩）
_VM_PRELUDE = """
const fs = require("node:fs");
const vm = require("node:vm");
"""


def _run(script: str, env: dict[str, str] | None = None) -> None:
    run_env = {**os.environ, **(env or {})}
    subprocess.run(["node", "-e", _VM_PRELUDE + script], check=True, env=run_env)


def _load_helpers_body() -> str:
    return f'fs.readFileSync({str(HELPERS_JS)!r}, "utf8")'


def _load_app_body() -> str:
    return f'fs.readFileSync({str(APP_JS)!r}, "utf8")'


def _css_rule(css: str, selector: str) -> str:
    """返回简单选择器对应的声明块。"""
    marker = selector + " {"
    start = css.index(marker) + len(marker)
    return css[start : css.index("}", start)]


def test_imp066_detail_warning_is_visible_and_escaped() -> None:
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
context.window.LWA.createManagerApp(
  {{createApp: component => {{ return {{}}; }}}},
  {{fetch: () => Promise.resolve({{ok: true, json: () => Promise.resolve({{}})}})}}
);
const render = context.window.__LWA_TEST_HOOKS__.renderDetailHtml;
const warning = '启动命令使用框架开发服务器 <img src=x onerror=alert(1)>（IMP-066）';
const html = render({{instance: {{id: 'demo'}}, manifest: {{}}, devServerWarning: warning}}, 'lan', null);
assert.ok(html.includes('dev-server-fallback-alert'));
assert.ok(html.includes('role="alert"'));
assert.ok(html.includes('&lt;img src=x onerror=alert(1)&gt;'));
assert.ok(!html.includes('<img src=x'));
assert.ok(!render({{instance: {{}}, manifest: {{}}, devServerWarning: null}}, 'lan', null).includes('IMP-066'));
"""
    )


def test_build_proxy_detection_fills_only_draft_and_preserves_it_when_empty() -> None:
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root;
let result = {{url: "http://127.0.0.1:7890"}};
let requests = [];
context.window.LWA.createManagerApp(
  {{createApp: component => {{ root = component; return {{}}; }}}},
  {{fetch: (path, opts) => {{ requests.push([path, opts.method]); return Promise.resolve({{
    ok: true, json: () => Promise.resolve(result)
  }}); }}}}
);
const state = root.data();
state.buildProxy.draftUrl = "http://old:8080";
async function run() {{
  root.methods.detectBuildProxy.call(state);
  assert.strictEqual(state.buildProxy.detecting, true);
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(state.buildProxy.draftUrl, "http://127.0.0.1:7890");
  assert.strictEqual(state.buildProxy.draftEnabled, false);
  assert.strictEqual(state.buildProxy.detecting, false);
  result = {{url: ""}};
  root.methods.detectBuildProxy.call(state);
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(state.buildProxy.draftUrl, "http://127.0.0.1:7890");
  assert.ok(state.buildProxy.error.includes("未检测到"));
  assert.deepStrictEqual(requests.map(r => r[0]), ["/api/build-proxy/detect", "/api/build-proxy/detect"]);
  assert.ok(requests.every(r => !r[1]));
}}
run().catch(e => {{ console.error(e); process.exitCode = 1; }});
"""
    )


def test_instance_table_matches_v069_layout_except_two_line_name_clamp() -> None:
    """BUG-414：完整恢复 V0.6.9 列宽规则，仅保留名称两行省略。

    ADJ-048：名称列 max-width 220→440（访问地址改两行排版后宽度让渡），
    其余「自动布局 + 无显式 width」约束不变。
    2026-09-17 排版优化（用户要求列表可读性）：名称列允许 min-width 防挤压
    下限——13 列全 nowrap 时压缩全落在唯一可换行的名称列，中文逐字换行成
    竖条（行高 130px+）。下限只防退化，不参与宽度分配，仍非显式 width。
    """
    css = STYLE_CSS.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    table_rule = _css_rule(css, "table.instances")
    name_cell_rule = _css_rule(css, ".cell-name")
    name_button_rule = _css_rule(css, ".cell-name-btn")
    ops_column_rule = _css_rule(css, ".col-ops")
    name_cell_declarations = {line.strip() for line in name_cell_rule.splitlines()}
    name_button_declarations = {line.strip() for line in name_button_rule.splitlines()}

    assert "table-layout: fixed" not in table_rule
    assert ".col-name" not in css
    assert "col-name" not in app_js
    assert "max-width: 440px" in name_cell_rule
    assert not any(line.startswith("width:") for line in name_cell_declarations)
    assert any(
        line.startswith("min-width: 200px") for line in name_cell_declarations
    )
    # ADJ-050：操作列 200→300px（9 按钮两行收纳；技术栈网格 3→2 列让渡宽度）
    assert "min-width: 300px" in ops_column_rule
    assert "width: 240px" not in ops_column_rule
    assert "display: -webkit-box" in name_button_rule
    assert "max-width: 100%" in name_button_rule
    assert not any(line.startswith("width:") for line in name_button_declarations)
    assert "-webkit-line-clamp: 2" in name_button_rule
    assert "-webkit-box-orient: vertical" in name_button_rule
    assert "white-space: normal" in name_button_rule
    assert "overflow-wrap: anywhere" in name_button_rule
    assert "white-space: nowrap" not in name_button_rule


def test_helpers_format_local_date_time() -> None:
    """更新时间一律换算到本机时区显示（带时区的 ISO 也要转本地，而非保留源时区）。"""
    # 固定本机时区，避免测试机时区差异导致断言漂移
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}} }},
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
const f = context.window.__LWA_TEST_HOOKS__.formatLocalDateTime;
// UTC 时间换算到本地（+08:00）
assert.strictEqual(f("2026-07-15T02:00:00+00:00"), "2026-07-15 10:00:00(UTC+8)");
assert.strictEqual(f("2026-07-15T02:00:00Z"), "2026-07-15 10:00:00(UTC+8)");
// 源时区即本地时区，时间不变
assert.strictEqual(f("2026-07-07T10:08:00+08:00"), "2026-07-07 10:08:00(UTC+8)");
// 源时区非本地需换算：02:38+05:30 == 05:08+08:00
assert.strictEqual(f("2026-07-07T02:38:00+05:30"), "2026-07-07 05:08:00(UTC+8)");
assert.strictEqual(f(""), "—");
""",
        env={"TZ": "Asia/Shanghai"},
    )


def test_helpers_status_badges_and_actionable() -> None:
    """DEV-043：gateway_down/config_invalid 应有中文徽章与连字符 class。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;

assert.strictEqual(h.statusLabel("gateway_down"), "网关不可达");
assert.strictEqual(h.statusLabel("config_invalid"), "配置无效");
assert.strictEqual(h.statusLabel("running"), "运行中");

const gw = h.badgeHtml("gateway_down");
assert.ok(gw.indexOf("badge-gateway-down") !== -1, gw);
assert.ok(gw.indexOf("网关不可达") !== -1, gw);
const cfg = h.badgeHtml("config_invalid");
assert.ok(cfg.indexOf("badge-config-invalid") !== -1, cfg);

assert.strictEqual(h.isActionableStatus("pending"), true);
assert.strictEqual(h.isActionableStatus("failed"), true);
assert.strictEqual(h.isActionableStatus("gateway_down"), true);
assert.strictEqual(h.isActionableStatus("config_invalid"), true);
assert.strictEqual(h.isActionableStatus("running"), false);
assert.strictEqual(h.isActionableStatus("stopped"), false);
"""
    )


def test_helpers_applyfilters_with_explicit_state() -> None:
    """IMP-019：applyFilters(rows, filters) 支持文本搜索/状态/形态/仅冗余/仅待处理。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const apply = context.window.__LWA_TEST_HOOKS__.applyFilters;

const rows = [
  {{ id: "alpha", name: "Alpha", status: "running", servingMode: "shared-static", runtime: "shared-static", kind: "static", stack: ["vite"], routeHost: "alpha", redundant: false }},
  {{ id: "beta", name: "Beta", status: "stopped", servingMode: "container", runtime: "docker-compose", kind: "python", stack: ["fastapi"], routeHost: "", redundant: true }},
  {{ id: "gamma", name: "Gamma", status: "failed", servingMode: "shared-static", runtime: "shared-static", kind: "static", stack: [], routeHost: "", redundant: true }}
];
function ids(r) {{ return r.map(function (x) {{ return x.id; }}); }}
const all = {{ search: "", status: "", form: "", pending: false, redundant: false }};

assert.deepStrictEqual(ids(apply(rows, all)), ["alpha", "beta", "gamma"]);
assert.deepStrictEqual(ids(apply(rows, {{ search: "beta" }})), ["beta"]);
assert.deepStrictEqual(ids(apply(rows, {{ status: "running" }})), ["alpha"]);
assert.deepStrictEqual(ids(apply(rows, {{ form: "container" }})), ["beta"]);
assert.deepStrictEqual(ids(apply(rows, {{ redundant: true }})), ["beta", "gamma"]);
assert.deepStrictEqual(ids(apply(rows, {{ pending: true }})), ["gamma"]);
assert.deepStrictEqual(ids(apply(rows, {{ status: "stopped", redundant: true }})), ["beta"]);
"""
    )


def test_helpers_opshtml_enables_path_alias_for_container() -> None:
    """BUG-085：容器实例路径别名按钮应可用；进行中态禁用。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const opsHtml = context.window.__LWA_TEST_HOOKS__.opsHtml;

function btn(html, op) {{
  var i = html.indexOf('data-op="' + op + '"');
  assert.ok(i !== -1, "missing op=" + op);
  return html.slice(i, html.indexOf(">", i) + 1);
}}

var container = opsHtml({{ id: "api", name: "api", status: "running", runtime: "docker-compose", servingMode: "container", stack: ["fastapi"], redundant: false }});
assert.ok(btn(container, "path-alias").indexOf("disabled") === -1);

var stat = opsHtml({{ id: "demo", name: "demo", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }});
assert.ok(btn(stat, "path-alias").indexOf("disabled") === -1);

var pending = opsHtml({{ id: "p", name: "p", status: "pending", runtime: "docker-compose", servingMode: "container", stack: [], redundant: false }});
assert.ok(btn(pending, "path-alias").indexOf("disabled") !== -1);
assert.ok(btn(pending, "start").indexOf("disabled") !== -1, "真·pending 仍禁用启动");

var stopped = opsHtml({{ id: "s", name: "s", status: "stopped", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }});
assert.ok(btn(stopped, "start").indexOf("disabled") === -1, "识别成功后的 stopped 必须可启动");
"""
    )


def test_helpers_opshtml_allows_update_from_dir_when_pending() -> None:
    """BUG-445：folder 源 pending 时「从源更新」须可用，启动仍禁用。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const opsHtml = context.window.__LWA_TEST_HOOKS__.opsHtml;

function btn(html, op) {{
  var i = html.indexOf('data-op="' + op + '"');
  assert.ok(i !== -1, "missing op=" + op);
  return html.slice(i, html.indexOf(">", i) + 1);
}}

var pendingFolder = opsHtml({{
  id: "pf", name: "pf", status: "pending",
  runtime: "shared-static", servingMode: "shared-static", stack: [],
  redundant: false, sourceKind: "folder"
}});
assert.ok(btn(pendingFolder, "update-from-dir").indexOf("disabled") === -1,
  "folder+pending 须允许从源更新以自愈");
assert.ok(btn(pendingFolder, "start").indexOf("disabled") !== -1,
  "pending 启动仍须禁用");

var buildingFolder = opsHtml({{
  id: "bf", name: "bf", status: "building",
  runtime: "docker-compose", servingMode: "container", stack: [],
  redundant: false, sourceKind: "folder"
}});
assert.ok(btn(buildingFolder, "update-from-dir").indexOf("disabled") !== -1,
  "building 时仍须禁用从源更新");
"""
    )


def test_helpers_rowhtml_includes_pageview_cell() -> None:
    """DEV-061：整行 HTML 应包含浏览量单元格，且点击按钮带 data-op=pageview。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;

var html = h.rowHtml({{ id: "demo", name: "demo", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], updatedAt: "2026-07-09T10:00:00+08:00", redundant: false }}, {{ demo: {{ hits: 42, uniqueIps: 3, source: "builtin" }} }});
assert.ok(html.indexOf("pageview-btn") !== -1, html);
assert.ok(html.indexOf("data-op=\\"pageview\\"") !== -1, html);
assert.ok(html.indexOf(">42<") !== -1, html);

// 无浏览量数据 → 占位横线
var html2 = h.rowHtml({{ id: "x", name: "x", status: "stopped", runtime: "docker-compose", servingMode: "container", stack: [], redundant: false }}, {{}});
assert.ok(html2.indexOf("cell-muted") !== -1, html2);
"""
    )


def test_helpers_urlhtml_two_line_layout() -> None:
    """访问地址两行排版：端口/本机在第一行，路径别名独立第二行（块级堆叠）。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const urlHtml = context.window.__LWA_TEST_HOOKS__.urlHtml;

// 三者齐全：端口/本机在第一个 .url-line，别名独占 .url-line.url-alias
var html = urlHtml({{
  lanUrl: "http://192.168.1.10:8080/", localhostUrl: "http://127.0.0.1:8080/",
  routeUrl: "http://127.0.0.1/apps/demo/", routeHost: "demo"
}});
assert.ok(html.indexOf("url-lines") !== -1, html);
var firstLine = html.slice(html.indexOf('class="url-line"'), html.indexOf('class="url-line url-alias"'));
assert.ok(firstLine.indexOf(">端口</a>") !== -1, firstLine);
assert.ok(firstLine.indexOf(">本机</a>") !== -1, firstLine);
assert.ok(firstLine.indexOf("路径别名") === -1, "别名链接不得出现在第一行: " + firstLine);
var aliasLine = html.slice(html.indexOf('class="url-line url-alias"'));
assert.ok(aliasLine.indexOf("路径别名入口") !== -1, aliasLine);
assert.ok(aliasLine.indexOf(">/demo/</a>") !== -1, aliasLine);

// 无别名：仅一行端口/本机，且无 .url-alias
var htmlNoAlias = urlHtml({{
  lanUrl: "http://192.168.1.10:8080/", localhostUrl: "http://127.0.0.1:8080/"
}});
assert.ok(htmlNoAlias.indexOf("url-alias") === -1, htmlNoAlias);
assert.ok(htmlNoAlias.indexOf(">端口</a>") !== -1, htmlNoAlias);

// 仅别名：第一行不存在，别名仍在第二行容器
var htmlAliasOnly = urlHtml({{
  routeUrl: "http://127.0.0.1/apps/demo/", routeHost: "demo"
}});
assert.ok(htmlAliasOnly.indexOf(">端口</a>") === -1, htmlAliasOnly);
assert.ok(htmlAliasOnly.indexOf('class="url-line url-alias"') !== -1, htmlAliasOnly);

// 全空：占位横线
var htmlEmpty = urlHtml({{}});
assert.ok(htmlEmpty.indexOf("cell-muted") !== -1, htmlEmpty);
assert.ok(htmlEmpty.indexOf("url-line") === -1, htmlEmpty);

// WSL NAT：guest 地址改称「宿主」，另给局域网候选
var htmlWsl = urlHtml({{
  lanUrl: "http://172.22.148.94:18000/", localhostUrl: "http://127.0.0.1:18000/",
  lanReachability: "windows-host", hostLanUrl: "http://10.180.105.74:8080/hello-lwa/"
}});
assert.ok(htmlWsl.indexOf(">宿主</a>") !== -1, htmlWsl);
assert.ok(htmlWsl.indexOf(">端口</a>") === -1, htmlWsl);
assert.ok(htmlWsl.indexOf(">局域网候选</a>") !== -1, htmlWsl);
assert.ok(htmlWsl.indexOf("不是局域网") !== -1, htmlWsl);

var htmlVerified = urlHtml({{
  lanUrl: "http://172.22.148.94:18000/", localhostUrl: "http://127.0.0.1:18000/",
  lanReachability: "windows-host", lanExposure: "externally-verified",
  hostLanUrl: "http://10.180.105.74:8080/hello-lwa/"
}});
assert.ok(htmlVerified.indexOf(">局域网</a>") !== -1, htmlVerified);
assert.ok(htmlVerified.indexOf(">局域网候选</a>") === -1, htmlVerified);
assert.ok(htmlVerified.indexOf("已从其他局域网设备验证") !== -1, htmlVerified);
"""
    )


def test_helpers_urlhtml_recommends_alias_entry_for_alias_instances() -> None:
    """#156：设置了别名的实例，别名入口标「推荐」，端口链接 tooltip 提示按别名构建会白屏。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
const urlHtml = context.window.__LWA_TEST_HOOKS__.urlHtml;

var withAlias = urlHtml({{
  lanUrl: "http://192.168.1.10:18000/", localhostUrl: "http://127.0.0.1:18000/",
  routeUrl: "http://192.168.1.10:8080/funasr/", routeHost: "funasr"
}});
var aliasAt = withAlias.indexOf('class="url-line url-alias"');
assert.ok(aliasAt > 0, withAlias);
var portLine = withAlias.slice(0, aliasAt), aliasLine = withAlias.slice(aliasAt);
assert.ok(aliasLine.indexOf("alias-preferred") !== -1, aliasLine);
assert.ok(aliasLine.indexOf("推荐") !== -1, aliasLine);
assert.ok(portLine.indexOf("白屏") !== -1, portLine);          // 端口链接 tooltip 提示
assert.ok(portLine.indexOf("/funasr/") !== -1, portLine);       // 指向正确别名入口
assert.ok(aliasLine.indexOf(">/funasr/</a>") !== -1, aliasLine); // 既有结构不变

// 无别名：不出现推荐徽标与白屏提示
var noAlias = urlHtml({{ lanUrl: "http://192.168.1.10:18000/", localhostUrl: "http://127.0.0.1:18000/" }});
assert.ok(noAlias.indexOf("alias-preferred") === -1, noAlias);
assert.ok(noAlias.indexOf("白屏") === -1, noAlias);

// tailscale 模式同样推荐别名入口
var ts = urlHtml({{
  lanUrl: "http://192.168.1.10:18000/", routeUrl: "http://192.168.1.10:8080/funasr/", routeHost: "funasr"
}}, "tailscale", "100.1.2.3");
assert.ok(ts.indexOf("alias-preferred") !== -1, ts);

// Windows 局域网候选：指向别名路径时不标白屏；回退到端口直达时标白屏提示
function tagFor(html, href) {{
  var start = html.indexOf('<a href="' + href + '"');
  assert.ok(start !== -1, html);
  var end = html.indexOf(">", start);
  return html.slice(start, end + 1);
}}
var wslAlias = urlHtml({{
  lanUrl: "http://172.22.0.2:18000/",
  hostLanUrl: "http://192.168.1.20:8080/funasr/",
  routeUrl: "http://172.22.0.2:8080/funasr/",
  routeHost: "funasr"
}});
assert.ok(tagFor(wslAlias, "http://192.168.1.20:8080/funasr/").indexOf("白屏") === -1, wslAlias);

var wslDirect = urlHtml({{
  lanUrl: "http://172.22.0.2:18000/",
  hostLanUrl: "http://192.168.1.20:18000/",
  routeUrl: "http://172.22.0.2:8080/funasr/",
  routeHost: "funasr"
}});
assert.ok(tagFor(wslDirect, "http://192.168.1.20:18000/").indexOf("白屏") !== -1, wslDirect);
"""
    )


def test_helpers_rowhtml_detail_entry_is_keyboard_accessible() -> None:
    """BUG-170：详情入口须为可聚焦按钮（非仅 click 的 td）。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;
var html = h.rowHtml({{ id: "demo", name: "演示站", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }}, {{}});
assert.ok(html.indexOf("<button") !== -1, html);
assert.ok(html.indexOf('data-detail="demo"') !== -1, html);
assert.ok(html.indexOf("aria-label") !== -1, html);
assert.ok(html.indexOf('type="button"') !== -1, html);
"""
    )


def test_vue_template_has_basic_a11y_hooks() -> None:
    """BUG-170：筛选控件、图标按钮与 toast 须有基础无障碍属性。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let capturedRoot = null;
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
const t = capturedRoot.template;
assert.ok(t.indexOf('aria-label="搜索实例"') !== -1 || t.indexOf("aria-label='搜索实例'") !== -1, t);
assert.ok(t.indexOf('aria-label="按状态筛选"') !== -1, t);
assert.ok(t.indexOf('aria-label="按形态筛选"') !== -1, t);
assert.ok(t.indexOf('aria-live="polite"') !== -1, t);
assert.ok(t.indexOf('aria-label="立即刷新"') !== -1, t);
assert.ok(t.indexOf('aria-label="关闭详情"') !== -1, t);
"""
    )


def test_vue_app_factory_builds_valid_root_component() -> None:
    """DEV-046：createManagerApp 用桩 createApp 构造组件，结构与方法齐全（冒烟）。

    不真正挂载（无 DOM/Vue 运行时），仅验证：
    * 工厂返回 {app, mount}；
    * 根组件含 data/methods/computed/template；
    * 关键方法（onTableClick/refresh/openPageview 等）已挂接；
    * tbodyHtml 计算属性复用 helpers.rowHtml 输出（含浏览量列）。
    """
    _run(
        f"""
const assert = require("node:assert");

const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
// 先加载 helpers.js（定义 window.LWA），再加载 app.js（定义 createManagerApp）
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const createManagerApp = context.window.LWA.createManagerApp;
assert.strictEqual(typeof createManagerApp, "function");

let capturedRoot = null;
const stubApp = {{ mount: function (el) {{ return {{ el: el }}; }} }};
const handle = createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return stubApp; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
assert.strictEqual(typeof handle.mount, "function");
assert.ok(capturedRoot, "createApp 应收到根组件");
assert.strictEqual(typeof capturedRoot.data, "function");
assert.strictEqual(typeof capturedRoot.template, "string");
assert.ok(capturedRoot.template.indexOf("v-html=\\"tbodyHtml\\"") !== -1, "模板应含表格 v-html");
assert.ok(capturedRoot.template.indexOf("importmap") === -1);

// 方法挂接（issue #31：removeRedundant 已拆为 openRedundantDialog / submitRedundantDialog）
["refresh", "onTableClick", "openDetail", "openLogs", "openPathAlias", "openPageview", "openRedundantDialog", "closeRedundantDialog", "submitRedundantDialog", "submitToken", "openFolderImport", "pickFolder", "canPickFolder"].forEach(function (m) {{
  assert.strictEqual(typeof capturedRoot.methods[m], "function", "缺方法 " + m);
}});

// data 初值
const state = capturedRoot.data();
assert.ok(Array.isArray(state.instances));
assert.strictEqual(state.filters.search, "");
assert.strictEqual(state.pageview.open, false);
assert.strictEqual(state.folderImport.picking, false);

// IMP-051：模板含选择文件夹与 path-with-browse
assert.ok(capturedRoot.template.indexOf("选择文件夹") !== -1, "模板应含选择文件夹按钮");
assert.ok(capturedRoot.template.indexOf("path-with-browse") !== -1);
assert.ok(capturedRoot.template.indexOf("pickFolder") !== -1);
// loopback location → canPickFolder true（闭包读 deps.location）
assert.strictEqual(capturedRoot.methods.canPickFolder.call({{}}), true);

// computed.filteredInstances 走 helpers.applyFilters
const ctx = {{ instances: [
  {{ id: "a", name: "A", status: "running", servingMode: "shared-static", stack: [] }},
  {{ id: "b", name: "B", status: "stopped", servingMode: "container", stack: [], redundant: true }}
], filters: {{ search: "", status: "", form: "", pending: false, redundant: true }} }};
const filtered = capturedRoot.computed.filteredInstances.call(ctx);
assert.deepStrictEqual(filtered.map(function (x) {{ return x.id; }}), ["b"]);

// computed.tbodyHtml 复用 rowHtml（含浏览量列 13 列）
const tbodyCtx = {{
  instances: [{{ id: "a", name: "A", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }}],
  filteredInstances: [{{ id: "a", name: "A", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }}],
  pageviewMap: {{ a: {{ hits: 5 }} }},
}};
const html = capturedRoot.computed.tbodyHtml.call(tbodyCtx);
assert.ok(html.indexOf("pageview-btn") !== -1, html);
assert.ok(html.indexOf("data-op=\\"pageview\\"") !== -1, html);
"""
    )


def test_render_pageview_ip_list_panel_and_local_badge() -> None:
    """IMP-026：独立 IP 列表用 details 展开、本机徽标、转义、空态。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
// renderPageviewHtml 定义在 createManagerApp 作用域内，调用一次工厂以填充测试钩子
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
const render = context.window.__LWA_TEST_HOOKS__.renderPageviewHtml;
assert.strictEqual(typeof render, "function");

var html = render("demo", {{
  byDay: [{{ day: "2026-07-15", hits: 2, uniqueIps: 2 }}],
  recent: [],
  source: "caddy",
  uniqueIpList: [
    {{ ip: "10.0.0.5", count: 1, lastSeen: "2026-07-15T10:00:00+08:00", local: true }},
    {{ ip: "8.8.8.8", count: 1, lastSeen: "2026-07-15T10:01:00+08:00", local: false }},
    {{ ip: "<x>", count: 1, lastSeen: "2026-07-15T10:02:00+08:00", local: false }}
  ],
}}, {{ hits: 2, uniqueIps: 2, source: "caddy", lastSeen: "2026-07-15T10:02:00+08:00" }});

assert.ok(html.indexOf('class="ip-list"') !== -1, "应有 details.ip-list 容器");
assert.ok(html.indexOf("独立 IP") !== -1, "应保留「独立 IP」标签");
assert.ok(html.indexOf("ip-local") !== -1, "本机 IP 行应有 ip-local 类");
assert.ok(html.indexOf("本机") !== -1, "应显示本机徽标文字");
assert.ok(html.indexOf("8.8.8.8") !== -1, "应列出非本机 IP");
assert.ok(html.indexOf("<x>") === -1, "IP 文本应被转义，不得出现裸 <x>");
assert.ok(html.indexOf("&lt;x&gt;") !== -1, "转义后应含 &lt;x&gt;");

// 空态
var html2 = render("demo", {{ byDay: [], recent: [], source: "caddy", uniqueIpList: [] }}, {{ hits: 0, uniqueIps: 0 }});
assert.ok(html2.indexOf("暂无") !== -1, "空列表显示「暂无」");
"""
    )


def test_close_ip_list_on_outside_click() -> None:
    """IMP-026 修订：点击 IP 面板外的任意位置应收起所有展开的 details。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);

// 两个已展开的面板（details.open=true）
var panelA = {{ open: true }};
var panelB = {{ open: true }};
var fakeDoc = {{ querySelectorAll: function () {{ return [panelA, panelB]; }} }};

// 用 fakeDoc 构造工厂，使闭包内的 doc 指向它
context.window.LWA.createManagerApp(
  {{ createApp: function () {{ return {{ mount: function () {{}} }}; }} }},
  {{
    document: fakeDoc,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
const close = context.window.__LWA_TEST_HOOKS__.closeIpListsOnOutsideClick;

// 命中点在 .ip-list 之外 → 关闭所有展开面板
close({{ target: {{ closest: function () {{ return null; }} }} }});
assert.strictEqual(panelA.open, false);
assert.strictEqual(panelB.open, false);

// 命中点在 .ip-list 之内 → 不收起
panelA.open = true;
close({{ target: {{ closest: function (sel) {{ return sel === ".ip-list" ? {{}} : null; }} }} }});
assert.strictEqual(panelA.open, true);
"""
    )


def test_helpers_opshtml_remove_for_all_instances() -> None:
    """IMP-035：所有实例显示删除；building/starting/stopping/removing 禁用。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const opsHtml = context.window.__LWA_TEST_HOOKS__.opsHtml;

function btn(html, op) {{
  var i = html.indexOf('data-op="' + op + '"');
  assert.ok(i !== -1, "missing op=" + op + " in " + html);
  return html.slice(i, html.indexOf(">", i) + 1);
}}

var normal = opsHtml({{ id: "demo", name: "demo", status: "running", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: false }});
assert.ok(btn(normal, "remove").indexOf("disabled") === -1);

var redundant = opsHtml({{ id: "dup", name: "dup", status: "stopped", runtime: "shared-static", servingMode: "shared-static", stack: [], redundant: true }});
assert.ok(btn(redundant, "remove").indexOf("disabled") === -1);

["building", "starting", "stopping", "removing"].forEach(function (st) {{
  var html = opsHtml({{ id: "x", name: "x", status: st, runtime: "docker-compose", servingMode: "container", stack: [], redundant: false }});
  assert.ok(btn(html, "remove").indexOf("disabled") !== -1, "status=" + st + " should disable remove");
}});
"""
    )


def test_helpers_remove_dialog_state_machine() -> None:
    """IMP-035：双阶段确认；未输完整 ID / 未勾选风险不可提交；仅 data_nonempty 升 force。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;
assert.strictEqual(typeof h.canSubmitRemove, "function");
assert.strictEqual(typeof h.shouldElevateRemoveForce, "function");
assert.strictEqual(typeof h.buildRemoveQuery, "function");

var base = {{
  step: 2,
  instanceId: "proj-a",
  mode: "keep",
  confirmId: "",
  acknowledgeIrreversible: false,
  needForce: false,
  acknowledgeForce: false,
  submitting: false,
}};
assert.strictEqual(h.canSubmitRemove(base), false);
assert.strictEqual(h.canSubmitRemove(Object.assign({{}}, base, {{ confirmId: "proj-a" }})), true);
assert.strictEqual(h.canSubmitRemove(Object.assign({{}}, base, {{ confirmId: "proj-a", submitting: true }})), false);

var purge = Object.assign({{}}, base, {{ mode: "purge", confirmId: "proj-a" }});
assert.strictEqual(h.canSubmitRemove(purge), false);
assert.strictEqual(h.canSubmitRemove(Object.assign({{}}, purge, {{ acknowledgeIrreversible: true }})), true);

var forceStep = Object.assign({{}}, purge, {{
  acknowledgeIrreversible: true,
  needForce: true,
  acknowledgeForce: false,
}});
assert.strictEqual(h.canSubmitRemove(forceStep), false);
assert.strictEqual(h.canSubmitRemove(Object.assign({{}}, forceStep, {{ acknowledgeForce: true }})), true);

assert.strictEqual(h.shouldElevateRemoveForce("data_nonempty"), true);
assert.strictEqual(h.shouldElevateRemoveForce("internal"), false);
assert.strictEqual(h.shouldElevateRemoveForce("conflict"), false);
assert.strictEqual(h.shouldElevateRemoveForce(""), false);

assert.strictEqual(h.buildRemoveQuery(false, false), "purge=false&force=false");
assert.strictEqual(h.buildRemoveQuery(true, false), "purge=true&force=false");
assert.strictEqual(h.buildRemoveQuery(true, true), "purge=true&force=true");
"""
    )


def test_app_remove_dialog_methods_and_no_native_confirm() -> None:
    """IMP-035：app 暴露双阶段删除方法；源码不含连续原生 confirm 糊弄。"""
    src = APP_JS.read_text(encoding="utf-8")
    assert "openRemoveDialog" in src
    assert "submitRemoveDialog" in src
    assert "advanceRemoveDialog" in src
    # 单项目删除不得依赖原生 confirm；批量冗余可保留
    # 定位 removeSingleInstance / openRemoveDialog 区域：不得出现 confirm(
    assert (
        "removeSingleInstance: function" not in src
        or "confirm(" not in src.split("removeSingleInstance")[0][-200:]
    )
    # 更稳：删除流程应打开模态而非 confirm
    assert "openRemoveDialog" in src
    assert "removeDialog" in src
    # BUG-264：打开/关闭须管理焦点（初始焦点或恢复触发点）
    assert (
        "_removeFocusBefore" in src
        or "_focusRemoveDialog" in src
        or "_restoreRemoveFocus" in src
        or "focusRemoveDialog" in src
    ), "删除模态须管理键盘焦点"
    # 源码中删除路径均不应调用原生 confirm（issue #31：批量删除冗余已改弹窗）
    # 简单启发式：openRemoveDialog 定义存在，且不存在 `if (!confirm("确认删除实例`
    assert 'confirm("确认删除实例' not in src

    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
var capturedRoot = null;
vm.runInNewContext({_load_app_body()}, context);
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
assert.ok(capturedRoot);
assert.strictEqual(typeof capturedRoot.methods.openRemoveDialog, "function");
assert.strictEqual(typeof capturedRoot.methods.advanceRemoveDialog, "function");
assert.strictEqual(typeof capturedRoot.methods.submitRemoveDialog, "function");
assert.strictEqual(typeof capturedRoot.methods.closeRemoveDialog, "function");
const state = capturedRoot.data();
assert.ok(state.removeDialog);
assert.strictEqual(state.removeDialog.open, false);
assert.strictEqual(state.removeDialog.mode, "keep");
assert.ok(capturedRoot.template.indexOf("removeDialog.open") !== -1);
"""
    )


def test_token_input_has_visibility_toggle() -> None:
    """审查 M6 产品策略：保留 ?token=；登录框须支持显隐切换图标按钮。"""
    src = APP_JS.read_text(encoding="utf-8")
    assert "toggleTokenVisibility" in src
    assert "tokenVisible" in src
    assert "token-visibility" in src or "token-visibility-btn" in src

    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
var capturedRoot = null;
vm.runInNewContext({_load_app_body()}, context);
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
assert.ok(capturedRoot);
const state = capturedRoot.data();
assert.strictEqual(state.tokenVisible, false);
assert.strictEqual(typeof capturedRoot.methods.toggleTokenVisibility, "function");
const ctx = {{ tokenVisible: false }};
capturedRoot.methods.toggleTokenVisibility.call(ctx);
assert.strictEqual(ctx.tokenVisible, true);
capturedRoot.methods.toggleTokenVisibility.call(ctx);
assert.strictEqual(ctx.tokenVisible, false);
const t = capturedRoot.template;
assert.ok(t.indexOf('id="token-input"') !== -1, t);
assert.ok(
  t.indexOf(':type="tokenVisible ? \\'text\\' : \\'password\\'"') !== -1
    || t.indexOf(':type="tokenVisible') !== -1,
  "token 输入框须按 tokenVisible 切换 type，实际：" + t
);
assert.ok(
  t.indexOf("toggleTokenVisibility") !== -1,
  "须有显隐切换按钮绑定 toggleTokenVisibility"
);
assert.ok(
  t.indexOf("aria-label") !== -1 && t.indexOf("token") !== -1,
  "显隐按钮须有无障碍标签"
);
"""
    )


def test_bootstrap_surfaces_non_401_errors() -> None:
    """BUG-289：后端 5xx 时不得静默失败，须提示并标记加载失败。

    BUG-281 的用户可见症状即此：token 含非 ASCII 时后端返回 500，前端只处理
    401，于是关掉 token 弹窗、显示空壳页面（无版本号、无实例列表），用户误以为
    已经登录成功。
    """
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "10.0.0.5", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return "tok"; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);

let capturedRoot = null;
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: function () {{
      return Promise.resolve({{
        status: 500,
        ok: false,
        statusText: "Internal Server Error",
        json: function () {{ return Promise.reject(new Error("not json")); }},
      }});
    }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);

const state = capturedRoot.data();
assert.strictEqual(state.loadError, "", "初始不应有加载错误");

const toasts = [];
const ctx = Object.assign({{}}, state, {{
  toast: function (msg, kind) {{ toasts.push([msg, kind]); }},
  requireToken: function () {{}},
  refresh: capturedRoot.methods.refresh,
  noteLoadError: capturedRoot.methods.noteLoadError,
  // ADJ-056：bootstrap 会调用 loadBuildProxy，测试 ctx 必须同步绑定
  loadBuildProxy: capturedRoot.methods.loadBuildProxy,
  loadNetworkContext: capturedRoot.methods.loadNetworkContext,
  networkAvailable: capturedRoot.methods.networkAvailable,
  acceptNetworkContext: capturedRoot.methods.acceptNetworkContext,
  refreshDetailAddressMode: capturedRoot.methods.refreshDetailAddressMode,
  openDetail: function () {{}},
}});

capturedRoot.methods.bootstrap.call(ctx);

setTimeout(function () {{
  assert.ok(
    toasts.some(function (t) {{ return t[1] === "error"; }}),
    "500 时应给出错误 toast，实际：" + JSON.stringify(toasts)
  );
  assert.ok(ctx.loadError, "500 时应设置 loadError，实际：" + JSON.stringify(ctx.loadError));
  // 表格应区分「加载失败」与「暂无实例」
  const html = capturedRoot.computed.tbodyHtml.call(ctx);
  assert.ok(
    html.indexOf("加载失败") !== -1,
    "加载失败时表格不应显示「暂无实例」，实际：" + html
  );
}}, 60);
"""
    )


def test_folder_import_pick_disabled_on_lan_hostname() -> None:
    """IMP-051：非 loopback hostname 时 canPickFolder 为 false。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: function () {{ throw new Error("no fetch"); }},
  location: {{ hostname: "192.168.1.10", search: "", pathname: "/" }},
  sessionStorage: {{ getItem: function () {{ return null; }}, setItem: function () {{}}, removeItem: function () {{}} }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let capturedRoot = null;
const stubApp = {{ mount: function () {{ return {{}}; }} }};
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return stubApp; }} }},
  {{
    document: null,
    fetch: function () {{ throw new Error("no fetch"); }},
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
assert.strictEqual(capturedRoot.methods.canPickFolder.call({{}}), false);
assert.ok(capturedRoot.template.indexOf("选择文件夹") !== -1);
assert.ok(capturedRoot.template.indexOf("path-browse-note") !== -1);
assert.ok(
  capturedRoot.template.indexOf("不要只选 src/") !== -1,
  "导入对话框应提前提示勿只选 src/"
);
"""
    )


def test_friendly_api_message_strips_error_code_prefix() -> None:
    """管理页展示错误时剥掉 [ZIP_IMPORT_ERROR] 等前缀。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const friendly = context.window.__LWA_TEST_HOOKS__.friendlyApiMessage;
assert.strictEqual(
  friendly("[ZIP_IMPORT_ERROR] 实例 demo 已存在"),
  "实例 demo 已存在"
);
assert.strictEqual(
  friendly("[FOLDER_SOURCE_ERROR] 目录不存在"),
  "目录不存在"
);
assert.strictEqual(friendly("普通错误"), "普通错误");
assert.strictEqual(friendly(""), "");
assert.strictEqual(friendly(null), "");
"""
    )


def test_style_has_path_with_browse() -> None:
    """IMP-051：样式含路径+浏览同一行布局。"""
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert ".path-with-browse" in css
    assert ".path-browse-note" in css


def test_describe_folder_import_outcome_pending_is_failure() -> None:
    """识别失败（pending）不得冒充导入成功。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const describe = context.window.__LWA_TEST_HOOKS__.describeFolderImportOutcome;

var pending = describe({{
  instanceId: "instance",
  autoStart: {{ action: "pending", note: "未识别（无法识别项目类型）" }},
  instance: {{ id: "instance", status: "pending" }},
}});
assert.strictEqual(pending.ok, false);
assert.strictEqual(pending.keepOpen, true);
assert.strictEqual(pending.toastKind, "error");
assert.ok(pending.toast.indexOf("未能识别") !== -1, pending.toast);
assert.ok(pending.error.indexOf("src") !== -1, pending.error);

var ok = describe({{
  instanceId: "demo",
  autoStart: {{ action: "started", note: "ok" }},
  instance: {{ id: "demo", status: "running" }},
}});
assert.strictEqual(ok.ok, true);
assert.strictEqual(ok.keepOpen, false);
assert.strictEqual(ok.toastKind, "success");
assert.ok(ok.toast.indexOf("demo") !== -1, ok.toast);
"""
    )


def test_describe_folder_import_outcome_medium_profile_is_success() -> None:
    """BUG-449：识别成功但档位 medium（action=pending、status=stopped）不得报「未能识别」。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const describe = context.window.__LWA_TEST_HOOKS__.describeFolderImportOutcome;

var medium = describe({{
  instanceId: "my-next-app",
  autoStart: {{ action: "pending", note: "资源档位 medium，不自动启动，请人工确认后 lwa start" }},
  instance: {{ id: "my-next-app", status: "stopped" }},
}});
assert.strictEqual(medium.ok, true);
assert.strictEqual(medium.toastKind, "success");
assert.strictEqual(medium.keepOpen, false);
assert.ok(medium.toast.indexOf("my-next-app") !== -1, medium.toast);
assert.ok(medium.toast.indexOf("未能识别") === -1, medium.toast);
assert.ok(medium.toast.indexOf("medium") !== -1, medium.toast);

// status 缺失但 action=pending：同样不得冒充未识别
var noStatus = describe({{
  instanceId: "x",
  autoStart: {{ action: "pending", note: "资源档位 heavy" }},
}});
assert.strictEqual(noStatus.ok, true);
assert.ok(noStatus.toast.indexOf("未能识别") === -1, noStatus.toast);
"""
    )


def test_update_from_dir_sets_json_content_type() -> None:
    """BUG-457：从源更新须带 Content-Type: application/json，否则 FastAPI 422。"""
    _run(
        f"""
const assert = require("node:assert");
let captured = null;
const fetchMock = function (path, opts) {{
  captured = {{ path: path, opts: opts || {{}} }};
  return Promise.resolve({{
    status: 200,
    ok: true,
    json: function () {{
      return Promise.resolve({{ skipped: true, instanceId: "backend" }});
    }},
  }});
}};
const context = {{
  window: {{ __LWA_TEST_HOOKS__: {{}}, LWA: undefined }},
  document: null,
  fetch: fetchMock,
  location: {{ hostname: "127.0.0.1", search: "", pathname: "/" }},
  sessionStorage: {{
    getItem: function () {{ return "tok"; }},
    setItem: function () {{}},
    removeItem: function () {{}},
  }},
  history: {{ replaceState: function () {{}} }},
  setInterval: function () {{ return 0; }},
  setTimeout: setTimeout,
  clearTimeout: clearTimeout,
  URLSearchParams: URLSearchParams,
  console: console,
}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let capturedRoot = null;
context.window.LWA.createManagerApp(
  {{ createApp: function (root) {{ capturedRoot = root; return {{ mount: function () {{}} }}; }} }},
  {{
    document: null,
    fetch: fetchMock,
    location: context.location,
    sessionStorage: context.sessionStorage,
    history: context.history,
    setInterval: function () {{ return 0; }},
    setTimeout: setTimeout,
    clearTimeout: clearTimeout,
    URLSearchParams: URLSearchParams,
  }}
);
const self = Object.assign(capturedRoot.data(), {{
  toast: function () {{}},
  refresh: function () {{}},
  requireToken: function () {{}},
}});
// doUpdateFromDir 不返回 Promise，但 fetch 调用是同步发起的
capturedRoot.methods.doUpdateFromDir.call(self, "backend");
assert.ok(captured, "应发起 fetch");
assert.ok(
  captured.path.indexOf("/api/instances/backend/update-from-dir") !== -1,
  captured.path
);
const headers = captured.opts.headers || {{}};
const ct = headers["Content-Type"] || headers["content-type"] || "";
assert.strictEqual(
  ct,
  "application/json",
  "从源更新必须声明 JSON Content-Type，否则会 422 Unprocessable Content"
);
assert.ok(captured.opts.body && captured.opts.body.indexOf("keepData") !== -1);
"""
    )


def test_opshtml_git_source_uses_update_from_git_endpoint() -> None:
    """IMP-065（065.24）：git 源实例「从源更新」打 update-from-git，folder 不打 git 端点。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const opsHtml = context.window.__LWA_TEST_HOOKS__.opsHtml;

var gitInst = opsHtml({{
  id: "gs", name: "gs", status: "running",
  runtime: "shared-static", servingMode: "shared-static", stack: [],
  redundant: false, sourceKind: "git"
}});
assert.ok(gitInst.indexOf('data-op="update-from-git"') !== -1, "git 实例须有 update-from-git 按钮");
assert.ok(gitInst.indexOf('data-op="update-from-dir"') === -1, "git 实例不得出现 update-from-dir");

var folderInst = opsHtml({{
  id: "fs", name: "fs", status: "running",
  runtime: "shared-static", servingMode: "shared-static", stack: [],
  redundant: false, sourceKind: "folder"
}});
assert.ok(folderInst.indexOf('data-op="update-from-dir"') !== -1);
assert.ok(folderInst.indexOf('data-op="update-from-git"') === -1, "folder 实例不得打 git 端点");

var zipInst = opsHtml({{
  id: "zs", name: "zs", status: "running",
  runtime: "shared-static", servingMode: "shared-static", stack: [],
  redundant: false, sourceKind: "zip"
}});
assert.ok(zipInst.indexOf('data-op="update-from-git"') === -1);
assert.ok(zipInst.indexOf('data-op="update-from-dir"') === -1);
"""
    )


def test_describe_git_import_outcome_pending_and_medium() -> None:
    """IMP-065（065.24）：与 folder 同一护栏——pending 才失败；medium 档是成功。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const describe = context.window.__LWA_TEST_HOOKS__.describeGitImportOutcome;

var pending = describe({{
  instanceId: "repo1",
  autoStart: {{ action: "pending", note: "未识别（无法识别项目类型）" }},
  instance: {{ id: "repo1", status: "pending" }},
}});
assert.strictEqual(pending.ok, false);
assert.strictEqual(pending.keepOpen, true);
assert.strictEqual(pending.toastKind, "error");
assert.ok(pending.toast.indexOf("未能识别") !== -1, pending.toast);
assert.ok(pending.error.indexOf("仓库") !== -1, pending.error);

var medium = describe({{
  instanceId: "repo2",
  autoStart: {{ action: "pending", note: "资源档位 medium，不自动启动" }},
  instance: {{ id: "repo2", status: "stopped" }},
}});
assert.strictEqual(medium.ok, true);
assert.strictEqual(medium.toastKind, "success");
assert.ok(medium.toast.indexOf("已从 GitHub 导入") !== -1, medium.toast);

var started = describe({{
  instanceId: "repo3",
  autoStart: {{ action: "started" }},
  instance: {{ id: "repo3", status: "running" }},
}});
assert.strictEqual(started.ok, true);
assert.ok(started.toast.indexOf("已从 GitHub 导入：repo3") !== -1, started.toast);
"""
    )


def test_describe_git_error_closed_set_and_unknown_fallback() -> None:
    """IMP-065（065.23）：闭集 errorKind 出人话；未知 kind 走通用失败，不说「地址无效」。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const LWA = context.window.LWA;
const describe = context.window.__LWA_TEST_HOOKS__.describeGitError;

var kinds = ["invalid_url", "host_not_allowed", "userinfo_forbidden", "git_missing",
  "remote_unreachable", "ref_not_found", "clone_timeout", "size_exceeded", "source_mismatch"];
kinds.forEach(function (k) {{
  var msg = describe({{ detail: {{ kind: k }}, message: "raw " + k }});
  assert.ok(msg && msg.length > 4, k + " 须有人话提示");
}});

// /tree/ 网页地址提示改用仓库根 + 分支框
assert.ok(describe({{ detail: {{ kind: "invalid_url" }} }}).indexOf("仓库根") !== -1);

// 未知 kind：通用失败，不冒充地址无效
var unknown = describe({{ detail: {{ kind: "totally_new_kind" }}, message: "克隆异常" }});
assert.ok(unknown.indexOf("克隆异常") !== -1, unknown);
assert.ok(unknown.indexOf("地址无效") === -1, unknown);
"""
    )


def test_git_import_dialog_and_methods_wired() -> None:
    """IMP-065（065.24）：GitHub 导入对话框、方法与 apiFetch detail 透出齐备。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "openGitImport" in app_js
    assert "doGitImport" in app_js
    assert "closeGitImport" in app_js
    assert "doUpdateFromGit" in app_js
    assert "/api/import-from-git" in app_js
    assert "/api/instances/" in app_js and "update-from-git" in app_js
    assert "从 GitHub 导入" in app_js
    # apiFetch 透出 error.detail（errorKind 所在）
    assert "err.detail = (body && body.error && body.error.detail) || null;" in app_js
    # Esc 链包含 gitImport
    assert "this.gitImport.open) this.closeGitImport()" in app_js
    helpers_js = (STATIC / "helpers.js").read_text(encoding="utf-8")
    assert "describeGitImportOutcome" in helpers_js
    assert "gitErrorKindMessages" in helpers_js


def test_git_import_url_prefix_check_matches_message() -> None:
    """CHK-238 P3：前端前缀校验与文案一致——按 https://github.com/ 校验。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert 'url.indexOf("https://github.com/") !== 0' in app_js
    # 不再存在只查 https:// 的宽校验
    assert 'url.indexOf("https://") !== 0' not in app_js


def test_import_dialogs_guard_enter_while_submitting() -> None:
    """CHK-239 low-2：Enter 在 submitting 期间不得重复提交（git 克隆窗最长 180s）。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert "if (this.gitImport.submitting) return;" in app_js
    assert "if (this.folderImport.submitting || this.folderImport.picking) return;" in app_js


def test_source_info_labels_tag_vs_branch() -> None:
    """CHK-239 low-3：详情抽屉按 sourceGitRefKind 区分 tag/分支展示。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    assert 'inst.sourceGitRefKind === "tag" ? "tag "' in app_js


def test_helpers_status_labels_verifying_degraded() -> None:
    """issue #12（补充）：verifying/degraded 过渡状态有中文标签（否则原样回退英文）。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;

assert.strictEqual(h.statusLabel("verifying"), "验证中");
assert.strictEqual(h.statusLabel("degraded"), "降级运行");
const v = h.badgeHtml("verifying");
assert.ok(v.indexOf("badge-verifying") !== -1 && v.indexOf("验证中") !== -1, v);
const d = h.badgeHtml("degraded");
assert.ok(d.indexOf("badge-degraded") !== -1 && d.indexOf("降级运行") !== -1, d);
"""
    )


def test_style_has_verifying_degraded_badge_css() -> None:
    """issue #12（补充）：badge-verifying / badge-degraded 有对应样式类。"""
    css = (
        Path(__file__).parent.parent.parent
        / "src"
        / "local_webpage_access"
        / "manager_static"
        / "style.css"
    ).read_text(encoding="utf-8")
    assert ".badge-verifying" in css
    assert ".badge-degraded" in css


def test_redundant_dialog_zero_targets_and_explicit_override() -> None:
    _run(f"""
const assert = require('assert');
let calls = [];
const fetchMock = function(url, opts) {{
  calls.push([url, opts]);
  return Promise.resolve({{ok:true, json:function(){{return Promise.resolve({{count:1,skipped:[]}});}}}});
}};
const context = {{ window: {{__LWA_TEST_HOOKS__:{{}}}}, console, setTimeout, clearTimeout,
  URLSearchParams, location:{{hostname:'127.0.0.1',search:''}},
  sessionStorage:{{getItem:()=>null,setItem:()=>{{}},removeItem:()=>{{}}}},
  history:{{replaceState:()=>{{}}}}, document:null, fetch:fetchMock }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root;
context.window.LWA.createManagerApp({{createApp:function(r){{root=r;return {{mount:()=>{{}}}};}}}},
  {{document:null,fetch:fetchMock,location:context.location,sessionStorage:context.sessionStorage,
    history:context.history,setInterval:()=>0,setTimeout,clearTimeout,URLSearchParams}});
const ctx=Object.assign(root.data(), {{toast:()=>{{}},refresh:()=>{{}},requireToken:()=>{{}}}});
ctx.redundantInstances=[{{id:'a',configLossReasons:['别名'],skipReasons:[]}}];
ctx.redundantDeletableCount=root.computed.redundantDeletableCount.call(ctx);
assert.strictEqual(ctx.redundantDeletableCount,0);
root.methods.submitRedundantDialog.call(ctx);
assert.strictEqual(calls.length,0);
ctx.redundantDialog.allowConfigLoss=true;
ctx.redundantDeletableCount=root.computed.redundantDeletableCount.call(ctx);
assert.strictEqual(ctx.redundantDeletableCount,1);
root.methods.submitRedundantDialog.call(ctx);
assert.strictEqual(calls.length,1);
assert.ok(calls[0][0].includes('allowConfigLoss=true'));
ctx.redundantInstances[0].skipReasons=['运行中'];
assert.strictEqual(root.computed.redundantDeletableCount.call(ctx),0);
assert.ok(root.template.includes('更新时间'));
assert.ok(root.template.includes('acknowledgeRedundant(i.id)'));
assert.ok(root.template.includes('!redundantDeletableCount'));
""")


def test_tailscale_urls_preserve_parts_and_hide_local_links():
    _run(f"""
const assert = require('node:assert/strict');
const context = {{window: {{}}, URL, console}};
vm.runInNewContext({_load_helpers_body()}, context);
const L = context.window.LWA;
const instance = {{lanUrl: 'http://192.168.1.10:18002/a?q=1#x',
  hostLanUrl: 'http://192.168.1.11:18002/', localhostUrl: 'http://127.0.0.1:18002/',
  routeUrl: 'https://192.168.1.10:8443/books/?q=2', routeHost:'books', aliasGuardResult:'passed'}};
const original = JSON.stringify(instance);
const lan = L.urlHtml(instance);
const html = L.urlHtml(instance, 'tailscale', '100.101.102.103');
assert.ok(html.includes('http://100.101.102.103:18002/a?q=1#x'));
assert.ok(html.includes('https://100.101.102.103:8443/books/?q=2'));
assert.ok(!html.includes('127.0.0.1'));
assert.ok(!html.includes('192.168.1.11'));
assert.ok(!html.includes('>本机<'));
assert.ok(html.includes('passed'));
assert.strictEqual(JSON.stringify(instance), original);
assert.strictEqual(L.urlHtml(instance, 'lan'), lan);
assert.ok(L.urlHtml(instance, 'tailscale', 'fd7a:115c:a1e0::1').includes('http://[fd7a:115c:a1e0::1]:18002/'));
assert.ok(!L.urlHtml({{localhostUrl: instance.localhostUrl}}, 'tailscale', '100.1.1.1').includes('href='));
""")


def test_tailscale_toggle_cache_toast_expiry_and_recovery():
    _run(f"""
const assert = require('node:assert/strict');
const context = {{window: {{}}, URL, console}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, timers = new Map(), nextId=0;
context.window.LWA.createManagerApp({{createApp: r => {{root=r;return {{}};}}}}, {{
  setTimeout: (fn, delay) => {{timers.set(++nextId, {{fn,delay}});return nextId;}},
  clearTimeout: id => timers.delete(id),
  document: {{documentElement: {{clientWidth:800,clientHeight:600}}}}
}});
const state=root.data(); Object.assign(state, root.methods);
assert.equal(state.addressMode, 'lan');
state.toggleAddressMode({{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode, 'lan');
assert.equal(state.networkToast.msg, 'lwa的运行环境中未发现tailscale组网');
assert.equal(state.networkToast.x,200);
assert.ok(state.networkToast.y < 300);
assert.ok([...timers.values()].some(t => t.delay === 3000));
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.1',validForSeconds:60}});
state.toggleAddressMode({{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode,'tailscale');
state.toggleAddressMode(); assert.equal(state.addressMode,'lan');
state.toggleAddressMode(); assert.equal(state.addressMode,'tailscale');
state.acceptNetworkContext({{available:false,validForSeconds:60}});
assert.equal(state.addressMode,'lan');
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.2',validForSeconds:1}});
assert.equal(state.addressMode,'lan'); // 手动选择不因快照恢复被抢占
state.toggleAddressMode(); assert.equal(state.addressMode,'tailscale');
[...timers.values()].find(t=>t.delay===1000).fn();
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkContext.available,false);
assert.equal(state.networkToast.show,false);
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.2',validForSeconds:60}});
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkContext.available,true);
assert.ok(root.template.includes('role="switch"'));
""")


def test_network_context_ignores_out_of_order_responses_and_clicks_never_fetch():
    _run(f"""
const assert = require('node:assert/strict');
const context = {{window: {{}}, URL, console}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, now=0, pending=[], requests=0;
context.window.LWA.createManagerApp({{createApp: r => {{root=r;return {{}};}}}}, {{
  now:()=>now, setTimeout:()=>1, clearTimeout:()=>{{}},
  fetch:()=>{{requests++;return new Promise(resolve=>pending.push(resolve));}}
}});
const s=root.data(); Object.assign(s,root.methods);
const reply = data => ({{ok:true,json:()=>Promise.resolve(data)}});
async function run() {{
  const first=s.loadNetworkContext(), second=s.loadNetworkContext();
  pending[1](reply({{available:true, selectedIp:'100.1.1.2',validForSeconds:60}}));
  await second;
  pending[0](reply({{available:false}})); await first;
  assert.equal(s.networkContext.selectedIp,'100.1.1.2');
  s.toggleAddressMode(); assert.equal(s.addressMode,'tailscale');
  s.toggleAddressMode(); s.toggleAddressMode();
  assert.equal(requests,2);
  now=60001;
  const visible=s.onNetworkVisibility();
  assert.equal(s.addressMode,'tailscale');
  assert.equal(s.networkToast.show,false);
  assert.equal(requests,3);
  pending[2](reply({{available:true,selectedIp:'100.1.1.2',validForSeconds:60}}));
  await visible;
  assert.equal(s.addressMode,'tailscale');
  assert.equal(s.networkContext.available,true);
  assert.equal(s.networkToast.show,false);
  now=120002;
  const unavailable=s.onNetworkVisibility();
  pending[3](reply({{available:false,state:'not_running',validForSeconds:60}}));
  await unavailable;
  assert.equal(s.addressMode,'lan');
  assert.equal(s.networkToast.show,true);
}}
run().catch(e=>{{console.error(e);process.exitCode=1;}});
""")


def test_detail_route_link_follows_tailscale_mode_without_refetch():
    _run(f"""
const assert = require('node:assert/strict');
const context = {{window: {{}}, URL, console}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, requests=0;
const detail={{instance:{{id:'demo',name:'Demo',routeHost:'books',
  routeUrl:'https://192.168.1.10:8443/books/?q=2'}}, manifest:{{}}}};
context.window.LWA.createManagerApp({{createApp: r => {{root=r;return {{}};}}}}, {{
  now:()=>0, setTimeout:()=>1, clearTimeout:()=>{{}},
  fetch:()=>{{requests++;return Promise.resolve({{ok:true,json:()=>Promise.resolve(detail)}});}}
}});
const s=root.data(); Object.assign(s,root.methods);
async function run() {{
  s.acceptNetworkContext({{available:true,selectedIp:'100.101.102.103',validForSeconds:60}});
  s.openDetail('demo');
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(s.drawer.body.includes('href="https://192.168.1.10:8443/books/?q=2"'));
  s.toggleAddressMode();
  assert.ok(s.drawer.body.includes('href="https://100.101.102.103:8443/books/?q=2"'));
  assert.ok(!s.drawer.body.includes('href="https://192.168.1.10:8443/books/?q=2"'));
  assert.equal(requests,1);
  s.acceptNetworkContext({{available:true,selectedIp:'fd7a:115c:a1e0::1',validForSeconds:60}});
  assert.ok(s.drawer.body.includes('href="https://[fd7a:115c:a1e0::1]:8443/books/?q=2"'));
  assert.equal(requests,1);
  s.toggleAddressMode();
  assert.ok(s.drawer.body.includes('href="https://192.168.1.10:8443/books/?q=2"'));
  assert.equal(requests,1);
}}
run().catch(e=>{{console.error(e);process.exitCode=1;}});
""")


def test_helpers_urlhtml_gates_links_by_visibility_scopes_and_no_alias_route() -> None:
    """W11.04/W11.13：未授权的私网类型链接不可点击；无别名私网入口不渲染 // 伪别名。"""
    _run(
        f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console: console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
const urlHtml = context.window.__LWA_TEST_HOOKS__.urlHtml;
const base = {{
  lanUrl: "http://192.168.1.10:18000/",
  hostLanUrl: "http://192.168.1.10:18001/",
  localhostUrl: "http://127.0.0.1:18000/",
  routeUrl: "http://192.168.1.10:8080/books/",
  routeHost: "books",
  visibilityPrivateScopes: ["tailscale"],
}};
// LAN 模式但只授权 tailscale：LAN/宿主 LAN/路径别名链接全部隐藏，本机兜底保留
const onlyTs = urlHtml(base, "lan");
assert.ok(onlyTs.indexOf("192.168.1.10") === -1, onlyTs);
assert.ok(onlyTs.indexOf("127.0.0.1:18000") !== -1, onlyTs);
assert.ok(onlyTs.indexOf("alias-preferred") === -1, onlyTs);
assert.ok(onlyTs.indexOf(">/books/</a>") === -1, onlyTs);

// 只授权 LAN：Tailscale 模式不得把 LAN 实例伪装成 Tailscale 链接
const onlyLan = urlHtml({{
  lanUrl: "http://192.168.1.10:18000/", localhostUrl: "http://127.0.0.1:18000/",
  visibilityPrivateScopes: ["lan"],
}}, "tailscale", "100.101.102.103");
assert.ok(onlyLan.indexOf("href=") === -1, onlyLan);

// 同时授权 lan+tailscale：Tailscale 模式保留 tailscale 链接，隐藏本机/LAN
const both = urlHtml({{
  lanUrl: "http://192.168.1.10:18000/", localhostUrl: "http://127.0.0.1:18000/",
  visibilityPrivateScopes: ["lan", "tailscale"],
  visibilityPrivateUrls: {{lan: "http://192.168.1.10:18000/", tailscale: "http://100.101.102.103:39002/"}},
}}, "tailscale", "100.101.102.103");
assert.ok(both.includes("100.101.102.103:39002"), both);
assert.ok(!both.includes(":18000"), both);
const missing = urlHtml({{...base, visibilityPrivateScopes: ["lan","tailscale"]}}, "tailscale", "100.101.102.103");
assert.ok(!missing.includes("href="), missing);
assert.ok(both.indexOf("127.0.0.1") === -1, both);
assert.ok(both.indexOf("192.168.1.10") === -1, both);

// 无路径别名但存在独立网关端口的私网入口：不得渲染 "//" 或“路径别名入口”
const noAliasRoute = urlHtml({{
  visibilityPrivateUrls: {{tailscale: "http://100.101.102.103:8443/books/"}},
  routeUrl: "http://100.101.102.103:8443/books/",
  routeHost: "",
  visibilityPrivateScopes: ["tailscale"],
}}, "tailscale", "100.101.102.103");
assert.ok(noAliasRoute.indexOf("href=") !== -1, noAliasRoute);
assert.ok(noAliasRoute.indexOf("//</a>") === -1, noAliasRoute);
assert.ok(noAliasRoute.indexOf(">/books/</a>") !== -1, noAliasRoute);
assert.ok(noAliasRoute.indexOf("路径别名入口") === -1, noAliasRoute);
assert.ok(noAliasRoute.indexOf("alias-preferred") === -1, noAliasRoute);
assert.ok(noAliasRoute.indexOf("私网专用入口") !== -1, noAliasRoute);
"""
    )


def test_w11_style_toast_kinds_dark_tokens_overflow_and_mobile() -> None:
    """W11.16/W11.17：toast 类型、暗色变量、长摘要换行与窄屏表单不溢出。"""
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.toast-success\s*,\s*\.toast-ok\s*\{", css)
    assert re.search(r"\.toast-warn\s*\{", css)
    w11 = css[css.index("/* W11：网络可见范围面板 */"):]
    assert "background: var(--panel-2)" in w11
    assert "color: var(--text-muted)" in w11
    assert "border: 1px solid var(--border)" in w11
    assert "overflow-wrap: anywhere" in w11
    assert "word-break: break-word" in w11
    # W11 区域不得回退到硬编码浅色背景/文字（toast 通用样式除外）
    assert "background: #fff" not in w11
    assert "color: #4b5563" not in w11
    mobile = w11[w11.index("@media (max-width: 720px)"):]
    assert "max-width: 100%" in mobile
    assert "width: 100%" in mobile
    assert "box-sizing: border-box" in mobile
