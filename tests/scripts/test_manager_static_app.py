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
    # ADJ-050 → ADJ-070：移除端口列后，操作列扩至 420px，访问地址列扩至 340px 且单行不折断复制图标
    url_entry_rule = _css_rule(css, ".url-line-entry")
    assert "min-width: 420px" in ops_column_rule
    assert "min-width: 340px" in _css_rule(css, ".cell-url, table.instances th.th-address")
    assert "flex-wrap: nowrap" in url_entry_rule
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
const uh = context.window.__LWA_TEST_HOOKS__.updatedAtHtml;
const uhHtml = uh("2026-07-15T02:00:00+00:00");
assert.ok(uhHtml.includes('<span class="updated-main">2026-07-15 10:00:00</span>'), uhHtml);
assert.ok(uhHtml.includes('<span class="updated-tz">(UTC+8)</span>'), uhHtml);
assert.strictEqual(uh(""), "—");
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
Object.assign(tbodyCtx, capturedRoot.methods, {{ visibility: capturedRoot.data().visibility }});
const html = capturedRoot.computed.tbodyHtml.call(tbodyCtx);
assert.match(html, /data-op="network-public"[^>]*disabled/);
assert.match(html, /data-op="network-private"[^>]*disabled/);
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
// 初次加载/状态未知：不宣称断网，提示待核实并保持局域网
state.selectAddressMode('tailscale', {{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode, 'lan');
assert.equal(state.networkToast.msg, 'Tailscale 状态待核实');
assert.equal(state.networkToast.x,200);
assert.ok(state.networkToast.y < 300);
assert.ok([...timers.values()].some(t => t.delay === 3000));
// 宿主明确未安装/未连接：给出固定的无可用地址提示，仍在局域网
state.acceptNetworkContext({{available:false,state:'Stopped',reason:'not_connected',validForSeconds:60}});
state.selectAddressMode('tailscale', {{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode, 'lan');
assert.equal(state.networkToast.msg, '当前主机没有可用的 Tailscale 地址');
// 缓存可用后显式选择；已选项不翻转
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.1',validForSeconds:60}});
state.selectAddressMode('tailscale', {{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode,'tailscale');
state.selectAddressMode('tailscale'); assert.equal(state.addressMode,'tailscale');
state.selectAddressMode('lan'); assert.equal(state.addressMode,'lan');
state.selectAddressMode('tailscale'); assert.equal(state.addressMode,'tailscale');
// 明确离线：回到局域网
state.acceptNetworkContext({{available:false,state:'Stopped',reason:'not_connected',validForSeconds:60}});
assert.equal(state.addressMode,'lan');
assert.equal(state.networkToast.msg, '当前主机没有可用的 Tailscale 地址');
// 手动选择不因快照恢复被抢占
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.2',validForSeconds:1}});
assert.equal(state.addressMode,'lan'); // 手动选择不因快照恢复被抢占
state.selectAddressMode('tailscale'); assert.equal(state.addressMode,'tailscale');
// 缓存过期：保持选择并暂停旧链接，提示待核实
[...timers.values()].find(t=>t.delay===1000).fn();
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkContext.available,false);
assert.equal(state.networkToast.show,true);
assert.equal(state.networkToast.msg, 'Tailscale 状态待核实');
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.2',validForSeconds:60}});
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkContext.available,true);
// 离线缓存过期（耗时超过 TTL 或 TTL 为 0）：不沿用旧离线结论，保持 Tailscale 并提示待核实
state.acceptNetworkContext({{available:false,state:'Stopped',reason:'not_connected',validForSeconds:1}}, 1500);
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkToast.show,true);
assert.equal(state.networkToast.msg,'Tailscale 状态待核实');
assert.equal(state.networkContext.state,'stale');
assert.equal(state.networkContext.selectedIp,null);
assert.equal(state.networkAvailable(),false);
// 可用缓存的响应耗时已超过 TTL：同样按待核实处理，不当作可用
state.acceptNetworkContext({{available:true,selectedIp:'100.1.1.10',validForSeconds:1}}, 1500);
assert.equal(state.addressMode,'tailscale');
assert.equal(state.networkContext.available,false);
assert.equal(state.networkContext.state,'stale');
assert.equal(state.networkContext.selectedIp,null);
assert.equal(state.networkToast.msg,'Tailscale 状态待核实');
// 明确离线的新缓存（未过期）仍自动回到局域网并提示固定离线文案，并安排到期定时器
state.acceptNetworkContext({{available:false,state:'Stopped',reason:'not_connected',validForSeconds:60}});
assert.equal(state.addressMode,'lan');
assert.equal(state.networkToast.msg,'当前主机没有可用的 Tailscale 地址');
const offlineExpiry = [...timers.values()].find(t => t.delay === 60000);
assert.ok(offlineExpiry, '离线缓存也应安排到期定时器');
offlineExpiry.fn();
assert.equal(state.networkContext.state,'stale');
assert.equal(state.networkContext.reason,'');
assert.equal(state.networkContext.selectedIp,null);
state.selectAddressMode('tailscale', {{detail:1,clientX:200,clientY:300}});
assert.equal(state.addressMode,'lan');
assert.equal(state.networkToast.msg,'Tailscale 状态待核实');
// 模板使用原生三态单选组（局域网 / Tailscale / 公网），去掉表头下方常驻说明小字，改为悬停 3 秒 Toast
assert.ok(root.template.includes('role="radiogroup"'));
assert.ok(root.template.includes('name="address-mode"'));
assert.ok(root.template.includes('>局域网</span>'));
assert.ok(root.template.includes('>Tailscale</span>'));
assert.ok(root.template.includes('>公网</span>'));
assert.ok(!root.template.includes('看局域网'));
assert.ok(!root.template.includes('看 Tailscale'));
assert.ok(!root.template.includes('address-mode-explain'));
assert.ok(root.template.includes('onAddressHeaderEnter'));
assert.ok(root.template.includes('onAddressHeaderLeave'));
assert.ok(!root.template.includes('role="switch"'));
assert.ok(!root.template.includes('address-toggle'));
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
  s.selectAddressMode('tailscale'); assert.equal(s.addressMode,'tailscale');
  s.selectAddressMode('tailscale'); s.selectAddressMode('lan');
  assert.equal(s.addressMode,'lan');
  s.selectAddressMode('tailscale');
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
  pending[3](reply({{available:false,state:'Stopped',reason:'not_connected',validForSeconds:60}}));
  await unavailable;
  assert.equal(s.addressMode,'lan');
  assert.equal(s.networkToast.show,true);
  assert.equal(s.networkToast.msg,'当前主机没有可用的 Tailscale 地址');
}}
run().catch(e=>{{console.error(e);process.exitCode=1;}});
""")


def test_network_context_a05_command_failure_and_refresh_failure_stay_uncertain():
    _run(f"""
const assert = require('node:assert/strict');
const context = {{window: {{}}, URL, console}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, timers = new Map(), nextTimer = 0, pending = [];
context.window.LWA.createManagerApp({{createApp: r => {{root=r;return {{}};}}}}, {{
  setTimeout: (fn, delay) => {{timers.set(++nextTimer, {{fn,delay}});return nextTimer;}},
  clearTimeout: id => timers.delete(id),
  document: {{documentElement: {{clientWidth:800,clientHeight:600}}}},
  fetch: () => new Promise((resolve, reject) => pending.push({{resolve, reject}})),
}});
const s = root.data(); Object.assign(s, root.methods);
const reply = data => ({{ok:true,json:()=>Promise.resolve(data)}});
async function settle(p) {{ await p; }}
async function run() {{
  s.acceptNetworkContext({{available:true,selectedIp:'100.1.1.1',validForSeconds:60}});
  s.selectAddressMode('tailscale');
  assert.equal(s.addressMode, 'tailscale');

  // 上一轮缓存仍在有效期内，但最新轮询请求失败：保持 Tailscale 选中、暂停旧链接并提示待核实。
  const refreshFailed = s.loadNetworkContext();
  pending.shift().reject(new Error('network down'));
  await settle(refreshFailed);
  assert.equal(s.addressMode, 'tailscale');
  assert.equal(s.networkAvailable(), false);
  assert.equal(s.networkToast.show, true);
  assert.equal(s.networkToast.msg, 'Tailscale 状态待核实');

  // command_failed 在后端 UNCERTAIN_PROBE_REASONS 中，不能当成明确离线切回局域网。
  s.acceptNetworkContext({{available:false,state:'unavailable',reason:'command_failed',validForSeconds:60}});
  assert.equal(s.addressMode, 'tailscale');
  assert.equal(s.networkToast.msg, 'Tailscale 状态待核实');
  s.selectAddressMode('lan');
  s.selectAddressMode('tailscale');
  assert.equal(s.addressMode, 'lan');
  assert.equal(s.networkToast.msg, 'Tailscale 状态待核实');

  // 旧请求的迟到失败不得覆盖新请求已经确认的可用状态。
  s.acceptNetworkContext({{available:true,selectedIp:'100.1.1.2',validForSeconds:60}});
  s.selectAddressMode('tailscale');
  const older = s.loadNetworkContext(), newer = s.loadNetworkContext();
  const oldReq = pending.shift(), newReq = pending.shift();
  newReq.resolve(reply({{available:true,selectedIp:'100.1.1.3',validForSeconds:60}}));
  await settle(newer);
  oldReq.reject(new Error('late failure'));
  await settle(older);
  assert.equal(s.networkAvailable(), true);
  assert.equal(s.networkContext.selectedIp, '100.1.1.3');
  assert.equal(s.addressMode, 'tailscale');

  // 明确未安装/无地址才显示固定离线文案并回到局域网。
  for (const reason of ['not_installed', 'no_address']) {{
    s.acceptNetworkContext({{available:false,state:'Stopped',reason,validForSeconds:60}});
    assert.equal(s.addressMode, 'lan');
    assert.equal(s.networkToast.msg, '当前主机没有可用的 Tailscale 地址');
  }}
}}
run().catch(e => {{console.error(e);process.exitCode=1;}});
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
// 旧模型需由可见范围快照明确声明为 legacy 才走兼容的主机名替换。
s.visibility.snapshot = {{ model: "legacy" }};
s.visibility.stale = false;
async function run() {{
  s.acceptNetworkContext({{available:true,selectedIp:'100.101.102.103',validForSeconds:60}});
  s.openDetail('demo');
  await new Promise(resolve=>setImmediate(resolve));
  assert.ok(s.drawer.body.includes('href="https://192.168.1.10:8443/books/?q=2"'));
  s.selectAddressMode('tailscale');
  assert.ok(s.drawer.body.includes('href="https://100.101.102.103:8443/books/?q=2"'));
  assert.ok(!s.drawer.body.includes('href="https://192.168.1.10:8443/books/?q=2"'));
  assert.equal(requests,1);
  s.acceptNetworkContext({{available:true,selectedIp:'fd7a:115c:a1e0::1',validForSeconds:60}});
  assert.ok(s.drawer.body.includes('href="https://[fd7a:115c:a1e0::1]:8443/books/?q=2"'));
  assert.equal(requests,1);
  s.selectAddressMode('lan');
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


def test_private_address_state_matrix_a01_to_a07() -> None:
    """P0 地址判定：宿主→授权快照→入口核实三层、状态文案与入口安全渲染。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
const h = context.window.__LWA_TEST_HOOKS__;
function inst(over) {{
  return Object.assign({{
    instanceId: "demo", managed: true, orphan: false, identityState: "active",
    status: "effective", authorized: {{ private: ["lan"], public: null }},
    recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/demo/" }}],
    lanNetworks: [], reason: "", addressWarnings: [], noRouteReason: "", possiblyPublic: false
  }}, over || {{}});
}}
function row(over) {{
  return Object.assign({{
    id: "demo", status: "running", routeHost: "demo",
    visibilityPrivateScopes: ["lan"],
    visibilityPrivateUrls: {{ lan: "http://192.168.1.10:18000/demo/" }},
    localhostUrl: "http://127.0.0.1:18000/"
  }}, over || {{}});
}}

// A01：宿主可用，17 行都只有 LAN → Tailscale 视图全部「未授权 Tailscale」且无链接
const lanInst = inst({{}});
const lanRow = row({{}});
const lanTs = h.privateAddressState(lanRow, lanInst, "tailscale", true);
assert.strictEqual(lanTs.state, "not_granted");
for (let i = 0; i < 17; i++) {{
  const tsHtml = h.urlHtml(lanRow, "tailscale", "100.64.0.1", lanTs);
  assert.ok(tsHtml.includes("未授权 Tailscale"), tsHtml);
  assert.ok(!tsHtml.includes("href="), tsHtml);
  assert.ok(!tsHtml.includes("本机"), tsHtml);
}}
const lanLan = h.privateAddressState(lanRow, lanInst, "lan", true);
assert.strictEqual(lanLan.state, "ready");
const lanHtml = h.urlHtml(lanRow, "lan", null, lanLan);
assert.ok(lanHtml.includes('href="http://192.168.1.10:18000/demo/"'), lanHtml);
assert.ok(lanHtml.includes("本机"), lanHtml);
// 附加元信息（推荐/别名守卫）排在最后一行（.url-line-meta），不挤占地址行且不再重复显示“端口 xxx”
const guardedRow = row({{ aliasGuardResult: "failed(transient)" }});
const guardedHtml = h.urlHtml(guardedRow, "lan", null, lanLan);
assert.ok(guardedHtml.includes('class="url-line url-line-meta"'), guardedHtml);
const [firstUrlPart, metaUrlPart] = guardedHtml.split('class="url-line url-line-meta"');
assert.ok(!firstUrlPart.includes("failed(transient)"), guardedHtml);
assert.ok(metaUrlPart.includes("failed(transient)") && !guardedHtml.includes("端口 18000"), guardedHtml);

// A02：同一列混合 LAN / Tailscale / 双授权 / 仅本机 / 公网直连 / 回环回源
const cases = {{
  album: {{
    row: row({{ id: "album", routeHost: "album", visibilityPrivateScopes: ["lan"],
      visibilityPrivateUrls: {{ lan: "http://192.168.1.10:18000/album/" }} }}),
    inst: inst({{ instanceId: "album", recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/album/" }}] }}),
    lanText: "/album/", tsText: "未授权 Tailscale"
  }},
  notes: {{
    row: row({{ id: "notes", routeHost: "notes", visibilityPrivateScopes: ["tailscale"],
      visibilityPrivateUrls: {{ tailscale: "http://100.64.0.2:9443/notes/" }} }}),
    inst: inst({{ instanceId: "notes", authorized: {{ private: ["tailscale"], public: null }},
      recommendedUrls: [{{ kind: "private-tailscale", url: "http://100.64.0.2:9443/notes/" }}] }}),
    lanText: "未授权局域网", tsText: "/notes/"
  }},
  books: {{
    row: row({{ id: "books", routeHost: "books", visibilityPrivateScopes: ["lan", "tailscale"],
      visibilityPrivateUrls: {{ lan: "https://192.168.1.10:8443/books/", tailscale: "http://100.64.0.3:9443/books/" }} }}),
    inst: inst({{ instanceId: "books", authorized: {{ private: ["lan", "tailscale"], public: null }},
      recommendedUrls: [{{ kind: "private-lan", url: "https://192.168.1.10:8443/books/" }},
        {{ kind: "private-tailscale", url: "http://100.64.0.3:9443/books/" }}] }}),
    lanText: "/books/", lanPort: "8443", tsText: "/books/", tsPort: "9443"
  }},
  draft: {{
    row: row({{ id: "draft", visibilityPrivateScopes: [], visibilityPrivateUrls: {{}} }}),
    inst: inst({{ instanceId: "draft", authorized: {{ private: [], public: null }}, recommendedUrls: [] }}),
    lanText: "未授权局域网", tsText: "未授权 Tailscale"
  }}
}};
for (const key of Object.keys(cases)) {{
  const c = cases[key];
  const lan = h.privateAddressState(c.row, c.inst, "lan", true);
  const ts = h.privateAddressState(c.row, c.inst, "tailscale", true);
  const lanHtml2 = h.urlHtml(c.row, "lan", "100.64.0.9", lan);
  const tsHtml2 = h.urlHtml(c.row, "tailscale", "100.64.0.9", ts);
  assert.ok(lanHtml2.includes(c.lanText), key + " LAN: " + lanHtml2);
  assert.ok(tsHtml2.includes(c.tsText), key + " TS: " + tsHtml2);
  if (c.lanPort) assert.ok(lanHtml2.includes(":" + c.lanPort + "/") && !lanHtml2.includes("端口 " + c.lanPort), key + " LAN port: " + lanHtml2);
  if (c.tsPort) assert.ok(tsHtml2.includes(":" + c.tsPort + "/") && !tsHtml2.includes("端口 " + c.tsPort), key + " TS port: " + tsHtml2);
  assert.ok(tsHtml2.indexOf("本机") === -1, key + " TS 不得显示本机: " + tsHtml2);
  assert.strictEqual(h.urlHtml(c.row, "lan", "100.64.0.9", lan), lanHtml2, key + " 切回 LAN 逐字一致");
}}
// 根路径不生成 // 伪别名
const rootOnly = cases.draft;
assert.ok(!h.urlHtml(rootOnly.row, "lan", null, h.privateAddressState(rootOnly.row, rootOnly.inst, "lan", true)).includes("//</a>"));

// A03：Tailscale 已授权但服务停止、列表 scopes 为空 → 仍为已授权待核实
const stoppedInst = inst({{ authorized: {{ private: ["tailscale"], public: null }}, recommendedUrls: [],
  status: "stopped", reason: "后端未监听" }});
const stoppedRow = row({{ visibilityPrivateScopes: [], visibilityPrivateUrls: {{}} }});
const stoppedState = h.privateAddressState(stoppedRow, stoppedInst, "tailscale", true);
assert.strictEqual(stoppedState.state, "pending");
assert.strictEqual(stoppedState.reason, "unverified");
const stoppedHtml = h.urlHtml(stoppedRow, "tailscale", "100.64.0.1", stoppedState);
assert.ok(stoppedHtml.includes("已授权，地址待核实"), stoppedHtml);
assert.ok(!stoppedHtml.includes("未授权 Tailscale"), stoppedHtml);
assert.ok(!stoppedHtml.includes("href="), stoppedHtml);
// 宿主缓存失效 → 地址待核实，不显示上轮链接
const staleHost = h.privateAddressState(row({{ visibilityPrivateScopes: ["tailscale"],
  visibilityPrivateUrls: {{ tailscale: "http://100.64.0.2:9443/notes/" }} }}),
  inst({{ authorized: {{ private: ["tailscale"], public: null }},
    recommendedUrls: [{{ kind: "private-tailscale", url: "http://100.64.0.2:9443/notes/" }}] }}), "tailscale", false);
assert.strictEqual(staleHost.state, "pending");
assert.strictEqual(staleHost.reason, "host_stale");
assert.ok(h.urlHtml(cases.notes.row, "tailscale", null, staleHost).includes("地址待核实"));
// 列表与快照入口不一致 → 地址待核实
const mismatch = h.privateAddressState(lanRow,
  inst({{ recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/other/" }}] }}), "lan", true);
assert.strictEqual(mismatch.state, "pending");
assert.strictEqual(mismatch.reason, "mismatch");

// A04：两种入口协议/端口/别名不同、含根路径与 IPv6，无伪别名/跨范围借址
const dualInst = inst({{ instanceId: "books", authorized: {{ private: ["lan", "tailscale"], public: null }},
  recommendedUrls: [{{ kind: "private-lan", url: "https://192.168.1.10:8443/books/" }},
    {{ kind: "private-tailscale", url: "http://[fd7a:115c:a1e0::1]:9443/" }}] }});
const dualRow = row({{ id: "books", routeHost: "books", visibilityPrivateScopes: ["lan", "tailscale"],
  visibilityPrivateUrls: {{ lan: "https://192.168.1.10:8443/books/", tailscale: "http://[fd7a:115c:a1e0::1]:9443/" }} }});
const dualLan = h.urlHtml(dualRow, "lan", null, h.privateAddressState(dualRow, dualInst, "lan", true));
assert.ok(dualLan.includes('href="https://192.168.1.10:8443/books/"'), dualLan);
assert.ok(dualLan.includes("LAN-HTTPS"), dualLan);
assert.ok(dualLan.includes(">18000</a>"), dualLan);
assert.ok(dualLan.includes(">/books/</a>"), dualLan);
assert.ok(dualLan.includes('data-op="copy-url"'), dualLan);
assert.ok(!dualLan.includes("端口 8443"), dualLan);
assert.ok(!dualLan.includes("fd7a"), dualLan);
// 别名入口保留「推荐」标记；本机端口直达链接保留白屏提示
assert.ok(dualLan.includes("alias-preferred"), dualLan);
assert.ok(dualLan.includes("推荐"), dualLan);
assert.ok(dualLan.includes("端口直达会白屏"), dualLan);
const dualTs = h.urlHtml(dualRow, "tailscale", null, h.privateAddressState(dualRow, dualInst, "tailscale", true));
assert.ok(dualTs.includes('href="http://[fd7a:115c:a1e0::1]:9443/"'), dualTs);
assert.ok(dualTs.includes("TS-HTTP"), dualTs);
assert.ok(dualTs.includes(">9443</a>"), dualTs);
assert.ok(!dualTs.includes(">/books/</a>"), dualTs);
assert.ok(!dualTs.includes("192.168.1.10"), dualTs);
assert.ok(!dualTs.includes("//</a>"), dualTs);
// Tailscale 根路径端口直达在别名应用中也要提示白屏风险（不生成别名链接或推荐标记）
assert.ok(dualTs.includes("端口直达会白屏"), dualTs);
assert.ok(!dualTs.includes("alias-preferred"), dualTs);
// 别名构建的根路径端口直达主链接也提示白屏，不误标「推荐」
const aliasRootRow = row({{ id: "books", routeHost: "books", visibilityPrivateScopes: ["lan"],
  visibilityPrivateUrls: {{ lan: "http://192.168.1.10:18000/" }} }});
const aliasRootInst = inst({{ instanceId: "books",
  authorized: {{ private: ["lan"], public: null }},
  recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/" }}] }});
const aliasRootState = h.privateAddressState(aliasRootRow, aliasRootInst, "lan", true);
assert.strictEqual(aliasRootState.state, "ready");
const aliasRootHtml = h.urlHtml(aliasRootRow, "lan", null, aliasRootState);
assert.ok(aliasRootHtml.includes('href="http://192.168.1.10:18000/"'), aliasRootHtml);
assert.ok(aliasRootHtml.includes("端口直达会白屏"), aliasRootHtml);
assert.ok(!aliasRootHtml.includes("alias-preferred"), aliasRootHtml);
// 未配置路径别名的应用不显示推荐/白屏提示
const noAliasRow = row({{ id: "plain", routeHost: "", visibilityPrivateScopes: ["lan"],
  visibilityPrivateUrls: {{ lan: "http://192.168.1.10:18000/plain/" }} }});
const noAliasInst = inst({{ instanceId: "plain",
  recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/plain/" }}] }});
const noAliasHtml = h.urlHtml(noAliasRow, "lan", null, h.privateAddressState(noAliasRow, noAliasInst, "lan", true));
assert.ok(!noAliasHtml.includes("alias-preferred"), noAliasHtml);
assert.ok(!noAliasHtml.includes("白屏"), noAliasHtml);
// 非 http(s) 入口不得渲染为链接
const badRow = row({{ visibilityPrivateScopes: ["tailscale"], visibilityPrivateUrls: {{ tailscale: "javascript:alert(1)" }} }});
const badState = h.privateAddressState(badRow,
  inst({{ authorized: {{ private: ["tailscale"], public: null }},
    recommendedUrls: [{{ kind: "private-tailscale", url: "javascript:alert(1)" }}] }}), "tailscale", true);
assert.strictEqual(badState.state, "pending");
assert.ok(!h.urlHtml(badRow, "tailscale", null, badState).includes("href="));

// A06：未知不误报；仅明确 legacy 走兼容逻辑
for (const broken of [inst({{ managed: false }}), inst({{ orphan: true }}), inst({{ instanceId: "other" }}),
  inst({{ identityState: "recovery_required" }}), inst({{ identityState: "deleted" }}),
  inst({{ authorized: null }}), null]) {{
  assert.strictEqual(h.privateAddressState(lanRow, broken, "lan", true).state, "unknown");
}}
const unknownHtml = h.urlHtml(lanRow, "lan", null, {{ state: "unknown" }});
assert.ok(unknownHtml.includes("权限待核实"), unknownHtml);
assert.ok(!unknownHtml.includes("仅本机"), unknownHtml);
assert.ok(!unknownHtml.includes("192.168.1.10"), unknownHtml);
assert.ok(h.urlHtml(lanRow, "lan", null, {{ state: "unknown", loading: true }}).includes("读取中"));
const oldRow = {{ lanUrl: "http://192.168.1.10:18000/", localhostUrl: "http://127.0.0.1:18000/" }};
assert.ok(h.urlHtml(oldRow, "lan", null, {{ state: "legacy" }}).includes("192.168.1.10"));
assert.ok(h.urlHtml(oldRow, "tailscale", "100.64.0.1", {{ state: "legacy" }}).includes("100.64.0.1"));

// A07：授权撤销后旧链接立即不可用；身份未知不开放写入口
const revokedInst = inst({{ instanceId: "notes", authorized: {{ private: [], public: null }},
  recommendedUrls: [{{ kind: "private-tailscale", url: "http://100.64.0.2:9443/notes/" }}] }});
const revoked = h.privateAddressState(cases.notes.row, revokedInst, "tailscale", true);
assert.strictEqual(revoked.state, "not_granted");
assert.ok(!h.urlHtml(cases.notes.row, "tailscale", null, revoked).includes("href="));
assert.strictEqual(h.urlHtml(cases.notes.row, "tailscale", null, revoked).includes("未授权 Tailscale"), true);

// 公网视图：未授权、公网直连（已核实/未核实）、回环回源（绝不渲染为互联网链接）
const pubNone = h.publicAddressState(lanRow, lanInst, false);
assert.strictEqual(pubNone.state, "not_granted");
assert.ok(h.urlHtml(lanRow, "public", null, pubNone).includes("未授权公网"));
const pubDirectInst = inst({{ instanceId: "showcase", authorized: {{ private: [], public: {{ mode: "direct", listenHost: "203.0.113.1", listenPort: 8080 }} }},
  recommendedUrls: [{{ kind: "public-direct", url: "http://203.0.113.1:8080/" }}] }});
const pubDirectRow = row({{ id: "showcase", visibilityPrivateScopes: [], visibilityPrivateUrls: {{}} }});
const pubDirect = h.publicAddressState(pubDirectRow, pubDirectInst, true);
assert.strictEqual(pubDirect.state, "ready");
const pubDirectHtml = h.urlHtml(pubDirectRow, "public", null, pubDirect);
assert.ok(pubDirectHtml.includes('href="http://203.0.113.1:8080/"'), pubDirectHtml);
assert.ok(pubDirectHtml.includes("公网-HTTP"), pubDirectHtml);
assert.ok(pubDirectHtml.includes("公网直连"), pubDirectHtml);
// 4 行顺序：本机 -> LAN-HTTPS -> LAN-HTTP（无“明文”）-> 推荐/守卫
const shareState = Object.assign({{}}, h.privateAddressState(dualRow, dualInst, "lan", true), {{
  share: {{ verified: true, authorized: true, url: "http://192.168.1.10:17880/books/", risk: "" }},
}});
const fourLine = h.urlHtml(Object.assign({{}}, dualRow, {{ aliasGuardResult: "passed" }}), "lan", null, shareState);
assert.ok(!fourLine.includes("明文") && !fourLine.includes("端口 8443"), fourLine);
assert.ok(fourLine.includes(">18000</a>") && fourLine.includes('data-url="http://127.0.0.1:18000/"'), fourLine);
assert.ok(fourLine.includes('data-url="https://192.168.1.10:8443/books/"'), fourLine);
assert.ok(fourLine.includes('data-url="http://192.168.1.10:17880/books/"'), fourLine);
const iLocal = fourLine.indexOf(">本机<");
const iHttps = fourLine.indexOf(">LAN-HTTPS<");
const iHttp = fourLine.indexOf(">LAN-HTTP<");
const iMeta = fourLine.indexOf('class="url-line url-line-meta"');
assert.ok(iLocal >= 0 && iLocal < iHttps && iHttps < iHttp && iHttp < iMeta, fourLine);
const pubLoopInst = inst({{ instanceId: "loop", authorized: {{ private: [], public: {{ mode: "loopback", listenHost: "127.0.0.1", listenPort: 42000 }} }},
  recommendedUrls: [{{ kind: "public-loopback", url: "http://127.0.0.1:42000/" }}] }});
const pubLoopRow = row({{ id: "loop", visibilityPrivateScopes: [], visibilityPrivateUrls: {{}} }});
const pubLoop = h.publicAddressState(pubLoopRow, pubLoopInst, true);
assert.strictEqual(pubLoop.state, "loopback");
const pubLoopHtml = h.urlHtml(pubLoopRow, "public", null, pubLoop);
assert.ok(pubLoopHtml.includes("回环回源"), pubLoopHtml);
assert.ok(pubLoopHtml.includes("127.0.0.1:42000"), pubLoopHtml);
assert.ok(!pubLoopHtml.includes("href="), pubLoopHtml);
""")


def test_visibility_badges_layout_topbar_and_empty_row_counts() -> None:
    """P1 授权徽章、宽窄布局、同一组操作与顶栏摘要；空态列数与表头一致。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root;
context.window.LWA.createManagerApp({{createApp: r => {{ root = r; return {{}}; }}}}, {{
  document: null,
  fetch: () => Promise.resolve({{ok: true, json: () => Promise.resolve({{}})}}),
  now: () => 1000,
}});
const s = root.data(); Object.assign(s, root.methods);
const LWA = context.window.LWA;

function mk(id, over) {{
  return Object.assign({{
    instanceId: id, managed: true, orphan: false, writable: true, identityState: "active",
    status: "effective", statusLabel: "已生效", reason: "", policyRevision: 1,
    privateScopeSource: "default", privateScopeSourceLabel: "应用默认值",
    authorized: {{ private: [], public: null }},
    recommendedUrls: [], addressWarnings: [], noRouteReason: "", lanNetworks: [],
    possiblyPublic: false, reviewRequired: false, recoverRequired: false,
    instanceIdentity: "id-" + id
  }}, over || {{}});
}}
function rw(id, scopes, urls, over) {{
  return Object.assign({{
    id: id, name: id, status: "running", runtime: "shared-static", servingMode: "shared-static",
    stack: [], redundant: false, visibilityPrivateScopes: scopes || [],
    visibilityPrivateUrls: urls || {{}}, localhostUrl: "http://127.0.0.1:18000/" + id + "/",
    routeHost: ""
  }}, over || {{}});
}}
function baseVisibility() {{
  return {{
    loading: false, error: "", stale: false, apiVersionError: "", apiContractError: "", refreshingDrafts: false,
    outletEnabled: true,
    management: {{ scope: "local", networksText: "", preview: null, error: "", submitting: false, lost: false, recoveryNotice: "" }},
    defaults: {{ "private": ["lan"], preview: null, error: "", submitting: false }},
    outletPreview: null, outletError: "", outletSubmitting: false, outletConfirmStop: false,
    instancePrivate: {{}}, instanceLanNetworks: {{}}, instanceMode: {{}}, instanceHost: {{}}, instancePort: {{}},
    instanceAddressFamily: {{}}, instancePreview: {{}}, instancePrivatePreview: {{}}, instanceError: {{}},
    instancePrivateError: {{}}, instancePrivateSubmitting: {{}}, instancePublicSubmitting: {{}},
    instanceRevokeSubmitting: {{}}, instanceAppliedLoopback: {{}}, revokePreview: {{}}, preflight: {{}},
    support: {{ operator: "", reason: "", recoverConfirmed: false, releaseConfirmed: {{}}, submitting: {{}}, error: "" }},
    snapshot: null
  }};
}}
function setup(outletEnabled) {{
  s.visibility = baseVisibility();
  s.visibility.outletEnabled = outletEnabled !== false;
  s.visibility.snapshot = {{
    model: "visibility-v1",
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ "private": ["lan"] }},
    outlet: {{ enabled: outletEnabled !== false }},
    gateway: {{ restricted: false }},
    instances: {{
      album: mk("album", {{ authorized: {{ private: ["lan"], public: null }},
        recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/album/" }}],
        lanNetworks: ["192.168.1.0/24"] }}),
      notes: mk("notes", {{ authorized: {{ private: ["tailscale"], public: null }},
        recommendedUrls: [{{ kind: "private-tailscale", url: "http://100.64.0.1:9443/notes/" }}] }}),
      books: mk("books", {{ authorized: {{ private: ["lan", "tailscale"], public: null }},
        recommendedUrls: [{{ kind: "private-lan", url: "https://192.168.1.10:8443/books/" }},
          {{ kind: "private-tailscale", url: "http://100.64.0.1:9443/books/" }}] }}),
      draft: mk("draft", {{}}),
      showcase: mk("showcase", {{ authorized: {{ private: [], public: {{ mode: "direct", listenHost: "203.0.113.1", listenPort: 8080 }} }} }}),
      loop: mk("loop", {{ authorized: {{ private: [], public: {{ mode: "loopback", listenHost: "127.0.0.1", listenPort: 42000 }} }} }}),
      residual: mk("residual", {{ authorized: {{ private: ["lan"], public: {{ mode: "loopback", listenHost: "127.0.0.1", listenPort: 42001 }} }},
        recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/residual/" }}], possiblyPublic: true }}),
      stopped: mk("stopped", {{ status: "stopped", reason: "后端未监听",
        authorized: {{ private: ["tailscale"], public: null }}, recommendedUrls: [] }}),
      review: mk("review", {{ status: "pending", reviewRequired: true, possiblyPublic: true,
        authorized: {{ private: ["lan"], public: {{ mode: "loopback", listenHost: "127.0.0.1", listenPort: 42002 }} }},
        recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/review/" }}] }}),
      recovery: mk("recovery", {{ recoverRequired: true, identityState: "recovery_required",
        authorized: {{ private: ["lan"], public: null }} }})
    }}
  }};
  s.instances = [
    rw("album", ["lan"], {{ lan: "http://192.168.1.10:18000/album/" }}),
    rw("notes", ["tailscale"], {{ tailscale: "http://100.64.0.1:9443/notes/" }}),
    rw("books", ["lan", "tailscale"], {{ lan: "https://192.168.1.10:8443/books/", tailscale: "http://100.64.0.1:9443/books/" }}, {{ routeHost: "books" }}),
    rw("draft", [], {{}}),
    rw("showcase", [], {{}}),
    rw("loop", [], {{}}),
    rw("residual", ["lan"], {{ lan: "http://192.168.1.10:18000/residual/" }}),
    rw("stopped", [], {{}}, {{ status: "stopped" }}),
    rw("review", ["lan"], {{ lan: "http://192.168.1.10:18000/review/" }}),
    rw("recovery", ["lan"], {{ lan: "http://192.168.1.10:18000/recovery/" }})
  ];
  s.pageviewMap = {{}};
  s.filters = {{ search: "", status: "", form: "", pending: false, redundant: false }};
  s.networkContext = {{ available: true, selectedIp: "100.64.0.1" }};
  s.networkExpiresAt = 1e9;
}}
function labels(options) {{ return options.badges.map(b => b.label); }}

setup(true);
// 徽章：私网/公网/仅本机/风险
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("album"))), JSON.stringify(["LAN"]));
assert.ok(s.visibilityRowOptions("album").badges[0].title.includes("应用默认值"));
assert.ok(s.visibilityRowOptions("album").badges[0].title.includes("192.168.1.0/24"));
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("showcase"))), JSON.stringify(["公网直连"]));
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("loop"))), JSON.stringify(["回环回源"]));
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("draft"))), JSON.stringify(["仅本机"]));
assert.ok(s.visibilityRowOptions("draft").badges[0].title.includes("不保证服务正在运行"));
// 正常生效的公网绑定不误报为残留
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("residual"))), JSON.stringify(["LAN", "回环回源"]));
// 风险文字优先并与已有授权并列
const reviewLabels = labels(s.visibilityRowOptions("review"));
assert.ok(reviewLabels.indexOf("待复核") >= 0 && reviewLabels.indexOf("可能仍公开") >= 0, reviewLabels.join(","));
assert.ok(reviewLabels.indexOf("LAN") > reviewLabels.indexOf("可能仍公开"), reviewLabels.join(","));
assert.ok(labels(s.visibilityRowOptions("recovery")).indexOf("需恢复") >= 0);

// 出口关闭：公网按钮置灰，残留行独立显示红色撤回入口
setup(false);
const residualOpts = s.visibilityRowOptions("residual");
assert.strictEqual(JSON.stringify(labels(residualOpts)), JSON.stringify(["可能仍公开", "LAN", "回环回源"]));
assert.ok(residualOpts.publicReason);
assert.strictEqual(residualOpts.revokeOnly, true);
assert.ok(s.visibilityRowOptions("showcase").revokeOnly);
assert.ok(!s.visibilityRowOptions("draft").revokeOnly);
const residualRow = s.instances.find(r => r.id === "residual");
const residualHtml = LWA.rowHtml(residualRow, {{}}, "lan", null, Object.assign({{}}, residualOpts, {{ compact: true }}));
assert.ok(residualHtml.includes('data-op="network-revoke"'), residualHtml);
assert.strictEqual((residualHtml.match(/data-op="network-revoke"/g) || []).length, 1);
assert.ok(residualHtml.includes("可能仍公开"));

// A03：列表 scopes 为空但快照仍授权 Tailscale → 徽章 Tailscale、地址待核实
setup(true);
const stoppedOpts = s.visibilityRowOptions("stopped");
assert.strictEqual(JSON.stringify(labels(stoppedOpts)), JSON.stringify(["Tailscale"]));
assert.strictEqual(stoppedOpts.address.tailscale.state, "pending");
assert.strictEqual(stoppedOpts.address.tailscale.reason, "unverified");
assert.ok(stoppedOpts.address.tailscale.titleReason.includes("服务已停止"));
assert.ok(stoppedOpts.address.tailscale.titleReason.includes("后端未监听"));
const stoppedRow = s.instances.find(r => r.id === "stopped");
const stoppedHtml = LWA.rowHtml(stoppedRow, {{}}, "tailscale", "100.64.0.1", Object.assign({{}}, stoppedOpts, {{ compact: true }}));
assert.ok(stoppedHtml.includes("已授权，地址待核实"), stoppedHtml);
assert.ok(stoppedHtml.includes("network-badge-ts"), stoppedHtml);
assert.ok(!stoppedHtml.includes('href="http://192.168.1.10'), stoppedHtml);

// 快照失效：不显示「仅本机」，地址不借用旧字段
s.visibility.stale = true;
assert.strictEqual(JSON.stringify(labels(s.visibilityRowOptions("draft"))), JSON.stringify(["待核实"]));
assert.ok(labels(s.visibilityRowOptions("album")).indexOf("仅本机") === -1);
assert.strictEqual(s.visibilityRowOptions("album").address.lan.state, "unknown");
assert.ok(s.visibilityRowOptions("album").privateReason);
const staleHtml = LWA.rowHtml(s.instances[0], {{}}, "lan", null, Object.assign({{}}, s.visibilityRowOptions("album"), {{ compact: true }}));
assert.ok(!staleHtml.includes('href="http://192.168.1.10'), staleHtml);
assert.ok(staleHtml.includes("权限待核实"), staleHtml);
setup(true);

// 新模型缺字段：不得退回旧版主机名替换
const nofieldRow = rw("nofield", [], {{}}, {{ lanUrl: "http://192.168.1.10:18000/nofield/", routeUrl: "http://192.168.1.10:18000/nofield/" }});
delete nofieldRow.visibilityPrivateScopes;
delete nofieldRow.visibilityPrivateUrls;
s.instances.push(nofieldRow);
s.visibility.snapshot.instances.nofield = mk("nofield", {{ authorized: {{ private: ["lan"], public: null }} }});
assert.strictEqual(s.visibilityRowOptions("nofield").address.lan.state, "unknown");
const nofieldHtml = LWA.rowHtml(nofieldRow, {{}}, "lan", null, Object.assign({{}}, s.visibilityRowOptions("nofield"), {{ compact: true }}));
assert.ok(nofieldHtml.includes("权限待核实"), nofieldHtml);
assert.ok(!nofieldHtml.includes('href="http://192.168.1.10:18000/nofield/"'), nofieldHtml);

// 明确旧工作区：沿用旧模型地址显示与只读标记
s.visibility.snapshot = {{ model: "legacy" }};
const legacyRow = {{ id: "oldrow", name: "oldrow", status: "running", runtime: "shared-static",
  servingMode: "shared-static", stack: [], redundant: false,
  lanUrl: "http://192.168.1.10:18000/old/", localhostUrl: "http://127.0.0.1:18000/" }};
s.instances.push(legacyRow);
assert.strictEqual(s.visibilityRowOptions("oldrow").badges[0].label, "旧版只读");
assert.ok(s.visibilityRowOptions("oldrow").privateReason);
assert.strictEqual(s.visibilityRowOptions("oldrow").address.lan.state, "legacy");
const legacyLan = LWA.rowHtml(legacyRow, {{}}, "lan", null, Object.assign({{}}, s.visibilityRowOptions("oldrow"), {{ compact: true }}));
assert.ok(legacyLan.includes("192.168.1.10:18000/old/"), legacyLan);
const legacyTs = LWA.rowHtml(legacyRow, {{}}, "tailscale", "100.64.0.1", Object.assign({{}}, s.visibilityRowOptions("oldrow"), {{ compact: true }}));
assert.ok(legacyTs.includes("100.64.0.1:18000/old/"), legacyTs);
setup(true);

// 宽屏 11 列 / 窄屏 10 列；遵循「技术方案 → 网络范围 → 访问地址 → 统计与操作」，移除独立「端口」列，容器映射并入本机行
const albumRow = Object.assign({{}}, s.instances.find(r => r.id === "album"), {{ portMappingLabel: "8000→18000" }});
const albumOpts = s.visibilityRowOptions("album");
const wideHtml = LWA.rowHtml(albumRow, {{}}, "lan", null, Object.assign({{}}, albumOpts, {{ compact: false }}));
const compactHtml = LWA.rowHtml(albumRow, {{}}, "lan", null, Object.assign({{}}, albumOpts, {{ compact: true }}));
assert.strictEqual((wideHtml.match(/<td/g) || []).length, 11);
assert.strictEqual((compactHtml.match(/<td/g) || []).length, 10);
function tds(html) {{ return html.split("<td").slice(1); }}
assert.ok(tds(wideHtml)[1].includes("badge-running"), wideHtml);
assert.ok(tds(wideHtml)[6].includes("cell-net"), wideHtml);
assert.ok(tds(wideHtml)[7].includes("cell-url"), wideHtml);
assert.ok(!tds(wideHtml)[0].includes("network-ops"), wideHtml);
assert.ok(tds(wideHtml)[6].includes("network-ops"), wideHtml);
assert.ok(tds(wideHtml)[7].includes('18000</a><span class="url-port-note">（映射 8000→18000）</span><button'), wideHtml);
assert.ok(tds(wideHtml)[7].includes('data-url="http://127.0.0.1:18000/album/"'), wideHtml);
assert.ok(tds(compactHtml)[1].includes("badge-running"), compactHtml);
assert.ok(tds(compactHtml)[6].includes("cell-url"), compactHtml);
assert.ok(tds(compactHtml)[0].includes("network-ops"), compactHtml);
assert.ok(tds(compactHtml)[0].includes("network-badges"), compactHtml);
assert.ok(!compactHtml.includes('class="cell-net"'), compactHtml);
for (const html of [wideHtml, compactHtml]) {{
  assert.strictEqual((html.match(/data-op="network-private"/g) || []).length, 1);
  assert.strictEqual((html.match(/data-op="network-public"/g) || []).length, 1);
  assert.strictEqual((html.match(/data-detail="album"/g) || []).length, 1);
}}

// 状态列收敛为单一核心状态：运行中但验证降级归并为「降级运行」，最近一次部署失败下沉到 title，绝不渲染第二排双徽标
const failedOpRow = Object.assign({{}}, albumRow, {{
  lastOperation: {{ kind: "deploy", status: "failed", error: "boom" }},
  verificationOverall: "degraded",
}});
const failedOpHtml = LWA.rowHtml(failedOpRow, {{}}, "lan", null, Object.assign({{}}, albumOpts, {{ compact: false }}));
const failedStatusTd = tds(failedOpHtml)[1];
assert.strictEqual((failedStatusTd.match(/class="badge /g) || []).length, 1, failedStatusTd);
assert.ok(!failedStatusTd.includes("status-line-sub"), failedStatusTd);
assert.ok(failedStatusTd.includes("badge-degraded") && failedStatusTd.includes(">降级运行<"), failedStatusTd);
assert.ok(failedStatusTd.includes("最近一次部署 · 失败：boom"), failedStatusTd);

// 表头模板：宽窄两套列序、三态单选组（局域网/Tailscale/公网）与悬停 3 秒 Toast
const tpl = root.template;
assert.ok(tpl.includes('v-if="compactTable"'));
assert.ok(tpl.includes('v-else'));
assert.ok(tpl.includes(">局域网</span>"));
assert.ok(tpl.includes(">Tailscale</span>"));
assert.ok(tpl.includes(">公网</span>"));
assert.ok(!tpl.includes("看局域网"));
assert.ok(!tpl.includes("看 Tailscale"));
assert.ok(!tpl.includes("address-mode-explain"));
assert.ok(tpl.includes("onAddressHeaderEnter"));
assert.ok(tpl.includes("onAddressHeaderLeave"));
assert.ok(tpl.includes('role="radiogroup"'));
assert.ok(tpl.includes('name="address-mode"'));
assert.ok(tpl.includes("网络范围"));
assert.ok(!tpl.includes('role="switch"'));
assert.ok(!tpl.includes("address-toggle"));
// 宽屏表头 11 列 / 窄屏表头 10 列；移除「期望」「资源」「端口」列，网络范围置于访问地址之前
const compactHead = tpl.split('<tr v-if="compactTable">')[1].split("</tr>")[0];
const wideHead = tpl.split("<tr v-else>")[1].split("</tr>")[0];
assert.strictEqual((compactHead.match(/<th\\b/g) || []).length, 10);
assert.strictEqual((wideHead.match(/<th\\b/g) || []).length, 11);
assert.ok(!wideHead.includes("<th>期望</th>") && !wideHead.includes("<th>资源</th>") && !wideHead.includes("<th>端口</th>"), wideHead);
assert.ok(!compactHead.includes("<th>期望</th>") && !compactHead.includes("<th>资源</th>") && !compactHead.includes("<th>端口</th>"), compactHead);
assert.ok(wideHead.indexOf("<th>技术栈</th>") < wideHead.indexOf("<th>网络范围</th>"), wideHead);
assert.ok(wideHead.indexOf("<th>网络范围</th>") < wideHead.indexOf('class="th-address"'), wideHead);
assert.ok(wideHead.indexOf('class="th-address"') < wideHead.indexOf("<th>浏览量</th>"), wideHead);

// 空表 / 无匹配 / 加载失败列数与布局一致
const tbody = root.computed.tbodyHtml;
s.compactTable = true;
s.instances = []; s.loadError = "";
assert.ok(tbody.call(s).includes('colspan="10"'));
s.loadError = "加载失败";
assert.ok(tbody.call(s).includes('colspan="10"'));
s.compactTable = false;
assert.ok(tbody.call(s).includes('colspan="11"'));
s.loadError = "";
assert.ok(tbody.call(s).includes('colspan="11"'));
s.instances = [albumRow]; s.filteredInstances = []; s.compactTable = true;
assert.ok(tbody.call(s).includes('colspan="10"'));
s.compactTable = false;
assert.ok(tbody.call(s).includes('colspan="11"'));

// 顶栏：出口状态、待核实、风险红点与统一摘要
setup(true);
s.compactTable = false;
s.visibility.outletEnabled = false;
assert.strictEqual(root.computed.networkSettingsLabel.call(s), "网络设置");
s.visibility.outletEnabled = true;
assert.strictEqual(root.computed.networkSettingsLabel.call(s), "网络设置 · 出口已开");
s.visibility.stale = true;
assert.strictEqual(root.computed.networkSettingsLabel.call(s), "网络设置 · 待核实");
s.visibility.stale = false;
const risk = root.computed.visibilityRiskSummary.call(s);
assert.strictEqual(risk.hasRisk, true);
assert.ok(risk.publicIds.indexOf("review") >= 0);
assert.strictEqual(risk.reviewCount, 1);
const summary = root.computed.networkSettingsSummary.call(s);
assert.ok(summary.includes("管理面 仅本机"), summary);
assert.ok(summary.includes("新实例默认 LAN"), summary);
assert.ok(summary.includes("公网出口已开启"), summary);
assert.ok(tpl.includes("networkSettingsLabel"));
assert.ok(tpl.includes("networkSettingsRisk"));
assert.ok(tpl.includes("risk-dot"));
assert.ok(tpl.includes("sr-only"));
assert.ok(tpl.includes("data-open-risks"));
assert.ok(tpl.includes("openVisibilityRisks"));
assert.strictEqual(typeof s.openVisibilityRisks, "function");
""")


def test_detail_and_snapshot_sync_share_private_address_state() -> None:
    """P0 地址判定：列表与详情共用同源快照；宿主/范围/快照变化同步已打开详情。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, requests = [];
let visibilityData = null;
let visibilityFail = false;
function rowObj() {{
  return {{
    id: "books", name: "资料库", status: "running", desiredState: "running",
    kind: "static", runtime: "shared-static", servingMode: "shared-static",
    stack: [], redundant: false, updatedAt: "2026-12-25T10:00:00+08:00",
    hostPort: 18000, routeHost: "books",
    lastMemoryBytes: 134217728, lastCpuPercent: 12.5,
    lanUrl: "http://192.168.1.10:9999/bogus/",
    hostLanUrl: "http://192.168.1.10:9999/host-bogus/",
    routeUrl: "http://192.168.1.10:9999/route-bogus/",
    localhostUrl: "http://127.0.0.1:18000/",
    visibilityPrivateScopes: ["lan", "tailscale"],
    visibilityPrivateUrls: {{
      lan: "https://192.168.1.10:8443/books/",
      tailscale: "http://100.64.0.1:9443/books/"
    }}
  }};
}}
function snapshot(privScopes) {{
  return {{
    ok: true, model: "visibility-v1", readOnly: true, workspaceRevision: 1,
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ "private": ["lan"] }},
    outlet: {{ enabled: false }},
    gateway: {{ restricted: false }},
    instances: {{
      books: {{
        instanceId: "books", instanceIdentity: "id-books", managed: true, orphan: false, writable: true, identityState: "active",
        status: "effective", statusLabel: "已生效", reason: "", policyRevision: 1,
        privateScopeSource: "manual", privateScopeSourceLabel: "手动配置",
        authorized: {{ private: privScopes, public: null }},
        recommendedUrls: (privScopes.indexOf("lan") >= 0
          ? [{{ kind: "private-lan", url: "https://192.168.1.10:8443/books/" }}]
          : []).concat(privScopes.indexOf("tailscale") >= 0
            ? [{{ kind: "private-tailscale", url: "http://100.64.0.1:9443/books/" }}]
            : []),
        lanNetworks: [], addressWarnings: [], noRouteReason: "", possiblyPublic: false
      }}
    }}
  }};
}}
function response(data) {{
  return {{
    ok: true, status: 200,
    headers: {{ get: (k) => k.toLowerCase().indexOf("api-version") >= 0 ? "1" : null }},
    json: () => Promise.resolve(data)
  }};
}}
context.window.LWA.createManagerApp({{createApp: r => {{ root = r; return {{}}; }}}}, {{
  document: null,
  fetch: (path) => {{
    requests.push(path);
    if (path === "/api/instances/books") {{
      return Promise.resolve(response({{ instance: rowObj(), manifest: {{}} }}));
    }}
    if (path === "/api/visibility") {{
      if (visibilityFail) return Promise.reject(new Error("network down"));
      return Promise.resolve(response(visibilityData));
    }}
    return Promise.resolve(response({{ ok: true }}));
  }},
  now: () => 1000,
}});
const s = root.data(); Object.assign(s, root.methods);
s.visibility.outletEnabled = false;
s.visibility.snapshot = snapshot(["lan", "tailscale"]);
s.visibility.stale = false;
s.instances = [rowObj()];
s.networkContext = {{ available: true, selectedIp: "100.64.0.1" }};
s.networkExpiresAt = 1e9;

async function run() {{
  s.openDetail("books");
  await new Promise(resolve => setImmediate(resolve));
  assert.strictEqual(requests.length, 1);
  // 详情只展示已核实入口，不展示原始字段里的陈旧地址
  assert.ok(s.drawer.body.includes('href="https://192.168.1.10:8443/books/"'), s.drawer.body);
  assert.ok(!s.drawer.body.includes("bogus"), s.drawer.body);
  assert.ok(!s.drawer.body.includes("100.64.0.1:9443"), s.drawer.body);
  // 详情抽屉保留 CPU/内存实际用量（表格不再显示「资源」列）
  assert.ok(s.drawer.body.includes("资源占用"), s.drawer.body);
  assert.ok(s.drawer.body.includes("128.0MiB"), s.drawer.body);
  assert.ok(s.drawer.body.includes("12.5%"), s.drawer.body);
  // 切换 Tailscale 视图：仅更换地址，不重新请求详情
  s.selectAddressMode("tailscale");
  assert.ok(s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'), s.drawer.body);
  assert.ok(!s.drawer.body.includes("192.168.1.10:8443"), s.drawer.body);
  assert.strictEqual(requests.length, 1);
  // 快照撤销 Tailscale：已打开详情与新列表入口立即移除旧链接
  visibilityData = snapshot(["lan"]);
  await s.loadVisibility();
  assert.ok(!s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'), s.drawer.body);
  assert.ok(s.drawer.body.includes("未授权 Tailscale"), s.drawer.body);
  s.compactTable = true;
  const rowHtml = context.window.LWA.rowHtml(rowObj(), {{}}, "tailscale", "100.64.0.1",
    s.visibilityRowOptions("books"));
  assert.ok(!rowHtml.includes("100.64.0.1:9443"), rowHtml);
  assert.ok(rowHtml.includes("未授权 Tailscale"), rowHtml);
  // 快照加载失败：详情不显示上轮链接，也不回退旧模型主机名替换
  visibilityFail = true;
  await s.loadVisibility();
  assert.strictEqual(s.visibility.stale, true);
  assert.ok(s.drawer.body.includes("权限待核实"), s.drawer.body);
  assert.ok(!s.drawer.body.includes("100.64.0.1:9443"), s.drawer.body);
  assert.ok(!s.drawer.body.includes("bogus"), s.drawer.body);
  // 恢复快照后，详情立即回到已核实入口
  visibilityFail = false;
  visibilityData = snapshot(["lan", "tailscale"]);
  await s.loadVisibility();
  assert.strictEqual(s.visibility.stale, false);
  assert.ok(s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'), s.drawer.body);
  // 列表行变化后详情立即采用同一列表行的判断，不保留详情旧字段里的失效链接
  s.instances = [Object.assign({{}}, rowObj(), {{
    visibilityPrivateScopes: [], visibilityPrivateUrls: {{}}
  }})];
  s.refreshDetailAddressMode();
  assert.ok(!s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'), s.drawer.body);
  assert.ok(!s.drawer.body.includes('href="https://192.168.1.10:8443/books/"'), s.drawer.body);
  assert.ok(s.drawer.body.includes("待核实"), s.drawer.body);
  // 列表与详情字段冲突时也隐藏旧链接，直到两侧重新一致
  s.instances = [rowObj()];
  s.refreshDetailAddressMode();
  assert.ok(s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'), s.drawer.body);
  const detailWithOld = Object.assign({{}}, s._detailData, {{ instance: Object.assign({{}}, rowObj(), {{
    visibilityPrivateScopes: ["lan"], visibilityPrivateUrls: {{ lan: "https://192.168.1.10:8443/books/" }}
  }}) }});
  const listedWithBoth = [rowObj()];
  s._detailData = detailWithOld;
  s.instances = listedWithBoth;
  s.refreshDetailAddressMode();
  assert.ok(!s.drawer.body.includes("192.168.1.10:8443"), s.drawer.body);
  assert.ok(!s.drawer.body.includes("100.64.0.1:9443"), s.drawer.body);
  assert.ok(s.drawer.body.includes("待核实"), s.drawer.body);
  s._detailData = Object.assign({{}}, detailWithOld, {{ instance: rowObj() }});
  s.refreshDetailAddressMode();
  // 同一快照及详情仍保留旧入口时，列表缺行必须优先，不能回退到详情字段。
  s.instances = [];
  s.refreshDetailAddressMode();
  assert.ok(!s.drawer.body.includes("100.64.0.1:9443"), "列表缺行后仍显示旧入口");
  assert.ok(s.drawer.body.includes("待核实"));
  s.instances = [rowObj()];
  s.refreshDetailAddressMode();
  assert.ok(s.drawer.body.includes('href="http://100.64.0.1:9443/books/"'));
  // 宿主缓存失效：详情暂停显示 Tailscale 链接
  s.acceptNetworkContext({{ available: false, state: "stale", validForSeconds: 60 }});
  assert.equal(s.addressMode, "tailscale");
  assert.ok(s.drawer.body.includes("地址待核实"), s.drawer.body);
  assert.ok(!s.drawer.body.includes("100.64.0.1:9443"), s.drawer.body);
}}
run().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_visibility_identity_gate_and_lost_alert_persistence() -> None:
    """评审修复：身份待核实统一禁用写入口；关闭弹窗不清除失联告警，恢复快照后才解除。"""
    _run(f"""
const assert = require("node:assert/strict");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
function response(data) {{
  return {{
    ok: true, status: 200,
    headers: {{ get: (k) => k.toLowerCase().indexOf("api-version") >= 0 ? "1" : null }},
    json: () => Promise.resolve(data)
  }};
}}
const snap = () => ({{
  ok: true, model: "visibility-v1", readOnly: true, workspaceRevision: 3,
  management: {{ scope: "local", networks: [] }},
  applicationDefault: {{ "private": ["lan"] }},
  outlet: {{ enabled: true }},
  gateway: {{ restricted: false }},
  instances: {{
    demo: {{
      instanceId: "demo", managed: true, orphan: false, writable: true,
      identityState: "pending",
      status: "effective", authorized: {{ private: ["lan"], public: null }},
      recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:18000/demo/" }}],
      lanNetworks: [], addressWarnings: [], noRouteReason: "", possiblyPublic: false
    }}
  }}
}});
let root;
context.window.LWA.createManagerApp({{createApp: r => {{ root = r; return {{}}; }}}}, {{
  document: null,
  fetch: (path) => Promise.resolve(response(path === "/api/visibility" ? snap() : {{ ok: true }})),
  now: () => 1000,
}});
const s = root.data(); Object.assign(s, root.methods);
s.$refs = {{}};
s.$nextTick = (fn) => {{ if (typeof fn === "function") fn(); }};
s.visibility.outletEnabled = true;
s.visibility.stale = false;
s.visibility.snapshot = snap();
s.instances = [{{
  id: "demo", name: "演示", status: "running",
  visibilityPrivateScopes: ["lan"],
  visibilityPrivateUrls: {{ lan: "http://192.168.1.10:18000/demo/" }},
  localhostUrl: "http://127.0.0.1:18000/"
}}];

// 身份待核实（非 active）：徽章与操作按钮统一只读
const pendingInst = s.visibility.snapshot.instances.demo;
assert.equal(s.visibilityIsWritableInstance(pendingInst), false);
const pendingOpts = s.visibilityRowOptions("demo");
assert.ok(pendingOpts.privateReason, pendingOpts.privateReason);
assert.ok(pendingOpts.publicReason, pendingOpts.publicReason);
assert.equal(pendingOpts.revokeOnly, false);
assert.ok(pendingOpts.badges.some(b => b.label === "待核实"), JSON.stringify(pendingOpts.badges));
s.openVisibilityDialog("private", "demo");
s.openVisibilityDialog("public", "demo");
s.openVisibilityDialog("revoke", "demo");
assert.equal(s.visibilityDialog, null);
// 身份字段缺失也不得放开写入口
const missingIdentity = Object.assign({{}}, pendingInst);
delete missingIdentity.identityState;
s.visibility.snapshot.instances.demo = missingIdentity;
assert.equal(s.visibilityIsWritableInstance(missingIdentity), false);
assert.ok(s.visibilityRowOptions("demo").privateReason);
assert.ok(s.visibilityRowOptions("demo").badges.some(b => b.label === "待核实"));
// active 但缺少有效身份标识时，不能让两个 undefined 匹配或授权同名重建的实例。
pendingInst.identityState = "active";
s.visibility.snapshot.instances.demo = pendingInst;
for (const identity of [undefined, null, "", "  ", 123]) {{
  pendingInst.instanceIdentity = identity;
  const opts = s.visibilityRowOptions("demo");
  assert.ok(opts.privateReason && opts.publicReason, "缺少唯一身份仍可编辑");
  assert.ok(opts.badges.some(b => b.label === "待核实"));
  assert.equal(opts.address.lan.state, "unknown");
  s.openVisibilityDialog("private", "demo");
  s.openVisibilityDialog("public", "demo");
  assert.equal(s.visibilityDialog, null);
  s.visibilityDialog = {{ kind: "private", id: "demo", identity }};
  assert.equal(root.computed.visibilityEditorTargets.call(s).length, 0);
  s.visibilityDialog = null;
}}
pendingInst.instanceIdentity = "id-demo";
const activeOpts = s.visibilityRowOptions("demo");
assert.equal(activeOpts.privateReason, "");
assert.equal(activeOpts.publicReason, "");
s.openVisibilityDialog("private", "demo");
assert.ok(s.visibilityDialog && s.visibilityDialog.kind === "private");
s.visibilityDialog = null;

// 管理面失联告警：关闭网络设置弹窗只取消草稿，不清除告警与恢复提示
s.visibility.snapshot = snap();
s.visibility.management.lost = true;
s.visibility.management.recoveryNotice = "当前远程会话可能已失联；请在本机访问 http://127.0.0.1:17800/";
s.visibility.management.preview = {{ digest: "x" }};
s.visibility.management.scope = "lan";
s.visibility.management.networksText = "10.0.0.0/8";
s.visibilityDialog = {{ kind: "workspace" }};
s.closeVisibilityDialog();
assert.equal(s.visibilityDialog, null);
assert.equal(s.visibility.management.preview, null);
assert.equal(s.visibility.management.lost, true);
assert.equal(s.visibility.management.recoveryNotice,
  "当前远程会话可能已失联；请在本机访问 http://127.0.0.1:17800/");
assert.equal(s.visibility.management.scope, "local");

// 管理面重新可访问并加载到有效快照后才清除告警
async function run() {{
  await s.loadVisibility();
  assert.equal(s.visibility.management.lost, false);
  assert.equal(s.visibility.management.recoveryNotice, "");
}}
run().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_management_lost_ignores_older_poll_and_resumes_after_verification() -> None:
    """失联前发出的状态查询不能用旧快照清除告警，重新核实后只恢复一轮轮询。"""
    _run(f"""
const assert = require("node:assert/strict");
const context = {{ window: {{}}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, finishOldPoll, intervals = 0;
const reply = data => ({{ ok: true, json: async () => data }});
const snap = {{
  ok: true, model: "visibility-v1", instances: {{}}, management: {{scope: "local", networks: []}},
  applicationDefault: {{private: []}}, outlet: {{enabled: false}}, gateway: {{restricted: false}}
}};
context.window.LWA.createManagerApp({{createApp: r => {{root = r; return {{}};}}}}, {{
  fetch: async path => {{
    if (path.endsWith("/management/apply")) return reply({{ok: true, changed: true, sessionLost: true}});
    if (!finishOldPoll) return new Promise(resolve => {{finishOldPoll = () => resolve(reply(snap));}});
    return reply(snap);
  }},
  setInterval: () => ++intervals,
  clearInterval: () => {{}},
}});
const s = root.data(); Object.assign(s, root.methods);
s.toast = () => {{}};
s._timer = 12;
s.visibility.snapshot = snap;
const management = s.visibility.management;
management.scope = "local";
management.preview = {{target: {{scope: "local", networks: []}}, confirmationDigest: "digest"}};
async function run() {{
  const poll = s.loadVisibility({{poll: true}});
  await s.visibilityApplyManagement();
  assert.equal(management.lost, true);
  finishOldPoll();
  await poll;
  assert.equal(management.lost, true, "失联前的旧请求清除了告警");
  assert.ok(management.recoveryNotice);
  assert.equal(s._timer, null);
  await s.loadVisibility();
  assert.equal(management.lost, false);
  assert.equal(management.recoveryNotice, "");
  await s.loadVisibility();
  assert.equal(intervals, 1);
}}
run().catch(e => {{console.error(e);process.exitCode=1;}});
""")


def test_public_view_residual_risk_without_active_grant() -> None:
    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const LWA = context.window.LWA;
let root;
LWA.createManagerApp({{createApp: r => {{root = r; return {{}};}}}}, {{}});
const s = Object.assign(root.data(), root.methods);
const row = {{id:"books", visibilityPrivateScopes:[]}};
const inst = {{
  instanceId:"books", instanceIdentity:"id-books", managed:true, identityState:"active",
  authorized:{{private:[], public:null}}, possiblyPublic:true, status:"residual_public",
  recommendedUrls:[{{kind:"public-direct", url:"http://192.0.2.10:8080/"}}]
}};
s.instances = [row];
s.visibility.snapshot = {{model:"visibility-v1", instances:{{books:inst}}, gateway:{{restricted:false}}}};
s.addressMode = "public";
s._detailData = {{instance:row}};
for (const enabled of [false,true]) {{
  s.visibility.outletEnabled = enabled;
  const opts = s.visibilityRowOptions("books");
  const html = LWA.urlHtml(row,"public",null,opts.address.public);
  assert.ok(html.includes("可能仍公开") && html.includes("风险与恢复") && html.includes("核实旧监听"), html);
  assert.ok(!html.includes("使用本行「撤回公网」") && !html.includes("预览撤回公网"), html);
  assert.ok(!html.includes("未授权公网") && !html.includes("href="), html);
  assert.equal(opts.revokeOnly, !enabled);
  s.refreshDetailAddressMode();
  assert.ok(s.drawer.body.includes("可能仍公开"));
  assert.ok(!s.drawer.body.includes("未授权公网") && !s.drawer.body.includes("192.0.2.10"));
}}
inst.writable = false;
const readOnly = s.visibilityRowOptions("books");
assert.ok(LWA.urlHtml(row,"public",null,readOnly.address.public).includes("风险与恢复"));
inst.writable = true;
inst.status = "effective";
inst.authorized.public = {{mode:"direct"}};
assert.equal(s.visibilityRowOptions("books").address.public.state, "ready");
""")


def test_guard_badge_requires_verified_alias_path() -> None:
    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
const row = {{routeHost:"books", aliasGuardResult:"failed:alias-white-screen"}};
for (const mode of ["lan", "tailscale"]) {{
  for (const path of ["/", "/books-2/", "/books/", "/books/sub/"]) {{
    const html = context.window.LWA.urlHtml(row,mode,null,{{state:"ready", url:"http://192.0.2.10:8443"+path}});
    assert.equal(html.includes("failed:alias-white-screen"), path.startsWith("/books/"), html);
  }}
}}
""")


def test_initial_visibility_error_agrees_with_address_badge() -> None:
    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root;
context.window.LWA.createManagerApp({{createApp: r => {{root = r; return {{}};}}}}, {{
  fetch: async () => {{throw new Error("offline");}}
}});
const s = Object.assign(root.data(),root.methods);
s.instances = [{{id:"books",visibilityPrivateScopes:[]}}];
const loading = s.loadVisibility();
assert.equal(s.visibilityRowOptions("books").badges[0].label, "读取中");
assert.match(root.computed.networkSettingsSummary.call(s),/正在读取/);
loading.then(() => {{
  const opts = s.visibilityRowOptions("books");
  assert.equal(opts.badges[0].label,"待核实");
  assert.match(opts.badges[0].title,/刷新/);
  assert.equal(opts.address.lan.loading,false);
  assert.match(root.computed.networkSettingsSummary.call(s),/待核实/);
  assert.ok(opts.privateReason && opts.publicReason);
}}).catch(e => {{console.error(e);process.exitCode=1;}});
""")


def test_visibility_pending_write_prevents_cross_dialog_draft_loss() -> None:
    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
let root, finish;
const instance = id => ({{instanceId:id, instanceIdentity:"id-"+id, managed:true,
  identityState:"active", authorized:{{private:["lan"],public:null}}}});
const snap = {{ok:true,model:"visibility-v1",instances:{{a:instance("a"),b:instance("b")}},
  management:{{scope:"local",networks:[]}}, applicationDefault:{{private:[]}},
  gateway:{{restricted:false}},outlet:{{enabled:true}}}};
const reply = data => ({{ok:true,json:async () => data}});
context.window.LWA.createManagerApp({{createApp:r => {{root=r;return {{}};}}}}, {{
  fetch: async path => {{
    if (path.endsWith("/apply")) return new Promise(resolve => {{finish = resolve;}});
    return reply(path === "/api/visibility" ? snap : {{ok:true}});
  }}
}});
const s = Object.assign(root.data(),root.methods);
s.$refs = {{}};
s.$nextTick = fn => fn();
s.toast = () => {{}};
const v = s.visibility;
v.snapshot = snap;
async function run() {{
  s.openVisibilityDialog("private","a");
  v.instancePrivatePreview.a = {{confirmationDigest:"a-confirm"}};
  const apply = s.visibilityApplyInstancePrivate("a");
  assert.equal(v.instancePrivateSubmitting.a,true);
  s.closeVisibilityDialog();
  s.openVisibilityDialog("private","b");
  assert.equal(s.visibilityDialog?.id,"a","提交期间切换到了另一个实例");
  finish(reply({{ok:true,changed:true}}));
  await apply;
  await new Promise(resolve => setImmediate(resolve));
  s.closeVisibilityDialog();
  s.openVisibilityDialog("private","b");
  assert.equal(s.visibilityDialog?.id,"b");
  s.visibilityToggleInstancePrivate("b","tailscale",true);
  v.instanceLanNetworks.b = "10.0.0.0/8";
  v.instancePrivatePreview.b = {{confirmationDigest:"b-confirm"}};
  const failed = s.visibilityApplyInstancePrivate("b");
  finish({{ok:false,status:400,json:async () => ({{error:{{message:"invalid"}}}})}});
  await failed;
  assert.ok(s.hasVisibilityPrivate("b","tailscale"));
  assert.equal(v.instanceLanNetworks.b,"10.0.0.0/8");
  s.closeVisibilityDialog();
  assert.equal(s.visibilityDialog,null);
  s.visibilityRiskSummary = root.computed.visibilityRiskSummary.call(s);
  s.openVisibilityDialog("workspace");
  v.outletSubmitting = true;
  s.closeVisibilityDialog();
  assert.equal(s.visibilityDialog?.kind,"workspace");
  s.needToken = true;
  root.watch.needToken.call(s,true);
  assert.equal(s.visibilityDialog,null,"令牌弹窗仍须可以接管");
}}
run().catch(e => {{console.error(e);process.exitCode=1;}});
""")


def test_review_p1_p2_p3_fixes() -> None:
    """评审缺陷回归：P1 矮屏恢复外层滚动、P2 风险区可写残留/出口刷新顺序/旧模型过期守卫、P3 渲染 O(n)。"""
    css = STYLE_CSS.read_text(encoding="utf-8")
    assert "overflow-y: auto;" in css
    assert "min-height: 200px;" in css
    assert "html, body { height: 100%; overflow: hidden; }" not in css
    stat_card_rule = _css_rule(css, ".stat-card")
    stat_value_rule = _css_rule(css, ".stat-value")
    assert "flex-direction: row;" in stat_card_rule
    assert "align-items: center;" in stat_card_rule
    assert "justify-content: space-between;" in stat_card_rule
    assert "font-size: 24px;" in stat_value_rule

    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const LWA = context.window.LWA;
let root;
let nextSnap = null;
const reply = data => ({{
  ok: true,
  status: 200,
  headers: {{ get: k => k.toLowerCase().indexOf("api-version") >= 0 ? "1" : null }},
  json: async () => data,
}});
LWA.createManagerApp({{createApp: r => {{root = r; return {{}};}}}}, {{
  fetch: async path => reply(path === "/api/visibility" ? nextSnap : {{ok: true}}),
}});

// P2：支持区展示仍可写实例的公网残留风险，并与只读记录去重
{{
  const s = Object.assign(root.data(), root.methods);
  s.visibility.outletEnabled = false;
  s.visibility.snapshot = {{
    ok: true, model: "visibility-v1", gateway: {{ restricted: true }},
    outlet: {{ enabled: false }},
    instances: {{
      writable_risk: {{
        instanceId: "writable_risk", instanceIdentity: "id-w", managed: true, orphan: false,
        writable: true, identityState: "active", status: "residual_public", statusLabel: "公网残留",
        possiblyPublic: true, reason: "旧端口 42000 仍在监听",
        authorized: {{ private: [], public: null }}, recommendedUrls: [],
      }},
      readonly_risk: {{
        instanceId: "readonly_risk", instanceIdentity: "id-r", managed: false, orphan: true,
        writable: false, identityState: "deleted", status: "residual_public", statusLabel: "已删除",
        possiblyPublic: true, reason: "孤儿残留",
        authorized: {{ private: [], public: null }}, recommendedUrls: [],
      }},
    }},
  }};
  Object.defineProperty(s, "visibilityPublicRisks", {{
    get: () => root.computed.visibilityPublicRisks.call(s),
  }});
  const writableRisks = root.computed.visibilityWritablePublicRisks.call(s);
  assert.strictEqual(JSON.stringify(writableRisks.map(i => i.instanceId)), JSON.stringify(["writable_risk"]));
  // BUG-1541：同名旧身份仅进入只读区，不能遮住当前身份或与 Object 原型同名的实例。
  const instances = s.visibility.snapshot.instances;
  instances.readonly_risk.instanceId = "writable_risk";
  instances.constructor = {{ ...instances.writable_risk, instanceId: "constructor", instanceIdentity: "id-c" }};
  const writable = root.computed.visibilityWritablePublicRisks.call(s);
  assert.deepStrictEqual(Array.from(writable, i => i.instanceIdentity), ["id-w", "id-c"]);
  assert.deepStrictEqual(Array.from(s.visibilitySupportEntries(), e => e.inst.instanceIdentity), ["id-r"]);
  assert.ok(root.template.includes("data-support-public-risks"));
  assert.ok(root.template.includes("visibilityWritablePublicRisks"));
}}

// P2：loadVisibility 更新 outletEnabled 后再刷新详情地址（列表与详情一致）
async function testOutletDetailSync() {{
  const s = Object.assign(root.data(), root.methods);
  const row = {{
    id: "showcase", name: "展示站", status: "running",
    visibilityPrivateScopes: [], visibilityPrivateUrls: {{}}, localhostUrl: "",
  }};
  s.instances = [row];
  s.addressMode = "public";
  s.visibility.outletEnabled = false;
  s._detailData = {{ instance: row, manifest: {{}} }};
  nextSnap = {{
    ok: true, model: "visibility-v1", workspaceRevision: 2,
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ private: [] }},
    outlet: {{ enabled: true }},
    gateway: {{ restricted: false }},
    instances: {{
      showcase: {{
        instanceId: "showcase", instanceIdentity: "id-s", managed: true, orphan: false,
        writable: true, identityState: "active", status: "effective",
        possiblyPublic: false, reason: "",
        authorized: {{ private: [], public: {{ mode: "direct", listenHost: "203.0.113.1", listenPort: 8080 }} }},
        recommendedUrls: [{{ kind: "public-direct", url: "http://203.0.113.1:8080/" }}],
      }},
    }},
  }};
  await s.loadVisibility();
  assert.equal(s.visibility.outletEnabled, true);
  const rowState = s.visibilityRowOptions("showcase", row).address.public;
  assert.equal(rowState.state, "ready");
  assert.ok(s.drawer.body.includes('href="http://203.0.113.1:8080/"'), s.drawer.body);
  assert.ok(!s.drawer.body.includes("出口已停用"), s.drawer.body);
}}

// P2：旧工作区在 stale / apiVersionError / apiContractError 时不得回退旧模型主机名替换或显示旧版只读
{{
  const s = Object.assign(root.data(), root.methods);
  const legacyRow = {{
    id: "old", name: "旧站", status: "running",
    lanUrl: "http://192.168.1.10:18000/", routeUrl: "http://192.168.1.10:18000/old/",
    localhostUrl: "http://127.0.0.1:18000/",
  }};
  s.instances = [legacyRow];
  s.visibility.snapshot = {{ ok: true, model: "legacy", instances: {{}} }};
  // 正常有效时走 legacy
  assert.equal(s.visibilityAddressFor(legacyRow, "tailscale").state, "legacy");
  assert.equal(s.visibilityRowBadges(legacyRow, null)[0].label, "旧版只读");
  for (const flag of ["stale", "apiVersionError", "apiContractError"]) {{
    s.visibility.stale = flag === "stale";
    s.visibility.apiVersionError = flag === "apiVersionError" ? "版本不兼容" : "";
    s.visibility.apiContractError = flag === "apiContractError" ? "契约不兼容" : "";
    const addr = s.visibilityAddressFor(legacyRow, "tailscale");
    assert.equal(addr.state, "unknown", flag + " 应返回 unknown");
    const html = LWA.urlHtml(legacyRow, "tailscale", "100.64.0.1", addr);
    assert.ok(!html.includes("100.64.0.1") && !html.includes("href="), flag + ": " + html);
    assert.equal(s.visibilityRowBadges(legacyRow, null)[0].label, "待核实", flag + " 徽章应待核实");
  }}
}}

// P3：tbodyHtml 直接传行对象给 visibilityRowOptions，避免 O(n²) 扫描 this.instances
{{
  const s = Object.assign(root.data(), root.methods);
  const N = 200;
  const rawRows = [];
  const instMap = {{}};
  for (let i = 0; i < N; i++) {{
    const id = "app-" + i;
    rawRows.push({{
      id, name: id, status: "running", kind: "static", runtime: "shared-static",
      servingMode: "shared-static", stack: [], redundant: false,
      visibilityPrivateScopes: ["lan"],
      visibilityPrivateUrls: {{ lan: "http://192.168.1.10:8443/" + id + "/" }},
      localhostUrl: "http://127.0.0.1:" + (18000 + i) + "/",
    }});
    instMap[id] = {{
      instanceId: id, instanceIdentity: "id-" + i, managed: true, orphan: false,
      writable: true, identityState: "active", status: "effective",
      authorized: {{ private: ["lan"], public: null }},
      recommendedUrls: [{{ kind: "private-lan", url: "http://192.168.1.10:8443/" + id + "/" }}],
    }};
  }}
  let reads = 0;
  const tracked = new Proxy(rawRows, {{
    get(target, prop, receiver) {{
      if (typeof prop === "string" && /^\\d+$/.test(prop)) reads++;
      return Reflect.get(target, prop, receiver);
    }},
  }});
  s.instances = tracked;
  s.filteredInstances = rawRows;
  s.compactTable = false;
  s.visibility.snapshot = {{
    ok: true, model: "visibility-v1", gateway: {{ restricted: false }},
    outlet: {{ enabled: false }}, instances: instMap,
  }};
  const html = root.computed.tbodyHtml.call(s);
  assert.equal((html.match(/<tr\\b/g) || []).length, N);
  assert.equal(reads, 0, "tbodyHtml 不应逐行回扫 this.instances，实际索引读取次数=" + reads);
}}

testOutletDetailSync().catch(e => {{console.error(e);process.exitCode=1;}});
""")


def test_open_visibility_risks_clears_instance_drafts_and_invalidates_inflight_preview() -> None:
    """BUG-1542：实例弹窗内跳转「风险与恢复」须清理原实例草稿/预览并作废在途预览请求。"""
    _run(f"""
const assert = require("node:assert/strict");
const context = {{window: {{}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const LWA = context.window.LWA;
let root;
let resolvePublicPreview, resolveRevokePreview, resolvePrivatePreview;
const reply = data => ({{
  ok: true,
  status: 200,
  headers: {{ get: k => k.toLowerCase().indexOf("api-version") >= 0 ? "1" : null }},
  json: async () => data,
}});
LWA.createManagerApp({{createApp: r => {{root = r; return {{}};}}}}, {{
  fetch: async path => {{
    if (path.endsWith("/preview")) {{
      if (resolvePublicPreview === "pending") {{
        return new Promise(r => {{ resolvePublicPreview = r; }});
      }}
      if (resolvePrivatePreview === "pending") {{
        return new Promise(r => {{ resolvePrivatePreview = r; }});
      }}
    }}
    if (path.endsWith("/revoke")) {{
      return new Promise(r => {{ resolveRevokePreview = r; }});
    }}
    return reply({{ok: true}});
  }},
}});
const s = Object.assign(root.data(), root.methods);
s.$refs = {{}};
s.$nextTick = fn => fn();
const snap = {{
  ok: true, model: "visibility-v1", workspaceRevision: 1,
  management: {{ scope: "local", networks: [] }},
  applicationDefault: {{ private: ["lan"] }},
  outlet: {{ enabled: true }},
  gateway: {{ restricted: false }},
  instances: {{
    demo: {{
      instanceId: "demo", instanceIdentity: "id-demo", managed: true, orphan: false,
      writable: true, identityState: "active", status: "residual_public",
      possiblyPublic: true, reason: "旧监听残留",
      authorized: {{ private: ["lan"], public: null }},
      lanNetworks: ["192.168.1.0/24"],
      recommendedUrls: [],
    }},
  }},
}};
s.instances = [{{ id: "demo", visibilityPrivateScopes: ["lan"], visibilityPrivateUrls: {{}} }}];
s.visibility.snapshot = snap;
s.visibility.outletEnabled = true;

async function run() {{
  // 1. 公网弹窗：已有预览 + 表单草稿 + 在途预览/撤回预览，跳转「风险与恢复」后必须全部清理并作废在途请求
  s.openVisibilityDialog("public", "demo");
  s.visibility.instanceMode.demo = "direct";
  s.visibility.instanceHost.demo = "203.0.113.10";
  s.visibility.instancePort.demo = 41000;
  s.visibility.instanceAddressFamily.demo = "ipv4";
  s.visibility.instancePreview.demo = {{ confirmationDigest: "DIGEST-OLD", changed: true, mode: "direct" }};
  s.visibility.preflight.demo = {{ allPassed: true, checks: [] }};
  s.visibility.revokePreview.demo = {{ confirmationDigest: "REVOKE-OLD", changed: false }};
  s.visibility.instanceError.demo = "旧报错";
  const seqPubBefore = (s.visibility.readSeq && s.visibility.readSeq["public:demo"]) || 0;
  const seqPreBefore = (s.visibility.readSeq && s.visibility.readSeq["preflight:demo"]) || 0;
  const seqRevBefore = (s.visibility.readSeq && s.visibility.readSeq["revoke:demo"]) || 0;

  // 发起在途公网预览与撤回预览，跳转后再让它们返回
  resolvePublicPreview = "pending";
  const inflightPub = s.visibilityPreviewInstance("demo");
  const inflightRev = s.visibilityPreviewRevoke("demo");

  s.openVisibilityRisks();
  assert.equal(s.visibilityDialog.kind, "workspace");
  assert.equal(s.visibility.instancePreview.demo, null);
  assert.equal(s.visibility.preflight.demo, null);
  assert.equal(s.visibility.revokePreview.demo, null);
  assert.equal(s.visibility.instanceError.demo, "");
  assert.equal(s.visibility.instanceMode.demo, "");
  assert.equal(s.visibility.instanceHost.demo, "");
  assert.equal(s.visibility.instancePort.demo, "");
  assert.equal(s.visibility.instanceAddressFamily.demo, "");
  assert.ok((s.visibility.readSeq["public:demo"] || 0) > seqPubBefore);
  assert.ok((s.visibility.readSeq["preflight:demo"] || 0) > seqPreBefore);
  assert.ok((s.visibility.readSeq["revoke:demo"] || 0) > seqRevBefore);

  // 迟到的在途响应不得把旧预览写回状态
  resolvePublicPreview(reply({{ ok: true, confirmation_digest: "DIGEST-LATE", changed: true, mode: "direct" }}));
  resolveRevokePreview(reply({{ ok: true, confirmation_digest: "REVOKE-LATE", changed: true }}));
  await Promise.all([inflightPub, inflightRev]);
  assert.equal(s.visibility.instancePreview.demo, null, "迟到公网预览不得写回");
  assert.equal(s.visibility.revokePreview.demo, null, "迟到撤回预览不得写回");

  // 关闭工作区弹窗再重开公网弹窗：无旧预览、表单保持复位
  s.closeVisibilityDialog();
  s.openVisibilityDialog("public", "demo");
  assert.equal(s.visibility.instancePreview.demo, null);
  assert.equal(s.visibility.instanceMode.demo, "");
  s.closeVisibilityDialog();

  // 2. 私网弹窗：跳转「风险与恢复」同样清理私网草稿/预览并作废在途私网预览
  s.openVisibilityDialog("private", "demo");
  s.visibilityToggleInstancePrivate("demo", "tailscale", true);
  s.visibility.instanceLanNetworks.demo = "10.0.0.0/8";
  s.visibility.instancePrivatePreview.demo = {{ confirmationDigest: "PRIV-OLD", changed: true }};
  s.visibility.instancePrivateError.demo = "私网旧错";
  resolvePublicPreview = null;
  resolvePrivatePreview = "pending";
  const seqPrivBefore = s.visibility.readSeq["private:demo"] || 0;
  const inflightPriv = s.visibilityPreviewInstancePrivate("demo");

  s.openVisibilityRisks();
  assert.equal(s.visibilityDialog.kind, "workspace");
  assert.equal(s.visibility.instancePrivatePreview.demo, null);
  assert.equal(s.visibility.instancePrivateError.demo, "");
  assert.equal(s.visibility.instancePrivate.demo, undefined);
  assert.equal(s.visibility.instanceLanNetworks.demo, "192.168.1.0/24");
  assert.ok((s.visibility.readSeq["private:demo"] || 0) > seqPrivBefore);

  resolvePrivatePreview(reply({{ ok: true, confirmation_digest: "PRIV-LATE", changed: true }}));
  await inflightPriv;
  assert.equal(s.visibility.instancePrivatePreview.demo, null, "迟到私网预览不得写回");
}}
run().catch(e => {{console.error(e);process.exitCode=1;}});
""")


def test_token_dialog_has_top_right_close_button_and_esc_dismiss() -> None:
    """token 输入弹窗右上角提供关闭按钮且支持 Esc 关闭，关闭后放弃输入并复位状态。"""
    app_js = APP_JS.read_text(encoding="utf-8")
    style_css = STYLE_CSS.read_text(encoding="utf-8")
    assert '<div class="modal-header token-header">' in app_js
    assert 'class="btn btn-ghost token-close-btn"' in app_js
    assert '@click="closeTokenDialog"' in app_js
    assert 'aria-label="关闭 token 输入"' in app_js
    assert ".token-header" in style_css
    assert ".token-close-btn" in style_css
    _run(f"""
const assert = require("node:assert");
const ctx = {{ window: {{}}, console, URL, setTimeout, clearTimeout, setInterval, clearInterval }};
ctx.window = ctx;
vm.runInNewContext({_load_helpers_body()}, ctx);
let root = null;
const vue = {{ createApp(r) {{ root = r; return {{ mount() {{ return r; }} }}; }} }};
const doc = {{ addEventListener() {{}}, removeEventListener() {{}}, getElementById() {{ return null; }}, hidden: false }};
vm.runInNewContext({_load_app_body()}, ctx);
ctx.LWA.createManagerApp(vue, {{ document: doc, location: {{ hostname: "127.0.0.1", search: "" }} }});
const state = Object.assign({{}}, root.data(), root.methods);
state.needToken = true;
state.tokenVisible = true;
state.tokenInput = "draft-secret";
state.closeTokenDialog();
assert.strictEqual(state.needToken, false);
assert.strictEqual(state.tokenVisible, false);
assert.strictEqual(state.tokenInput, "");

state.needToken = true;
state.tokenInput = "draft-2";
state.onKeydown({{ key: "Escape" }});
assert.strictEqual(state.needToken, false);
assert.strictEqual(state.tokenInput, "");
""")


def test_token_submit_restores_visibility_dialog_draft_and_reruns_preview() -> None:
    """输入正确 token 后恢复之前的可见范围弹窗与勾选草稿，并自动续跑只读预览；错 token 不丢上下文；点关闭彻底放弃；写操作只恢复不静默提交。"""
    _run(f"""
const assert = require("node:assert/strict");
const ctx = {{ window: {{}}, console, URL, setTimeout: fn => fn(), clearTimeout: () => {{}}, setInterval: () => 0, clearInterval: () => {{}} }};
ctx.window = ctx;
vm.runInNewContext({_load_helpers_body()}, ctx);
vm.runInNewContext({_load_app_body()}, ctx);
let root = null;
const vue = {{ createApp(r) {{ root = r; return {{ mount() {{ return r; }} }}; }} }};
const doc = {{ addEventListener() {{}}, removeEventListener() {{}}, getElementById() {{ return null; }}, hidden: false }};
const store = {{}};
const storage = {{
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => {{ store[k] = String(v); }},
  removeItem: k => {{ delete store[k]; }},
}};
const previewCalls = [];
const applyCalls = [];
const demoInst = {{
  instanceId: "demo",
  instanceIdentity: "id-demo",
  managed: true,
  identityState: "active",
  status: "not_published",
  authorized: {{ private: ["lan"], httpShareScopes: [], public: null }},
  recommendedUrls: [{{ kind: "private-lan", url: "https://10.0.0.2:17843/demo/", protocol: "https", scope: "lan" }}],
  httpShare: {{ status: "disabled", authorizedScopes: [], entries: [] }},
  policyRevision: 1,
}};
const snapPayload = {{
  ok: true,
  model: "visibility-v1",
  workspaceRevision: 1,
  gateway: {{ expected: "caddy", allowed: "caddy", actual: "caddy", running: true, restricted: false, blocked: false }},
  httpShare: {{ status: "disabled", available: true, sharePort: 17880, internalHttpsEnabled: true, reasons: [] }},
  management: {{ scope: "local", networks: [] }},
  managementTransport: {{ tlsMode: "internal" }},
  applicationDefault: {{ private: [] }},
  outlet: {{ enabled: false, dependencies: [] }},
  instances: {{ demo: demoInst }},
}};
const reply = (data, status = 200) => ({{
  ok: status >= 200 && status < 300,
  status,
  statusText: status === 403 ? "Forbidden" : (status === 401 ? "Unauthorized" : "OK"),
  headers: {{ get: k => k.toLowerCase().includes("api-version") ? "1" : null }},
  json: async () => data,
}});
const fetchStub = async (path, opts) => {{
  const auth = opts && opts.headers && opts.headers.Authorization;
  if (path === "/api/visibility/instances/demo/apply") {{
    applyCalls.push({{ auth: auth || null, body: JSON.parse(opts.body) }});
  }}
  if (auth && auth !== "Bearer valid-token") {{
    return reply({{ error: {{ code: "unauthorized", message: "invalid token" }} }}, 401);
  }}
  if (path === "/api/visibility/instances/demo/preview") {{
    previewCalls.push({{ auth: !!auth, body: JSON.parse(opts.body) }});
    if (!auth) return reply({{ error: {{ code: "csrf_forbidden", message: "need token" }} }}, 403);
    return reply({{
      ok: true,
      preview: {{
        changed: true,
        blocked: false,
        blockedReasons: [],
        added: [{{ kind: "http_share", scope: "lan", routes: [{{ scope: "lan", listen_host: "10.0.0.2", listen_port: 17880 }}] }}],
        removed: [],
        confirmationDigest: "DIGEST-HTTP-SHARE",
        requiresConfirmation: true,
      }},
    }});
  }}
  if (path === "/api/visibility/instances/demo/apply") {{
    if (!auth) return reply({{ error: {{ code: "csrf_forbidden", message: "need token" }} }}, 403);
    return reply({{ ok: true }});
  }}
  if (path === "/api/visibility") return reply(snapPayload);
  if (path === "/api/instances") return reply({{ instances: [] }});
  if (path === "/api/health") return reply({{ ok: true, version: "V0.11.6", apiVersion: "1" }});
  return reply({{}});
}};
ctx.LWA.createManagerApp(vue, {{
  document: doc,
  location: {{ hostname: "127.0.0.1", search: "" }},
  sessionStorage: storage,
  fetch: fetchStub,
}});
const s = Object.assign({{}}, root.data(), root.methods, {{
  $nextTick: fn => fn && fn(),
  $refs: {{ visibilityPanel: {{ open: false, showModal() {{ this.open = true; }}, close() {{ this.open = false; }} }} }},
}});
s.visibility.snapshot = snapPayload;
s.visibility.instanceMap = {{ demo: demoInst }};
async function main() {{
  // 场景 1：勾选 HTTP 分享触发 403 -> 先输错 token -> 不丢上下文 -> 再输正确 token -> 回到私网弹窗、保持勾选并自动完成预览
  s.openVisibilityDialog("private", "demo");
  await s.visibilityToggleInstanceHttpShare("demo", "lan", true);
  assert.equal(s.needToken, true);
  root.watch.needToken.call(s, true);
  assert.equal(s.visibilityDialog, null, "弹 token 时先收起原生 dialog 避免顶层遮挡");
  assert.ok(s._pendingTokenResume && s._pendingTokenResume.action.type === "preview-private");

  s.tokenInput = "wrong-token";
  await s.submitToken();
  assert.equal(s.needToken, true, "错误 token 不得关闭弹窗");
  assert.equal(store["lwa-token"], undefined, "错误 token 须立即清出 sessionStorage");
  assert.ok(s._pendingTokenResume, "输错 token 不得丢失待恢复上下文");

  s.tokenInput = "valid-token";
  await s.submitToken();
  assert.equal(s.needToken, false);
  assert.equal(s.visibilityDialog.kind, "private");
  assert.equal(s.visibilityDialog.id, "demo");
  assert.equal(s.hasVisibilityHttpShare("demo", "lan"), true, "勾选状态必须恢复");
  assert.equal(s.visibility.instancePrivatePreview.demo.confirmationDigest, "DIGEST-HTTP-SHARE");
  assert.equal(previewCalls.length, 2);
  assert.equal(previewCalls[1].auth, true);
  assert.deepEqual(previewCalls[1].body.httpShareScopes, ["lan"]);

  // 场景 2：写操作（确认应用）遇 401 -> 弹 token 框 -> 输正确 token -> 只恢复弹窗与勾选，绝不静默执行 apply
  store["lwa-token"] = "expired-token";
  await s.visibilityApplyInstancePrivate("demo");
  assert.equal(s.needToken, true);
  root.watch.needToken.call(s, true);
  assert.ok(s._pendingTokenResume && s._pendingTokenResume.action === null);
  s.tokenInput = "valid-token";
  await s.submitToken();
  assert.equal(s.needToken, false);
  assert.equal(s.visibilityDialog.kind, "private");
  assert.equal(s.visibilityDialog.id, "demo");
  assert.equal(s.hasVisibilityHttpShare("demo", "lan"), true, "写操作被拦后也应保留用户勾选草稿");
  assert.equal(applyCalls.length, 1, "只应有被 401 拒绝的那 1 次，token 验证后绝不可自动提交写操作");

  // 场景 3：再次触发需要 token 后点关闭按钮 -> 彻底放弃，不恢复也不续跑
  delete store["lwa-token"];
  await s.visibilityToggleInstanceHttpShare("demo", "lan", false);
  assert.equal(s.needToken, true);
  root.watch.needToken.call(s, true);
  assert.ok(s._pendingTokenResume);
  s.closeTokenDialog();
  assert.equal(s.needToken, false);
  assert.equal(s._pendingTokenResume, null);
  assert.equal(s.visibilityDialog, null);
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_submit_path_alias_auto_triggers_rebuild_when_recommended() -> None:
    """开启别名跟随的实例修改路径别名后（rebuildRecommended=true），管理页应自动触发重建避免白屏。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext(fs.readFileSync({str(HELPERS_JS)!r}, "utf8"), context);
vm.runInNewContext(fs.readFileSync({str(APP_JS)!r}, "utf8"), context);
async function main() {{
  const calls = [];
  const toasts = [];
  let root;
  context.window.LWA.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    fetch: (url, opts) => {{
      calls.push({{ url, method: (opts && opts.method) || "GET", body: opts && opts.body }});
      if (url.includes("/path-alias")) {{
        const parsed = JSON.parse(opts.body);
        const rec = parsed.alias !== "plain-static";
        return Promise.resolve({{
          ok: true,
          status: 200,
          json: () => Promise.resolve({{
            alias: parsed.alias,
            aliasEntryEnabled: true,
            rebuildRecommended: rec,
            instance: {{ id: "m5", runtime: "docker-compose", revision: 47,
              status: parsed.alias === "stopped" ? "stopped" : "running",
              desiredState: parsed.alias === null ? "stopped" : "running" }},
          }}),
        }});
      }}
      if (url.includes("/rebuild")) {{
        return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ ok: true }}) }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{}}) }});
    }},
    now: () => 1000,
  }});
  const s = root.data();
  Object.assign(s, root.methods);
  s.toast = (msg, kind) => toasts.push({{ msg, kind }});
  s.refresh = () => {{}};

  // 场景 1：rebuildRecommended=true → 自动携带最新 revision 触发 POST /rebuild
  s.pathAlias = {{ open: true, instanceId: "m5", value: "translation-workbench", skipCompatCheck: true, error: "" }};
  s.savePathAlias();
  await new Promise(r => setTimeout(r, 20));
  assert.equal(s.pathAlias.open, false);
  assert.equal(calls.length, 2);
  assert.equal(calls[0].method, "PATCH");
  assert.equal(calls[1].method, "POST");
  assert.equal(
    calls[1].url,
    "/api/instances/m5/rebuild?expectedRevision=47&expectedDesiredState=running"
  );
  assert.ok(toasts.some(t => t.msg.includes("自动重建")), JSON.stringify(toasts));
  assert.ok(toasts.some(t => t.msg.includes("重建完成")), JSON.stringify(toasts));

  // 已停止或期望停止时，改名、清空都不得通过重建启动实例。
  for (const alias of ["stopped", null]) {{
    calls.length = 0;
    s.submitPathAlias(alias);
    await new Promise(r => setTimeout(r, 20));
    assert.deepEqual(calls.map(c => c.method), ["PATCH"]);
    assert.ok(toasts.at(-1).msg.includes("手动重建"));
  }}

  // 场景 2：rebuildRecommended=false → 不触发重建
  calls.length = 0;
  s.pathAlias = {{ open: true, instanceId: "m5", value: "plain-static", skipCompatCheck: false, error: "" }};
  s.savePathAlias();
  await new Promise(r => setTimeout(r, 20));
  assert.equal(calls.length, 1);
  assert.equal(calls[0].method, "PATCH");
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_pending_row_blocks_duplicate_and_clears_on_success_or_failure() -> None:
    _run(f"""
const assert = require("node:assert");
const context = {{window: {{__LWA_TEST_HOOKS__: {{}}}}, console, URL}};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const L = context.window.LWA;
""" + """
async function main() {
  let root, complete, poll, writes=0, reads=0;
  const row = {id:"demo",status:"running",runtime:"shared-static",sourceKind:"folder"};
  L.createManagerApp({createApp: r => {root=r;return {};}}, {
    document:null,
    setInterval:(fn,ms)=>{assert.equal(ms,1500);poll=fn;return 42;},
    clearInterval:()=>{poll=null;},
    fetch:(url, opts)=>{
      if(opts.method==="POST"){writes++;return new Promise(resolve=>{complete=resolve;});}
      reads++;return Promise.resolve({ok:true,status:200,json:async()=>({instances:[row]})});
    }
  });
  const state=Object.assign(root.data(),root.methods,{instances:[row],toast(){},refresh(){}});
  const expectedOpBadge = {
    restart: ["restarting", "重启中"],
    rebuild: ["rebuilding", "重建中"],
    stop: ["stopping", "停止中"],
    start: ["starting", "启动中"],
    "update-from-dir": ["updating", "更新中"],
    "update-from-git": ["updating", "更新中"],
  };
  for(const op of ["restart","rebuild","stop","start","update-from-dir","update-from-git"]){
    const run=()=>op==="update-from-dir"?state.doUpdateFromDir("demo"):
      op==="update-from-git"?state.doUpdateFromGit("demo"):state.doOperation("demo",op);
    const before=writes, running=run();
    run();
    assert.equal(writes,before+1);
    assert.equal(state.pendingOperations.demo,op);
    const html=L.rowHtml({...row,pendingOperation:op},{},"lan",null);
    const statusTd = html.split('<td class="cell-status">')[1].split("</td>")[0];
    assert.equal((statusTd.match(/class="badge /g) || []).length, 1, statusTd);
    assert.ok(statusTd.includes("badge-" + expectedOpBadge[op][0]), statusTd);
    assert.ok(statusTd.includes(">" + expectedOpBadge[op][1] + "<"), statusTd);
    assert.ok(!statusTd.includes(">运行中<"), statusTd);
    assert.match(html,/data-op="rebuild"[^>]+disabled/);
    poll();
    complete({ok:op!=="stop",status:op==="stop"?500:200,json:async()=>({})});
    await running;
    assert.equal(state.pendingOperations.demo,undefined);
    assert.equal(poll,null);
  }
  assert.ok(reads);
  for(const status of ["building","running"]) {
    const html=L.rowHtml({...row,lastOperation:{kind:"rebuild",status}},{},"lan",null);
    const statusTd = html.split('<td class="cell-status">')[1].split("</td>")[0];
    assert.equal((statusTd.match(/class="badge /g) || []).length, 1, statusTd);
    assert.ok(statusTd.includes("badge-rebuilding") && statusTd.includes(">重建中<"), statusTd);
    assert.ok(!statusTd.includes(">运行中<"), statusTd);
    assert.ok(statusTd.includes("旧服务仍在运行"), statusTd);
    assert.match(html,/data-op="restart"[^>]+disabled/);
    if(status==="building") {
      assert.match(html,/data-op="cancel-build"/);
    } else {
      assert.doesNotMatch(html,/data-op="cancel-build"/);
    }
  }
  const lost=L.rowHtml({...row,sourceDirAvailable:false},{},"lan",null);
  assert.match(lost,/data-op="update-from-dir"[^>]+disabled/);
  assert.match(lost,/源目录失联/);
  assert.doesNotMatch(lost,/data-op="rebuild"[^>]+disabled/);
}
main().catch(e=>{console.error(e);process.exitCode=1;});
""")


def test_bug1671_submit_path_alias_serializes_with_pending_ops_and_never_misreports_rebuild() -> None:
    """BUG-1671：保存别名须与行级操作串行化；在途阻塞时不得静默吞重建或误报正在重建。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext(fs.readFileSync({str(HELPERS_JS)!r}, "utf8"), context);
vm.runInNewContext(fs.readFileSync({str(APP_JS)!r}, "utf8"), context);
async function main() {{
  const calls = [];
  const toasts = [];
  let root, releasePatch, raceHook = null;
  context.window.LWA.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    fetch: (url, opts) => {{
      calls.push({{ url, method: (opts && opts.method) || "GET" }});
      if (url.includes("/path-alias")) {{
        return new Promise(resolve => {{
          releasePatch = () => {{
            resolve({{
              ok: true,
              status: 200,
              json: () => {{
                if (raceHook) raceHook();
                return Promise.resolve({{
                  alias: "new-slug",
                  aliasEntryEnabled: true,
                  rebuildRecommended: true,
                  instance: {{ id: "m5", runtime: "docker-compose", revision: 9, status: "running", desiredState: "running" }},
                }});
              }},
            }});
          }};
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: () => Promise.resolve({{ ok: true }}) }});
    }},
  }});
  const s = root.data();
  Object.assign(s, root.methods);
  s.toast = (msg, kind) => toasts.push({{ msg, kind }});
  s.refresh = () => {{}};

  // 1) 已有本地在途操作：禁止发 PATCH，保留弹窗报错，绝不误报正在自动重建
  s.pendingOperations.m5 = "restart";
  s.pathAlias = {{ open: true, instanceId: "m5", value: "new-slug", skipCompatCheck: false, error: "" }};
  s.savePathAlias();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(calls.length, 0);
  assert.equal(s.pathAlias.open, true);
  assert.match(s.pathAlias.error, /正在进行/);
  assert.equal(toasts.length, 0);
  delete s.pendingOperations.m5;

  // 2) 后端回报在途操作（跨标签页/刷新后）：同样禁止发 PATCH
  s.instances = [{{ id: "m5", status: "running", lastOperation: {{ kind: "rebuild", status: "building" }} }}];
  s.pathAlias = {{ open: true, instanceId: "m5", value: "new-slug", skipCompatCheck: false, error: "" }};
  s.savePathAlias();
  await new Promise(r => setTimeout(r, 10));
  assert.equal(calls.length, 0);
  assert.match(s.pathAlias.error, /正在进行/);
  s.instances = [{{ id: "m5", status: "running" }}];

  // 3) PATCH 在途期间占住 pendingOperations["m5"]="path-alias"，阻止并发 restart/重复提交
  s.pathAlias = {{ open: true, instanceId: "m5", value: "new-slug", skipCompatCheck: false, error: "" }};
  const p = s.submitPathAlias("new-slug");
  assert.equal(s.pendingOperations.m5, "path-alias");
  s.doOperation("m5", "restart");
  assert.equal(calls.length, 1); // 只有 PATCH，restart 被挡住
  releasePatch();
  await p;
  await new Promise(r => setTimeout(r, 20));
  assert.deepEqual(calls.map(c => c.method), ["PATCH", "POST"]);
  assert.equal(s.pendingOperations.m5, undefined);

  // 4) 若 PATCH 返回后、触发重建前瞬间被其他操作抢占：发 warn 提示手动重建，绝不误报「正在按新别名自动重建」
  calls.length = 0;
  toasts.length = 0;
  s.pathAlias = {{ open: true, instanceId: "m5", value: "new-slug", skipCompatCheck: false, error: "" }};
  const origRefresh = s.refresh;
  const p2 = s.submitPathAlias("new-slug");
  // 模拟 PATCH finally 清掉 path-alias 后、then 触发 rebuild 前另一操作抢占
  raceHook = () => {{ Promise.resolve().then(() => {{ s.pendingOperations.m5 = "restart"; }}); }};
  releasePatch();
  await p2;
  await new Promise(r => setTimeout(r, 20));
  assert.deepEqual(calls.map(c => c.method), ["PATCH"]);
  assert.ok(!toasts.some(t => t.msg.includes("正在按新别名自动重建")), JSON.stringify(toasts));
  assert.ok(toasts.some(t => t.kind === "warn" && t.msg.includes("未能自动重建")), JSON.stringify(toasts));
  s.refresh = origRefresh;
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_single_unified_status_and_filter_consistency() -> None:
    """单一状态模型：任意时刻仅渲染一个核心状态徽标，筛选与详情抽屉口径一致。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const L = context.window.LWA;
let root;
L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
  document: null,
  fetch: () => Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }}),
}});
const renderDetail = context.window.__LWA_TEST_HOOKS__.renderDetailHtml;

const cases = [
  [{{ id: "a", status: "running" }}, "running", "运行中"],
  [{{ id: "b", status: "running", verificationOverall: "degraded" }}, "degraded", "降级运行"],
  [{{ id: "c", status: "running", lastOperation: {{ kind: "rebuild", status: "building" }} }}, "rebuilding", "重建中"],
  [{{ id: "d", status: "running", lastOperation: {{ kind: "rebuild", status: "queued" }} }}, "queued", "排队中"],
  [{{ id: "e", status: "running", pendingOperation: "stop" }}, "stopping", "停止中"],
  [{{ id: "f", status: "stopped", pendingOperation: "start" }}, "starting", "启动中"],
  [{{ id: "g", status: "running", pendingOperation: "restart" }}, "restarting", "重启中"],
  [{{ id: "h", status: "running", pendingOperation: "update-from-git" }}, "updating", "更新中"],
  [{{ id: "i", status: "cancelling", lastOperation: {{ kind: "rebuild", status: "building" }} }}, "cancelling", "取消中"],
  [{{ id: "j", status: "running", lastOperation: {{ kind: "rebuild", status: "failed", error: "npm err" }} }}, "running", "运行中"],
];
for (const [inst, expectedCode, expectedLabel] of cases) {{
  assert.strictEqual(L.resolveInstanceStatus(inst), expectedCode);
  const html = L.rowHtml(inst, {{}}, "lan", null);
  const statusTd = html.split('<td class="cell-status">')[1].split("</td>")[0];
  assert.strictEqual((statusTd.match(/class="badge /g) || []).length, 1, statusTd);
  assert.ok(statusTd.includes("badge-" + expectedCode.replace(/_/g, "-")), statusTd);
  assert.ok(statusTd.includes(">" + expectedLabel + "<"), statusTd);
  // 详情抽屉同样展示中文统一状态
  const detail = renderDetail({{ instance: inst, manifest: {{}} }}, "lan", null);
  assert.ok(detail.includes("<dt>状态</dt><dd>" + expectedLabel + "</dd>"), detail);
}}

// 批量删除冗余弹窗同样走统一状态解析（含本地 pendingOperations 与后端 lastOperation）
assert.ok(root.template.includes("statusLabel(resolveInstanceStatus(i))"), "批量删除弹窗须使用统一状态解析");
assert.ok(!root.template.includes("statusLabel(i.status)"), "批量删除弹窗不得直接使用原始 i.status");
const vmState = Object.assign(root.data(), root.methods, {{
  instances: [
    {{ id: "r1", status: "running", redundant: true, lastOperation: {{ kind: "rebuild", status: "building" }} }},
    {{ id: "r2", status: "running", redundant: true }},
  ],
  pendingOperations: {{ r2: "stop" }},
}});
const redundantList = root.computed.redundantInstances.call(vmState);
assert.strictEqual(vmState.statusLabel(vmState.resolveInstanceStatus(redundantList[0])), "重建中");
assert.strictEqual(vmState.statusLabel(vmState.resolveInstanceStatus(redundantList[1])), "停止中");
assert.deepStrictEqual(
  root.computed.filteredInstances.call(Object.assign({{}}, vmState, {{ filters: {{ status: "stopping" }} }})).map(r => r.id),
  ["r2"]
);

// 筛选按统一单一状态匹配
const rows = cases.map(c => c[0]);
assert.deepStrictEqual(L.applyFilters(rows, {{ status: "rebuilding" }}).map(r => r.id), ["c"]);
assert.deepStrictEqual(L.applyFilters(rows, {{ status: "degraded" }}).map(r => r.id), ["b"]);
assert.deepStrictEqual(L.applyFilters(rows, {{ status: "stopping" }}).map(r => r.id), ["e"]);
assert.deepStrictEqual(L.applyFilters(rows, {{ status: "running" }}).map(r => r.id), ["a", "j"]);

// 状态下拉选项包含完整统一状态集
for (const st of ["running", "degraded", "stopped", "pending", "queued", "starting", "stopping", "restarting", "building", "rebuilding", "updating", "verifying", "cancelling", "cancelled", "failed", "gateway_down", "config_invalid"]) {{
  assert.ok(root.template.includes('value="' + st + '"'), "missing filter option " + st);
}}
// 降级运行中的实例执行操作时，悬停提示同样说明旧服务仍在运行。
assert.ok(L.statusBadgeTitle({{ status: "degraded", verificationOverall: "degraded", pendingOperation: "stop" }}).includes("旧服务仍在运行"));
// 批量删除冗余弹窗也使用统一状态解析，不再直接显示原始 status。
assert.ok(root.template.includes("statusLabel(resolveInstanceStatus(i))"));
""")


def test_single_instance_stop_isolates_visibility_and_retries_transient_gateway_reload() -> None:
    """点击单个实例停止：不置 refreshingDrafts 闪全表；网关重载导致 /api/visibility 瞬时失败自动重试，不误弹 stale Banner；持续失败仍 fail-closed。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const L = context.window.LWA;

function makeSnap() {{
  return {{
    ok: true,
    model: "visibility-v1",
    workspaceRevision: 1,
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ private: ["lan"] }},
    gateway: {{ restricted: false, blocked: false, state: "running" }},
    outlet: {{ enabled: false, dependencies: [] }},
    instances: {{
      a: {{
        instanceId: "a", instanceIdentity: "id-a", managed: true, orphan: false, writable: true,
        identityState: "active", status: "effective", statusLabel: "已生效",
        authorized: {{ private: ["lan"], public: null }},
        recommendedUrls: [{{ scope: "lan", protocol: "https", url: "https://10.0.0.1:17843/a/" }}],
        addressWarnings: [],
      }},
      b: {{
        instanceId: "b", instanceIdentity: "id-b", managed: true, orphan: false, writable: true,
        identityState: "active", status: "effective", statusLabel: "已生效",
        authorized: {{ private: ["lan"], public: null }},
        recommendedUrls: [{{ scope: "lan", protocol: "https", url: "https://10.0.0.1:17843/b/" }}],
        addressWarnings: [],
      }},
    }},
  }};
}}

async function main() {{
  let root, visCalls = 0, visFailCount = 1, timers = [];
  const rows = [
    {{ id: "a", name: "App A", status: "running", runtime: "shared-static", visibilityPrivateScopes: ["lan"] }},
    {{ id: "b", name: "App B", status: "running", runtime: "shared-static", visibilityPrivateScopes: ["lan"] }},
  ];
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setInterval: (fn) => {{ timers.push(fn); return timers.length; }},
    clearInterval: () => {{}},
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    fetch: (url, opts) => {{
      if (url === "/api/visibility") {{
        visCalls += 1;
        if (visCalls <= visFailCount) {{
          return Promise.reject(new TypeError("Failed to fetch (caddy reload)"));
        }}
        return Promise.resolve({{
          ok: true, status: 200,
          headers: {{ get: () => "1" }},
          json: async () => makeSnap(),
        }});
      }}
      if (url.includes("/stop")) {{
        return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true }}) }});
      }}
      if (url === "/api/instances") {{
        return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ instances: rows }}) }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true, instances: {{}} }}) }});
    }},
  }});
  const s = Object.assign(root.data(), root.methods);
  s.instances = rows;
  s.toast = () => {{}};
  s.loadNetworkContext = () => {{}};
  s.visibility.snapshot = makeSnap();
  s.visibility.stale = false;

  // 1) 点击停止实例 a：refresh 使用 poll+retryTransient，不置 refreshingDrafts，不让实例 b 变待核实；
  //    且 /api/visibility 第 1 次断连在重试后恢复，不置 stale、不弹 Banner。
  const stopP = s.doOperation("a", "stop");
  await stopP;
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(visCalls, 2, "应自动重试 1 次瞬时失败");
  assert.strictEqual(s.visibility.stale, false, "瞬时重试成功后不得置 stale");
  assert.strictEqual(s.visibility.refreshingDrafts, false);
  assert.strictEqual(s.visibilityBlockMessage(), "");
  const badgesB = s.visibilityRowBadges(rows[1], s.visibility.snapshot.instances.b);
  assert.ok(badgesB.some(b => b.label === "LAN"), JSON.stringify(badgesB));
  assert.ok(!badgesB.some(b => b.label === "待核实"), JSON.stringify(badgesB));

  // 2) 若后端确实持续不可用（3 次全部 502），仍严格 fail-closed 标记 stale=true
  visCalls = 0;
  visFailCount = 99;
  await s.loadVisibility({{ poll: true, retryTransient: true }});
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(visCalls, 3, "最多重试 2 次（共 3 次尝试）");
  assert.strictEqual(s.visibility.stale, true, "持续失败必须 fail-closed 置 stale");
  assert.ok(s.visibilityBlockMessage().includes("可见范围状态已过期或加载失败"));

  // 3) 401/契约错误不得无意义重试，立即进入 fail-closed
  visCalls = 0;
  s.visibility.stale = false;
  s.visibility.loadSeq = 0;
  // 契约错误由 data.ok=false 触发（不重试）
  visFailCount = 0;
  let contractCalls = 0;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        contractCalls += 1;
        return Promise.resolve({{
          ok: true, status: 200,
          headers: {{ get: () => "1" }},
          json: async () => ({{ ok: false, error: {{ message: "bad" }} }}),
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
    }},
  }});
  const s2 = Object.assign(root.data(), root.methods);
  s2.toast = () => {{}};
  await s2.loadVisibility({{ poll: true, retryTransient: true }});
  assert.strictEqual(contractCalls, 1, "契约错误不得重试");
  assert.strictEqual(s2.visibility.stale, true);

  // 4) 在途无重试的全量 loadVisibility() 尚未结束时，单实例操作后触发带 retryTransient 的 poll：
  //    须为当前在途请求升级重试策略，首次网络断连后自动重试成功、不置 stale。
  let upgradeCalls = 0, releaseFirstVis = null;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        upgradeCalls += 1;
        if (upgradeCalls === 1) {{
          return new Promise((_, reject) => {{ releaseFirstVis = reject; }});
        }}
        return Promise.resolve({{
          ok: true, status: 200,
          headers: {{ get: () => "1" }},
          json: async () => makeSnap(),
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
    }},
  }});
  const s3 = Object.assign(root.data(), root.methods);
  s3.toast = () => {{}};
  s3.visibility.snapshot = makeSnap();
  const manualLoad = s3.loadVisibility();
  const postStopLoad = s3.loadVisibility({{ poll: true, retryTransient: true }});
  releaseFirstVis(new TypeError("Failed to fetch (caddy reload during manual load)"));
  await Promise.all([manualLoad, postStopLoad]);
  assert.strictEqual(upgradeCalls, 2, "在途全量加载应升级为带重试并补发第 2 次请求");
  assert.strictEqual(s3.visibility.stale, false, "升级重试成功后不得置 stale");
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_inactive_http_share_and_alias_reservation_ux() -> None:
    """停服实例 HTTP 分享(inactive)不触发风险红点/横幅；旧别名保留文案去重且勾选即可一键释放。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const L = context.window.LWA;

async function main() {{
  let root;
  const calls = [];
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    fetch: (url, opts) => {{
      calls.push({{ url, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null }});
      return Promise.resolve({{
        ok: true, status: 200,
        headers: {{ get: () => "1" }},
        json: async () => ({{ ok: true, reservation: {{ state: "released" }} }}),
      }});
    }},
  }});
  const renderDetail = context.window.__LWA_TEST_HOOKS__.renderDetailHtml;
  const s = Object.assign(root.data(), root.methods);
  s.toast = () => {{}};
  s.visibilityReloadAll = () => Promise.resolve();
  s.visibilitySupportFail = (msg) => {{ s.visibility.support.error = msg; }};
  s.visibility.snapshot = {{
    ok: true,
    model: "visibility-v1",
    workspaceRevision: 1,
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ private: ["lan"] }},
    gateway: {{ restricted: false, blocked: false, state: "running" }},
    outlet: {{ enabled: false, dependencies: [] }},
    instances: {{
      stopped_app: {{
        instanceId: "stopped_app", instanceIdentity: "id-s", managed: true, orphan: false, writable: true,
        identityState: "active", status: "not_published", statusLabel: "未公开",
        hostPort: {{ port: 18005, status: "missing" }},
        authorized: {{ private: ["lan"], httpShareScopes: ["lan"], public: null }},
        httpShare: {{
          status: "inactive",
          corrupt: false,
          authorizedScopes: ["lan"],
          riskReasons: [],
          entries: [{{ scope: "lan", expected: false, actual: false, verified: false, url: null, risk: null, note: "实例已停止，HTTP 分享入口已暂停" }}],
        }},
        recommendedUrls: [],
        addressWarnings: [],
      }},
    }},
    reservations: [
      {{ key: "0:ipv4::1108-detail", instanceId: "catalog1108", purpose: "alias", kind: "alias", port: 0, alias: "1108-detail", addressFamily: "ipv4", state: "reserved" }},
      {{ key: "41444:ipv4:127.0.0.1:", instanceId: "pub", purpose: "public", kind: "port", port: 41444, listenHost: "127.0.0.1", addressFamily: "ipv4", state: "reserved" }},
    ],
  }};

  // 1) 停服实例的 inactive HTTP 分享不得触发风险摘要、红点或风险区条目
  const summary = root.computed.visibilityRiskSummary.call(s);
  assert.strictEqual(summary.shareRiskCount, 0);
  assert.strictEqual(summary.hasRisk, false);
  assert.strictEqual(root.computed.visibilityHttpShareRisks.call(s).length, 0);
  const info = L.httpShareInfo(s.visibility.snapshot.instances.stopped_app, "lan");
  assert.strictEqual(info.inactive, true);
  assert.strictEqual(info.risk, "");
  assert.strictEqual(info.verified, false);
  const lineHtml = L.httpShareLineHtml(info, "lan");
  assert.ok(lineHtml.includes("实例已停止") && !lineHtml.includes("待核实") && !lineHtml.includes("残留风险"), lineHtml);
  const detailHtml = renderDetail(
    {{ instance: {{ id: "stopped_app", status: "stopped" }}, manifest: {{}} }},
    "lan", null, {{ state: "pending", reason: "unverified" }},
    {{ id: "stopped_app", status: "stopped" }},
    s.visibility.snapshot.instances.stopped_app
  );
  assert.ok(detailHtml.includes("已授权，实例已停止（启动后恢复）"), detailHtml);

  // 2) 旧别名保留模板文案去重、适配别名确认文案
  assert.ok(root.template.includes("旧别名保留 · 别名"));
  assert.ok(root.template.includes("已确认旧别名不再需要保留（释放后允许重新分配）"));
  assert.ok(root.template.includes("释放旧别名"));

  // 3) 旧别名保留：未勾选给出别名专属提示；勾选后即使未填操作人/原因也可一键释放
  const [aliasRow, portRow] = s.visibilityReservationsList();
  calls.length = 0;
  await s.visibilityReleaseReservation(aliasRow);
  assert.strictEqual(calls.length, 0);
  assert.ok(s.visibility.support.error.includes("旧别名"), s.visibility.support.error);
  s.visibilityToggleReleaseConfirmed(aliasRow.key, true);
  await s.visibilityReleaseReservation(aliasRow);
  assert.strictEqual(calls.length, 1);
  assert.strictEqual(calls[0].body.alias, "1108-detail");
  assert.strictEqual(calls[0].body.port, 0);
  assert.strictEqual(calls[0].body.confirmedBy, "manager-ui");

  // 4) 端口保留仍严格要求显式填写操作人/原因
  calls.length = 0;
  s.visibilityToggleReleaseConfirmed(portRow.key, true);
  await s.visibilityReleaseReservation(portRow);
  assert.strictEqual(calls.length, 0);
  assert.ok(s.visibility.support.error.includes("确认人"), s.visibility.support.error);
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_audit_fixes_502_retry_polling_verifying_inline_fail_and_timer_cleanup() -> None:
    """复审补强：502/503/504 重试与 fail-closed、500 不重试、长构建不跳过可见范围轮询、verifying 门控、运行中失败行内可见、卸载清定时器。"""
    _run(f"""
const assert = require("node:assert");
const context = {{ window: {{ __LWA_TEST_HOOKS__: {{}} }}, console, URL }};
vm.runInNewContext({_load_helpers_body()}, context);
vm.runInNewContext({_load_app_body()}, context);
const L = context.window.LWA;

function makeSnap() {{
  return {{
    ok: true,
    model: "visibility-v1",
    workspaceRevision: 1,
    management: {{ scope: "local", networks: [] }},
    applicationDefault: {{ private: ["lan"] }},
    gateway: {{ restricted: false, blocked: false, state: "running" }},
    outlet: {{ enabled: false, dependencies: [] }},
    instances: {{}},
  }};
}}

async function main() {{
  // 1) verifying 纳入过渡态门控；未知操作回退 updating 而非 building
  assert.strictEqual(L.isTransitionalStatus("verifying"), true);
  const verifyingOps = L.opsHtml({{ id: "v1", status: "verifying", runtime: "docker-compose", sourceKind: "folder" }});
  for (const op of ["start", "stop", "restart", "rebuild", "remove", "update-from-dir"]) {{
    assert.match(verifyingOps, new RegExp('data-op="' + op + '"[^>]+disabled'), op);
  }}
  assert.strictEqual(L.resolveInstanceStatus({{ id: "x", status: "running", pendingOperation: "custom-op" }}), "updating");

  // 2) 运行中实例最近一次操作失败：状态列严格仅 1 枚「运行中」徽标，名称列显示行内「上次重建失败」标签
  const failedRowHtml = L.rowHtml({{
    id: "app1", name: "App One", status: "running", runtime: "docker-compose",
    lastOperation: {{ kind: "rebuild", status: "failed", error: "docker build failed" }},
  }}, {{}}, "lan", null);
  const nameTd = failedRowHtml.split('<td class="cell-name">')[1].split("</td>")[0];
  const statusTd = failedRowHtml.split('<td class="cell-status">')[1].split("</td>")[0];
  assert.strictEqual((statusTd.match(/class="badge /g) || []).length, 1, statusTd);
  assert.ok(statusTd.includes(">运行中<"), statusTd);
  assert.ok(nameTd.includes("op-fail-badge") && nameTd.includes("上次重建失败"), nameTd);

  // 3) 真实 HTTP 502 / 503 重试恢复；持续 502 仍 fail-closed 置 stale=true
  let root, statusSeq = [502, 503, 200], visGets = 0;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    clearTimeout: () => {{}},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        visGets += 1;
        const code = statusSeq.shift() || 502;
        if (code !== 200) {{
          return Promise.resolve({{
            ok: false, status: code, statusText: "Bad Gateway",
            headers: {{ get: () => null }},
            json: async () => ({{ error: {{ message: "proxy " + code }} }}),
          }});
        }}
        return Promise.resolve({{
          ok: true, status: 200,
          headers: {{ get: () => "1" }},
          json: async () => makeSnap(),
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
    }},
  }});
  const s1 = Object.assign(root.data(), root.methods);
  s1.toast = () => {{}};
  await s1.loadVisibility({{ poll: true, retryTransient: true }});
  assert.strictEqual(visGets, 3, "502 -> 503 -> 200 应在 2 次重试内恢复");
  assert.strictEqual(s1.visibility.stale, false);

  visGets = 0;
  statusSeq = [502, 502, 502];
  await s1.loadVisibility({{ poll: true, retryTransient: true }});
  assert.strictEqual(visGets, 3, "持续 502 最多尝试 3 次后 fail-closed");
  assert.strictEqual(s1.visibility.stale, true);

  // 4) 500（后端自身错误）不在瞬时重试集合，立即 fail-closed（仅 1 次请求）
  visGets = 0;
  statusSeq = [500];
  s1.visibility.stale = false;
  await s1.loadVisibility({{ poll: true, retryTransient: true }});
  assert.strictEqual(visGets, 1, "500 不应盲目重试");
  assert.strictEqual(s1.visibility.stale, true);

  // 5) 长构建（pendingOperations 非空）期间 15s 定时轮询仍照常刷新 /api/visibility（不再无界静默过期）
  let pollFn = null, clearedTimers = [], scheduled = [];
  let pollVisCalls = 0;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setInterval: (fn, ms) => {{ if (ms === 15000) pollFn = fn; return 101; }},
    clearInterval: () => {{}},
    setTimeout: (fn, ms) => {{ const id = scheduled.length + 1; scheduled.push({{ id, fn, ms }}); return id; }},
    clearTimeout: (id) => {{ clearedTimers.push(id); }},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        pollVisCalls += 1;
        return Promise.reject(new TypeError("Failed to fetch"));
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true, instances: [], counts: {{}} }}) }});
    }},
  }});
  const s2 = Object.assign(root.data(), root.methods);
  s2.toast = () => {{}};
  s2.loadNetworkContext = () => {{}};
  s2.bootstrap();
  await new Promise(r => setTimeout(r, 10));
  assert.ok(typeof pollFn === "function", "应已注册 15s 定时轮询");
  pollVisCalls = 0;
  s2.pendingOperations.demo = "rebuild";
  s2.visibility.loading = false;
  pollFn();
  await new Promise(r => setTimeout(r, 10));
  assert.strictEqual(pollVisCalls, 1, "存在在途 pendingOperations 时轮询仍须拉取 /api/visibility");
  assert.ok(s2._visibilityRetryTimer, "瞬时失败后应持有重试定时器句柄");
  const retryId = s2._visibilityRetryTimer;
  root.unmounted.call(s2);
  assert.ok(clearedTimers.includes(retryId), "组件卸载须清理在途重试定时器");

  // 6) CHK-681 #3：操作完成后触发的 freshAfterWrite 绝不复用操作前发出的旧后台 GET
  let resolveOldGet = null, resolveNewGet = null, seqVisCalls = 0;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    clearTimeout: () => {{}},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        seqVisCalls += 1;
        if (seqVisCalls === 1) {{
          return new Promise(res => {{ resolveOldGet = res; }});
        }}
        return new Promise(res => {{ resolveNewGet = res; }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true, instances: [], counts: {{}} }}) }});
    }},
  }});
  const s3 = Object.assign(root.data(), root.methods);
  s3.toast = () => {{}};
  s3.loadNetworkContext = () => {{}};
  const oldPoll = s3.loadVisibility({{ poll: true, retryTransient: true }});
  const afterWrite = s3.loadVisibility({{ poll: true, retryTransient: true, freshAfterWrite: true }});
  assert.strictEqual(seqVisCalls, 2, "写后刷新必须发起新 GET 而非复用写前在途轮询");
  // 先让新请求返回（rev=2），再让旧请求迟到返回（rev=1）→ 必须保持 rev=2
  resolveNewGet({{ ok: true, status: 200, headers: {{ get: () => "1" }}, json: async () => Object.assign(makeSnap(), {{ workspaceRevision: 2 }}) }});
  await afterWrite;
  assert.strictEqual(s3.visibility.workspaceRevision, 2);
  resolveOldGet({{ ok: true, status: 200, headers: {{ get: () => "1" }}, json: async () => Object.assign(makeSnap(), {{ workspaceRevision: 1 }}) }});
  await oldPoll;
  assert.strictEqual(s3.visibility.workspaceRevision, 2, "迟到的旧 GET 不得覆盖写后新快照");

  // 7) CHK-681 #4：停止 A 导致 routePlan/applyState 变化时，作废过期预览但保留 B 未受影响的输入草稿
  const makeTwoInstSnap = (digest, aStatus) => Object.assign(makeSnap(), {{
    routePlan: {{ digest }},
    applyState: {{ status: "verified", digest }},
    instances: {{
      a: {{
        instanceId: "a", instanceIdentity: "id-a", managed: true, orphan: false, writable: true,
        identityState: "active", policyRevision: 1, status: aStatus,
        authorized: {{ private: ["lan"], public: null }}, lanNetworks: [],
      }},
      b: {{
        instanceId: "b", instanceIdentity: "id-b", managed: true, orphan: false, writable: true,
        identityState: "active", policyRevision: 1, status: "not_published",
        authorized: {{ private: ["lan"], public: null }}, lanNetworks: [],
      }},
    }},
  }});
  let snapForDraft = makeTwoInstSnap("dig-2", "not_published");
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        return Promise.resolve({{ ok: true, status: 200, headers: {{ get: () => "1" }}, json: async () => snapForDraft }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true }}) }});
    }},
  }});
  const s4 = Object.assign(root.data(), root.methods);
  s4.toast = () => {{}};
  s4.visibility.snapshot = makeTwoInstSnap("dig-1", "effective");
  s4.visibility.instancePrivate.b = ["lan", "tailscale"];
  s4.visibility.instanceHost.b = "127.0.0.1";
  s4.visibility.instancePort.b = 43210;
  s4.visibility.instancePreview.b = {{ confirmationDigest: "stale-preview" }};
  await s4.loadVisibility({{ poll: true, retryTransient: true, freshAfterWrite: true }});
  assert.strictEqual(s4.visibility.instancePreview.b, undefined, "过期预览凭据必须作废");
  assert.deepStrictEqual(s4.visibility.instancePrivate.b, ["lan", "tailscale"], "未受影响实例 B 的私网草稿必须保留");
  assert.strictEqual(s4.visibility.instanceHost.b, "127.0.0.1", "未受影响实例 B 的监听地址草稿必须保留");
  assert.strictEqual(s4.visibility.instancePort.b, 43210, "未受影响实例 B 的端口草稿必须保留");

  // 8) CHK-681 #6：详情抽屉与列表状态一致（停服途中同显「停止中」；详情返回 stopped 不被旧列表行覆盖为「运行中」）
  const s5 = Object.assign(root.data(), root.methods);
  s5.instances = [{{ id: "demo", name: "Demo", status: "running", runtime: "shared-static" }}];
  s5.pendingOperations = {{ demo: "stop" }};
  s5._detailData = {{ instance: {{ id: "demo", name: "Demo", status: "running" }}, manifest: {{}} }};
  s5.refreshDetailAddressMode();
  assert.ok(s5.drawer.body.includes("<dt>状态</dt><dd>停止中</dd>"), s5.drawer.body);
  delete s5.pendingOperations.demo;
  s5._detailData = {{ instance: {{ id: "demo", name: "Demo", status: "stopped" }}, manifest: {{}} }};
  s5.refreshDetailAddressMode();
  assert.ok(s5.drawer.body.includes("<dt>状态</dt><dd>已停止</dd>"), s5.drawer.body);

  // 9) CHK-681 #7：服务端已确认 queued 优先于本页 pendingOperation
  assert.strictEqual(
    L.resolveInstanceStatus({{
      id: "q1", status: "running", pendingOperation: "rebuild",
      lastOperation: {{ kind: "rebuild", status: "queued" }},
    }}),
    "queued"
  );

  // 10) CHK-681 #8：HTTP 200 但响应 JSON 损坏（SyntaxError）不得重试，立即置 stale=true
  let corruptGets = 0;
  L.createManagerApp({{ createApp: r => {{ root = r; return {{}}; }} }}, {{
    document: null,
    setTimeout: (fn) => {{ Promise.resolve().then(fn); return 1; }},
    fetch: (url) => {{
      if (url === "/api/visibility") {{
        corruptGets += 1;
        return Promise.resolve({{
          ok: true, status: 200,
          headers: {{ get: () => "1" }},
          json: async () => JSON.parse("not-valid-json"),
        }});
      }}
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{}}) }});
    }},
  }});
  const s6 = Object.assign(root.data(), root.methods);
  s6.toast = () => {{}};
  await s6.loadVisibility({{ poll: true, retryTransient: true }});
  assert.strictEqual(corruptGets, 1, "JSON 解析损坏（SyntaxError）不得重试");
  assert.strictEqual(s6.visibility.stale, true);
}}
main().catch(e => {{ console.error(e); process.exitCode = 1; }});
""")


def test_chk681_interleaved_visibility_reads_and_runtime_evidence() -> None:
    _run(r"""
const ctx = {window: {__LWA_TEST_HOOKS__: {}}, console, URL, URLSearchParams};
for (const name of ["helpers", "app"]) {
  vm.runInNewContext(fs.readFileSync(process.env.STATIC + "/" + name + ".js", "utf8"), ctx);
}
const L = ctx.window.LWA;
const ok = data => ({ok: true, status: 200, json: async () => data, headers: {get: () => "1"}});
const tick = () => new Promise(resolve => setImmediate(resolve));

function snap(digest = "before") {
  const instances = {};
  for (const id of ["a", "b"]) {
    instances[id] = {
      instanceId: id, instanceIdentity: "i-" + id, identityState: "active",
      managed: true, writable: true, status: "effective",
      authorized: {private: ["lan"], public: null}, recommendedUrls: [],
    };
  }
  return {
    ok: true, model: "visibility-v1", workspaceRevision: 1,
    management: {scope: "local", networks: []}, gateway: {restricted: false, state: "running"},
    applicationDefault: {private: ["lan"]}, outlet: {enabled: false, dependencies: []},
    routePlan: {digest}, instances,
  };
}

function make(visibility, extra = () => {}, deps = {}) {
  let root, calls = 0;
  const rows = ["a","b"].map(id => ({
    id, status: "running", runtime: "shared-static", visibilityPrivateScopes: ["lan"],
  }));
  const timers = {};
  L.createManagerApp({createApp: component => {root = component; return {};}}, {
    document: null, location: {hostname: "localhost"},
    setInterval: (fn, ms) => {timers[ms] = fn; return ms;},
    clearInterval: ms => delete timers[ms],
    setTimeout: fn => queueMicrotask(fn),
    fetch: async (url, opts) => {
      if (url === "/api/visibility") return visibility(++calls);
      if (url === "/api/instances") return ok({instances: rows});
      return extra(url, opts) || ok({ok: true, instances: {}});
    },
    ...deps,
  });
  const s = Object.assign(root.data(), root.methods);
  s.instances = rows;
  s.visibility.snapshot = snap();
  s.loadNetworkContext = s.toast = () => {};
  return {s, root, timers, calls: () => calls};
}

const assert = require('node:assert/strict');
async function check() {
 const opts={poll:true,retryTransient:true};
 const fresh={...opts,freshAfterWrite:true};
 const problems=[];
 async function scenario(name, fn) {
   try { await fn(); } catch(e) { problems.push(name+' '+e.message); }
 }
 await scenario('manual GET vs stop',async()=>{
   let finish;
   const {s,calls}=make(i=>i===1?new Promise(resolve=>finish=resolve):ok(snap('new')));
   let old=s.loadVisibility();
   await s.doOperation('a','stop');await tick();
   const reads=calls();
   finish(ok(snap('old')));await old;await tick();
   assert.equal(reads,2);
   assert.equal(s.visibility.snapshot.routePlan.digest,'new');
 });
 await scenario('retry superseded',async()=>{
   let done=false;
   const {s}=make(i=>i===1?Promise.reject(new TypeError('network')):ok(snap()),undefined,
     {setTimeout:()=>37, clearTimeout:()=>{}});
   s.loadVisibility(opts).then(()=>done=true);await tick();
   await s.loadVisibility(fresh);await tick();
   assert.ok(done);
 });
 await scenario('runtime 200',async()=>{
   let resume;
   const bad=snap();bad.runtime={status:'unknown',retryable:true};
   const {s,calls}=make(i=>ok(i===1?bad:snap('ready')),undefined,
     {setTimeout:(fn,ms)=>{if(ms===300)resume=fn;return 1}});
   const p=s.loadVisibility(opts);await tick();
   assert.ok(s.visibilityActionsBlocked());
   resume();await p;
   assert.equal(calls(),2);
   assert.equal(s.visibilityActionsBlocked(),false);
 });
 await scenario('persistent unknown',async()=>{
   const bad=snap();bad.runtime={status:'unknown',retryable:true};
   const {s,calls}=make(()=>ok(bad));
   await s.loadVisibility(opts);
   assert.equal(calls(),3);assert.ok(s.visibilityActionsBlocked());
   assert.equal(s.visibilityAddressFor(s.instances[0],'lan').state,'unknown');
 });
 await scenario('stop during runtime retry',async()=>{
   const bad=snap();bad.runtime={status:'unknown',retryable:true};
   const {s}=make(i=>ok(i===1?bad:snap('new')),undefined,{setTimeout:()=>77});
   s.visibility.instanceHost.b='draft';
   const old=s.loadVisibility(opts);await tick();
   await s.loadVisibility(fresh);await old;
   assert.equal(s.visibility.instanceHost.b,'draft');
 });
 await scenario('long build and external revoke',async()=>{
   let finish;
   const before=snap();before.outlet.enabled=true;
   before.instances.b.authorized.public={mode:'direct'};
   before.instances.b.recommendedUrls=[{kind:'public-direct',url:'http://example.invalid:17878/'}];
   const {s,calls,timers}=make(i=>ok(i===1?before:snap('revoked')),url=>{
     if(url==='/api/health')return ok({apiVersion:'1'});
     if(url.endsWith('/rebuild'))return new Promise(r=>finish=r);
   });
   s.bootstrap();await tick();
   const build=s.doOperation('a','rebuild');
   assert.equal(s.visibilityAddressFor(s.instances[1],'public').state,'ready');
   for(let n=0;n<12;n++){timers[15000]();await tick();}
   assert.equal(calls(),13);
   assert.equal(s.visibilityAddressFor(s.instances[1],'public').state,'not_granted');
   finish(ok({}));await build;
 });
 await scenario('invalid response with retryable marker',async()=>{
   const bad=snap();bad.runtime={status:'unknown',retryable:true};delete bad.management;
   const {s,calls}=make(()=>ok(bad));await s.loadVisibility(opts);
   assert.equal(calls(),1);assert.ok(s.visibility.apiContractError);
 });
 await scenario('unverified evidence',async()=>{
   const bad=snap();bad.runtime={status:'unknown',retryable:false};
   const {s,calls}=make(()=>ok(bad));await s.loadVisibility(opts);
   assert.equal(calls(),1);assert.ok(s.visibilityActionsBlocked());
 });
 await scenario('inactive',async()=>{
   const info=L.httpShareInfo({httpShare:{status:'inactive',authorizedScopes:['lan'],
     entries:[{scope:'lan',actual:false,expected:false}]}},'lan');
   assert.equal(info.actual,false);assert.equal(info.expected,false);
 });
 await scenario('recovery keeps unrelated drafts',async()=>{
   const {s}=make(()=>ok(snap('fresh')));
   s.visibility.stale=true;s.visibility.instanceHost.b='draft';
   s.visibility.instancePrivatePreview.b={confirmationDigest:'old'};
   await s.loadVisibility(opts);
   assert.equal(s.visibility.instanceHost.b,'draft');assert.ok(!s.visibility.instancePrivatePreview.b);
 });
 await scenario('timeout',async()=>{
   let fire;
   const {s}=make(()=>new Promise(()=>{}),undefined,{setReadTimeout:(fn,ms)=>{if(ms>=5000)fire=fn;return 1}});
   const p=s.loadVisibility(opts);await tick();
   assert.ok(fire);fire();await tick();
   assert.ok(s.visibility.stale && !s.visibility.loading);await p;
 });
 await scenario('identity replaced',async()=>{
   const changed=snap('new');changed.instances.b.instanceIdentity='replacement';
   const {s}=make(()=>ok(changed));
   s.visibility.instanceHttpShare.b=['lan'];s.visibility.instanceLanNetworks.b='old';
   await s.loadVisibility(fresh);
   assert.ok(!s.visibility.instanceHttpShare.b && !s.visibility.instanceLanNetworks.b);
 });
 await scenario('service states',async()=>{
   assert.equal(L.resolveInstanceStatus({status:'queued',pendingOperation:'rebuild'}),'queued');
   assert.equal(L.resolveInstanceStatus({status:'verifying',pendingOperation:'rebuild'}),'verifying');
 });
 await scenario('revision conflict',async()=>{
   const {s}=make(()=>ok(snap('new')),url=>url.endsWith('/stop')?
     {status:409,ok:false,json:async()=>({error:{code:'revision_conflict'}})}:undefined);
   s.visibility.instanceHost.b='draft';
   await s.doOperation('a','stop');await tick();assert.equal(s.visibility.instanceHost.b,'draft');
 });
 assert.deepEqual(problems,[]);
}
const watchdog=setTimeout(()=>{throw new Error('可见范围读取未结束');},3000);
check().catch(err=>{console.error(err);process.exitCode=1}).finally(()=>clearTimeout(watchdog));
""", env={"STATIC": str(STATIC)})


def test_chk681_browser_pending_stop_and_detail_follow_completion() -> None:
    """真实 Vue 页面，截留停止响应。页面及 API 均由测试提供，不访问部署服务。"""
    from urllib.parse import urlsplit

    from tests.scripts._browser import launch_chrome, require_playwright_sync

    api = require_playwright_sync()
    with api.sync_playwright() as pw:
        browser = launch_chrome(pw)
        try:
            page = browser.new_page()
            page.set_default_timeout(6000)
            row = {"id": "demo", "name": "Demo", "runtime": "shared-static", "status": "running"}
            pending = []

            def serve(route):
                path = urlsplit(route.request.url).path
                if path == "/api/instances/demo/stop":
                    pending.append(route)
                    return
                if path == "/api/instances":
                    return route.fulfill(json={"instances": [row]})
                if path == "/api/instances/demo":
                    return route.fulfill(json={"instance": row, "manifest": {}})
                if path == "/api/health":
                    return route.fulfill(json={"apiVersion": "1"})
                if path == "/api/visibility":
                    return route.fulfill(json={"ok": True, "model": "legacy", "instances": {}})
                if path.startswith("/api/"):
                    return route.fulfill(json={})
                asset = (STATIC / (path.lstrip("/") or "index.html")).resolve()
                if asset.is_relative_to(STATIC) and asset.is_file():
                    return route.fulfill(path=asset)
                return route.abort()

            page.route("**/*", serve)
            page.goto("http://localhost:47777")
            page.locator('[data-op="stop"]').first.click()
            page.locator('[data-detail="demo"]').first.click()
            badge = page.locator(".cell-status .badge")
            detail_status = page.locator(".detail-kv dt").filter(has_text=re.compile("^状态$")).locator("+ dd")
            api.expect(badge).to_have_text("停止中")
            api.expect(detail_status).to_have_text("停止中")
            row["status"] = "stopped"
            pending.pop().fulfill(json={"ok": True})
            api.expect(badge).to_have_text("已停止")
            api.expect(detail_status).to_have_text("已停止")
        finally:
            browser.close()
