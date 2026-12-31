/* Local Webpage Access Manager — 纯渲染辅助函数（DEV-046）。
   把所有不依赖运行时 DOM/Vue 的纯函数集中在此，便于：
   1) Vue 组件与原生脚本共用同一套转义/格式化逻辑（输出一致）；
   2) Node vm 单测无需 DOM/Vue 即可验证渲染输出（test_manager_static_*.py）。
   挂在 window.LWA 与 window.__LWA_TEST_HOOKS__。 */
(function () {
  "use strict";

  var LWA = {};

  LWA.redundantRemovalReasons = function (instance, allowConfigLoss) {
    var reasons = (instance.skipReasons || []).slice();
    if (!allowConfigLoss) reasons = reasons.concat(instance.configLossReasons || []);
    return reasons;
  };

  // ---- 转义与格式化 ----

  LWA.esc = function (s) {
    if (s == null) return "";
    // 评审-组9#8：补单引号转义（当前数据源受后端枚举约束，属防御性补全）
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  };

  LWA.pad2 = function (n) {
    return String(n).padStart(2, "0");
  };

  LWA.fmtBytes = function (n) {
    if (n == null) return "—";
    n = Number(n);
    var units = ["B", "KiB", "MiB", "GiB", "TiB"];
    for (var i = 0; i < units.length; i++) {
      if (Math.abs(n) < 1024) return n.toFixed(1) + units[i];
      n /= 1024;
    }
    return n.toFixed(1) + "PiB";
  };

  LWA.isDateTimeKey = function (key) {
    return (
      key === "createdAt" ||
      key === "updatedAt" ||
      key === "lastHealthCheckAt" ||
      key === "lastStartedAt" ||
      key === "startedAt" ||
      key === "finishedAt"
    );
  };

  function formatOffsetMinutes(totalMinutes) {
    if (totalMinutes === 0) return "UTC";
    var sign = totalMinutes >= 0 ? "+" : "-";
    var abs = Math.abs(totalMinutes);
    var hours = Math.floor(abs / 60);
    var minutes = abs % 60;
    return "UTC" + sign + hours + (minutes ? ":" + LWA.pad2(minutes) : "");
  }

  LWA.formatLocalDateTime = function (value) {
    if (value == null) return "—";
    var text = String(value).trim();
    if (!text) return "—";

    // 统一换算到本机时区：new Date() 解析出绝对时刻，再用 getHours() 等
    // 本地方法渲染。带时区的 ISO（如 Caddy 的 +00:00 / Z）也会转为本地时间，
    // 而非保留源时区原样显示。
    var d = new Date(text);
    if (isNaN(d.getTime())) return text;
    return (
      d.getFullYear() +
      "-" +
      LWA.pad2(d.getMonth() + 1) +
      "-" +
      LWA.pad2(d.getDate()) +
      " " +
      LWA.pad2(d.getHours()) +
      ":" +
      LWA.pad2(d.getMinutes()) +
      ":" +
      LWA.pad2(d.getSeconds()) +
      "(" +
      formatOffsetMinutes(-d.getTimezoneOffset()) +
      ")"
    );
  };

  // ---- 统一单一实例状态集合与徽章 ----
  // 每个实例在任意时刻仅处于一个最核心状态，不再叠加「运行态 + 操作态」双徽标。
  LWA.STATUS_LABELS = {
    running: "运行中",
    degraded: "降级运行",
    stopped: "已停止",
    pending: "待识别",
    queued: "排队中",
    starting: "启动中",
    stopping: "停止中",
    restarting: "重启中",
    building: "构建中",
    rebuilding: "重建中",
    updating: "更新中",
    verifying: "验证中",
    cancelling: "取消中",
    cancelled: "已取消",
    failed: "失败",
    gateway_down: "网关不可达",
    config_invalid: "配置无效",
  };

  LWA.statusLabel = function (status) {
    return LWA.STATUS_LABELS[status] || status || "—";
  };

  LWA.isActionableStatus = function (status) {
    return (
      status === "pending" ||
      status === "failed" ||
      status === "gateway_down" ||
      status === "config_invalid"
    );
  };

  LWA.isTransitionalStatus = function (status) {
    return (
      status === "queued" ||
      status === "starting" ||
      status === "stopping" ||
      status === "restarting" ||
      status === "building" ||
      status === "rebuilding" ||
      status === "updating" ||
      status === "verifying" ||
      status === "cancelling"
    );
  };

  // 操作类型与结果文案（用于详情抽屉「最近操作」及状态徽章悬停提示）
  var OP_KIND_LABELS = {
    build: "构建", rebuild: "重建", deploy: "部署", start: "启动", stop: "停止",
    restart: "重启", recover: "恢复", "path-alias": "修改别名",
    "update-from-dir": "更新", "update-from-git": "更新"
  };
  var OP_STATUS_LABELS = {
    queued: "排队中",
    building: "进行中",
    running: "进行中",
    succeeded: "成功",
    failed: "失败",
    cancelled: "已取消",
  };

  LWA.operationSummaryText = function (op) {
    if (!op || typeof op !== "object") return "";
    var kind = OP_KIND_LABELS[op.kind] || op.kind || "操作";
    var st = OP_STATUS_LABELS[op.status] || op.status || "";
    var text = "最近一次" + kind + (st ? " · " + st : "");
    if (op.finishedAt) text += "（" + String(op.finishedAt) + "）";
    if (op.error) text += "：" + String(op.error);
    return text;
  };

  LWA.activeOperation = function (instance) {
    if (!instance) return null;
    var op = instance.lastOperation;
    var serverActive =
      op && !op.finishedAt && ["building", "running", "queued"].indexOf(op.status) >= 0
        ? op
        : null;
    // 后端已确认进入构建队列时优先显示 queued，避免发起页与其它标签页口径分裂。
    if (serverActive && serverActive.status === "queued") return serverActive;
    if (instance.pendingOperation) return {kind: instance.pendingOperation, status: "running"};
    return serverActive;
  };

  // 统一解析实例当前唯一核心状态：
  // 1) 服务端确认的取消中、排队中、验证中优先；
  // 2) 进行中的生命周期操作映射为互斥过渡态（queued/starting/stopping/restarting/building/rebuilding/updating）；
  // 3) running 且 verificationOverall === "degraded" 归并为 degraded；
  // 4) 其余沿用 instance.status。
  LWA.resolveInstanceStatus = function (instance) {
    if (!instance || typeof instance !== "object") return "pending";
    if (["cancelling", "queued", "verifying"].indexOf(instance.status) >= 0) return instance.status;
    var active = LWA.activeOperation(instance);
    if (active) {
      if (active.status === "queued") return "queued";
      if (active.kind === "start") return "starting";
      if (active.kind === "stop") return "stopping";
      if (active.kind === "restart" || active.kind === "recover") return "restarting";
      if (active.kind === "rebuild") return "rebuilding";
      if (active.kind === "build" || active.kind === "deploy") return "building";
      if (
        active.kind === "update-from-dir" ||
        active.kind === "update-from-git" ||
        active.kind === "path-alias"
      ) {
        return "updating";
      }
      return "updating";
    }
    if (instance.status === "running" && instance.verificationOverall === "degraded") {
      return "degraded";
    }
    return instance.status || "pending";
  };

  // 非失败主状态（例如运行中）存在最近一次失败操作时，在名称旁展示简短行内提示，
  // 保持状态列仍严格为单一核心状态徽标，同时确保触屏与键盘可达。
  LWA.lastOpFailureNote = function (instance) {
    if (!instance || typeof instance !== "object") return null;
    if (LWA.activeOperation(instance)) return null;
    if (LWA.resolveInstanceStatus(instance) === "failed") return null;
    var op = instance.lastOperation;
    if (!op || op.status !== "failed") return null;
    var kind = OP_KIND_LABELS[op.kind] || op.kind || "操作";
    return {
      label: "上次" + kind + "失败",
      title: LWA.operationSummaryText(op),
    };
  };

  // 为唯一状态徽章生成补充悬停说明（不新增第二枚状态徽章）。
  LWA.statusBadgeTitle = function (instance) {
    if (!instance || typeof instance !== "object") return "";
    var effective = LWA.resolveInstanceStatus(instance);
    var active = LWA.activeOperation(instance);
    if (active) {
      var action = OP_KIND_LABELS[active.kind] || "操作";
      var prefix = active.status === "queued" ? action + "排队中" : "正在" + action;
      return instance.status === "running" || instance.status === "degraded"
        ? prefix + "（旧服务仍在运行）"
        : prefix;
    }
    var parts = [];
    if (effective === "degraded") {
      parts.push("可选探针或能力证据有告警，服务进程正常运行；详细字段见 manifest/API 的 verificationSummary");
    }
    var op = instance.lastOperation;
    if (op && (op.status === "failed" || op.status === "cancelled")) {
      parts.push(LWA.operationSummaryText(op));
    }
    return parts.join("；");
  };

  LWA.badgeHtml = function (status, title) {
    var st = String(status || "pending");
    var cls = "badge-" + st.replace(/_/g, "-");
    var attrs = 'class="badge ' + cls + '"';
    if (LWA.isTransitionalStatus(st)) {
      attrs += ' role="status"';
    }
    if (title) {
      attrs += ' title="' + LWA.esc(title) + '"';
    }
    return "<span " + attrs + ">" + LWA.esc(LWA.statusLabel(st)) + "</span>";
  };

  // 兼容旧钩子导出：状态列已收敛为单一徽章，不再叠加副徽标。
  LWA.verificationChipHtml = function () {
    return "";
  };

  LWA.operationChipHtml = function () {
    return "";
  };

  // ---- 表格单元格 ----

  // 标签统一包进 .stack-tags 容器（DEV-133）：配合 style.css 的 3 列网格实现
  // 「第一行最多 3 个标签，第 4 个起换行」的窄列排版。仅表格技术栈列使用。
  LWA.stackHtml = function (stack, database) {
    var tags = [];
    if (database) {
      tags.push('<span class="stack-tag db" title="数据库">' + LWA.esc(database) + "</span>");
    }
    if (stack && stack.length) {
      tags = tags.concat(
        stack
          .slice(0, 4)
          .map(function (s) {
            return '<span class="stack-tag">' + LWA.esc(s) + "</span>";
          })
      );
    }
    if (!tags.length) return '<span class="cell-muted">—</span>';
    return '<span class="stack-tags">' + tags.join("") + "</span>";
  };

  // 访问地址两行排版：第一行「端口 · 本机」，第二行路径别名。配合 style.css
  // 的 .url-line 块级布局，列宽取两行中较宽者（端口/本机行为下限，最长别名
  // 为上限），省下的宽度让给名称列。
  LWA.tailscaleUrl = function (value, ip) {
    if (!value || !ip) return "";
    try {
      var url = new URL(value);
      if (url.protocol !== "http:" && url.protocol !== "https:") return "";
      url.hostname = ip.indexOf(":") >= 0 ? "[" + ip + "]" : ip;
      return url.href;
    } catch (_) { return ""; }
  };

  // 双授权的两个入口可以使用不同的端口、路径和协议。仅旧模型允许替换主机名。
  LWA.privateEntryUrl = function (i, mode) {
    var scope = mode === "tailscale" ? "tailscale" : "lan";
    var scopes = i.visibilityPrivateScopes;
    if (!Array.isArray(scopes) || scopes.indexOf(scope) < 0) return "";
    var value = (i.visibilityPrivateUrls || {})[scope];
    return typeof value === "string" && /^https?:\/\//i.test(value) ? value : "";
  };

  // P07：HTTP 分享信息统一解析（列表行/详情/弹窗共用；只认已核实入口）。
  LWA.httpShareScopeLabel = function (scope) {
    return scope === "tailscale" ? "HTTP·TS" : "HTTP·LAN";
  };

  LWA.httpShareEntryUrl = function (entry) {
    if (!entry || typeof entry !== "object") return "";
    if (entry.verified !== true) return "";
    if (entry.expected === false) return "";
    if (entry.httpsPreserved === false) return "";
    if (entry.risk) return "";
    return typeof entry.url === "string" && /^http:\/\//i.test(entry.url) ? entry.url : "";
  };

  LWA.httpShareInfo = function (inst, scope, row) {
    var normalized = scope === "tailscale" ? "tailscale" : "lan";
    var share = inst && inst.httpShare;
    if (!share && row && row.visibilityHttpShare) share = row.visibilityHttpShare;
    if (!share && inst && inst.visibilityHttpShare) share = inst.visibilityHttpShare;
    if (!share && row && row.httpShare) share = row.httpShare;
    var authorizedScopes = [];
    if (inst && inst.authorized && Array.isArray(inst.authorized.httpShareScopes)) {
      authorizedScopes = inst.authorized.httpShareScopes.slice();
    } else if (share && Array.isArray(share.authorizedScopes)) {
      authorizedScopes = share.authorizedScopes.slice();
    }
    var authorized = authorizedScopes.indexOf(normalized) >= 0;
    var entries = [];
    if (share && Array.isArray(share.entries)) {
      entries = share.entries.filter(function (entry) {
        return entry && entry.scope === normalized;
      });
    }
    var verifiedEntry = null;
    var backendDown = !!(
      ((inst && inst.hostPort) || (row && row.hostPort)) &&
      ((inst && inst.hostPort) || (row && row.hostPort)).status === "missing"
    );
    for (var i = 0; i < entries.length; i++) {
      if (authorized && !backendDown && LWA.httpShareEntryUrl(entries[i])) { verifiedEntry = entries[i]; break; }
    }
    var entry = verifiedEntry || entries[0] || null;
    var url = verifiedEntry ? LWA.httpShareEntryUrl(verifiedEntry) : "";
    var isInactive = !!(share && share.status === "inactive" && !share.corrupt);
    var risk = "";
    if (!isInactive && backendDown && (authorized || entries.length > 0)) {
      risk = "实例后端未监听，HTTP 分享不可用";
    }
    if (share && share.corrupt) risk = "私网 HTTP 分享记录损坏或越权";
    if (!isInactive && entry && entry.httpsPreserved === false) {
      risk = "HTTPS 主入口缺失或未核实，HTTP 分享不可复制";
    }
    if (entry && entry.risk) risk = String(entry.risk);
    if (!risk && share && Array.isArray(share.riskReasons)) {
      for (var j = 0; j < share.riskReasons.length; j++) {
        var item = String(share.riskReasons[j] || "");
        var scoped = /^(lan|tailscale):\s*(.*)$/.exec(item);
        if (scoped) {
          if (scoped[1] === normalized) {
            risk = scoped[2];
            break;
          }
          continue;
        }
        if (item.indexOf("HTTP") >= 0) {
          risk = item;
          break;
        }
      }
    }
    return {
      scope: normalized,
      label: LWA.httpShareScopeLabel(normalized),
      authorized: authorized,
      authorizedScopes: authorizedScopes,
      entries: entries,
      entry: entry,
      verified: !!url,
      inactive: isInactive && !risk,
      url: url,
      risk: risk,
      status: (share && share.status) || (authorized ? "unverified" : "disabled"),
      expected: entry && typeof entry.expected === "boolean" ? entry.expected : authorized,
      actual: entries.some(function (item) { return item.actual !== false; })
    };
  };

  function formatCompactUrl(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl) return "";
    try {
      var parsed = new URL(rawUrl);
      var path = parsed.pathname && parsed.pathname !== "/" ? parsed.pathname : "/";
      return parsed.host + path;
    } catch (_) {
      return rawUrl;
    }
  }

  function formatPortLabel(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl) return "";
    try {
      var parsed = new URL(rawUrl);
      if (parsed.port) return parsed.port;
      return parsed.protocol === "https:" ? "443" : "80";
    } catch (_) {
      return rawUrl;
    }
  }

  function formatConciseEntryLabel(rawUrl) {
    if (typeof rawUrl !== "string" || !rawUrl) return "";
    try {
      var parsed = new URL(rawUrl);
      if (parsed.pathname && parsed.pathname !== "/") return parsed.pathname;
      if (parsed.port) return parsed.port;
      return parsed.host || rawUrl;
    } catch (_) {
      return rawUrl;
    }
  }

  var COPY_ICON_SVG =
    '<svg class="icon-copy" width="13" height="13" viewBox="0 0 16 16" fill="none" ' +
    'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<rect x="5.5" y="5.5" width="8" height="8" rx="1.5"></rect>' +
    '<path d="M10.5 5.5V3.5A1.5 1.5 0 0 0 9 2H3.5A1.5 1.5 0 0 0 2 3.5V9a1.5 1.5 0 0 0 1.5 1.5h2"></path>' +
    "</svg>" +
    '<svg class="icon-check" width="13" height="13" viewBox="0 0 16 16" fill="none" ' +
    'stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' +
    '<path d="M3 8.5l3.5 3.5L13 4.5"></path>' +
    "</svg>";

  function copyUrlBtnHtml(url, label, extraAttrs) {
    return (
      '<button type="button" class="btn-url-copy" data-op="copy-url" data-url="' +
      LWA.esc(url) +
      '" data-copy-label="' +
      LWA.esc(label) +
      '"' +
      (extraAttrs || "") +
      ' title="' +
      LWA.esc("复制 " + label + "：" + url) +
      '" aria-label="' +
      LWA.esc("复制 " + label) +
      '">' +
      COPY_ICON_SVG +
      "</button>"
    );
  }

  function addressTagPrefix(label) {
    return (
      '<span class="url-tag">' +
      LWA.esc(label) +
      '</span><span class="url-tag-sep">：</span>'
    );
  }

  function protocolTagLabel(scope, rawUrl) {
    var proto = "";
    try {
      proto = new URL(rawUrl).protocol.replace(":", "").toUpperCase();
    } catch (_) {
      proto = /^https:/i.test(String(rawUrl || "")) ? "HTTPS" : "HTTP";
    }
    if (proto !== "HTTPS" && proto !== "HTTP") proto = "HTTP";
    if (scope === "tailscale") return "TS-" + proto;
    if (scope === "public") return "公网-" + proto;
    return "LAN-" + proto;
  }

  LWA.httpShareLineHtml = function (share, scope) {
    if (!share) return "";
    var tag = scope === "tailscale" ? "TS-HTTP" : "LAN-HTTP";
    if (share.verified && share.url) {
      var visible = formatConciseEntryLabel(share.url);
      return (
        '<span class="url-line url-line-entry url-line-share" data-http-share-url="' + LWA.esc(share.url) + '">' +
        addressTagPrefix(tag) +
        '<a href="' + LWA.esc(share.url) + '" target="_blank" rel="noopener" title="' +
        LWA.esc("私网 HTTP 分享入口（已核实；HTTPS 主入口仍保留）：" + share.url) + '">' +
        LWA.esc(visible) + "</a>" +
        copyUrlBtnHtml(share.url, tag + " 链接", ' data-copy-http-share="' + LWA.esc(scope) + '"') +
        "</span>"
      );
    }
    if (share.inactive && share.authorized && !share.risk) {
      return (
        '<span class="url-line url-line-entry url-line-share" data-http-share-inactive="' + LWA.esc(scope) + '">' +
        addressTagPrefix(tag) +
        '<span class="cell-muted" title="实例已停止，启动后恢复 HTTP 分享入口">实例已停止</span></span>'
      );
    }
    if (share.authorized || share.risk) {
      var text = share.authorized ? "待核实（不可复制）" : "残留风险（不可复制）";
      var title = share.risk || "HTTP 分享入口尚未核实，暂不可复制";
      return (
        '<span class="url-line url-line-entry url-line-share" data-http-share-pending="' + LWA.esc(scope) + '">' +
        addressTagPrefix(tag) +
        '<span class="cell-muted" title="' + LWA.esc(title) + '">' + LWA.esc(text) + "</span></span>"
      );
    }
    return "";
  };

  // 三步判定的纯函数入口（宿主能力 → 实例授权快照 → 入口核实）。
  // 调用方先确认快照有效、实例归属与模型；旧模型/本机回环链接单独处理。
  // 返回状态码供列表与详情统一翻译：
  //   unknown     权限待核实（快照缺失/失效/身份不可确认/字段不兼容）
  //   not_granted 快照明确未授权当前范围
  //   pending     已授权但地址待核实（reason: host_stale / mismatch / unverified）
  //   ready       已授权且列表入口与快照推荐入口逐字一致
  LWA.privateAddressState = function (row, inst, mode, tailnetReady) {
    var scope = mode === "tailscale" ? "tailscale" : "lan";
    var scopes = inst && inst.authorized && inst.authorized.private;
    if (
      !row ||
      !inst ||
      !inst.managed ||
      inst.orphan ||
      inst.instanceId !== row.id ||
      inst.identityState !== "active" ||
      !Array.isArray(scopes)
    ) {
      return { state: "unknown" };
    }
    if (scopes.indexOf(scope) < 0) return { state: "not_granted" };
    if (scope === "tailscale" && !tailnetReady) {
      return { state: "pending", reason: "host_stale" };
    }
    var url = LWA.privateEntryUrl(row, scope);
    if (!url) return { state: "pending", reason: "unverified" };
    var matches =
      Array.isArray(inst.recommendedUrls) &&
      inst.recommendedUrls.some(function (item) {
        return item && item.kind === "private-" + scope && item.url === url;
      });
    if (!matches) return { state: "pending", reason: "mismatch" };
    return { state: "ready", url: url };
  };

  LWA.publicAddressState = function (row, inst, outletEnabled) {
    if (
      !row ||
      !inst ||
      !inst.managed ||
      inst.orphan ||
      inst.instanceId !== row.id ||
      inst.identityState !== "active"
    ) {
      return { state: "unknown" };
    }
    var pub = inst.authorized && inst.authorized.public;
    if (!pub || typeof pub !== "object") {
      // 撤销授权和确认旧监听已清理是两个阶段。残留期间不复用旧链接；
      // 若实例从未公开过只是运行配置/监听核实未知，区分 reason 避免误报「公网授权已撤销」。
      if (inst.possiblyPublic) {
        var isRetracted =
          inst.status === "residual_public" ||
          inst.status === "retracted_pending" ||
          inst.status === "retract_failed";
        return {
          state: "pending",
          reason: isRetracted ? "residual_public" : "public_unknown",
          outletEnabled: !!outletEnabled,
        };
      }
      return { state: "not_granted", outletEnabled: !!outletEnabled };
    }
    var rec = Array.isArray(inst.recommendedUrls) ? inst.recommendedUrls : [];
    if (pub.mode === "loopback") {
      var loopItem = null;
      for (var i = 0; i < rec.length; i++) {
        if (rec[i] && rec[i].kind === "public-loopback" && typeof rec[i].url === "string") {
          loopItem = rec[i];
          break;
        }
      }
      var lHost = pub.listenHost || pub.listen_host || "127.0.0.1";
      var lPort = pub.listenPort || pub.listen_port;
      var origin = loopItem
        ? loopItem.url
        : lPort
          ? "http://" + (String(lHost).indexOf(":") >= 0 ? "[" + lHost + "]" : lHost) + ":" + lPort
          : "";
      return {
        state: "loopback",
        mode: "loopback",
        origin: origin,
        note: (loopItem && loopItem.note) || "仅回环回源地址，供自有代理/隧道使用；不是互联网链接",
      };
    }
    if (pub.mode === "direct") {
      if (!outletEnabled) {
        return { state: "pending", reason: "outlet_disabled", mode: "direct" };
      }
      var dirItem = null;
      for (var j = 0; j < rec.length; j++) {
        if (
          rec[j] &&
          rec[j].kind === "public-direct" &&
          typeof rec[j].url === "string" &&
          /^https?:\/\//i.test(rec[j].url)
        ) {
          dirItem = rec[j];
          break;
        }
      }
      if (dirItem) {
        return {
          state: "ready",
          url: dirItem.url,
          mode: "direct",
          note: dirItem.note || "直接监听地址；不保证外部网络可达，实际协议 http",
        };
      }
      return { state: "pending", reason: "unverified", mode: "direct" };
    }
    return { state: "pending", reason: "unverified" };
  };

  // 状态码 → 用户文案（列表地址单元格与详情共用）。
  LWA.privateAddressLabel = function (address, mode, opts) {
    opts = opts || {};
    var state = address && address.state;
    if (state === "legacy_no_public") {
      return {
        text: "旧版不支持公网",
        title: "旧工作区未启用可见范围新模型，不支持逐实例公网发布",
      };
    }
    if (!address || state === "unknown") {
      if (address && address.loading) {
        return { text: "读取中", title: "正在读取可见范围" };
      }
      return {
        text: "权限待核实",
        title: "可见范围状态待核实；请在右上角「网络设置」中刷新状态",
      };
    }
    if (state === "loopback") {
      return {
        text: "回环回源",
        title: address.note || "仅回环回源地址，供自有代理/隧道使用；不是互联网链接",
      };
    }
    if (state === "not_granted") {
      if (mode === "public") {
        var pubTitle = opts.readOnly
          ? "当前实例只读，请在右上角「网络设置」中查看权限"
          : address.outletEnabled
            ? "该实例未开启公网发布，可在本行「公网发布」中配置"
            : "工作区公网出口未开启；请先在右上角「网络设置」激活出口后再于本行「公网发布」授权";
        return { text: "未授权公网", title: pubTitle };
      }
      if (mode === "tailscale") {
        return {
          text: "未授权 Tailscale",
          title: opts.readOnly
            ? "当前实例只读，请在右上角「网络设置」中查看权限"
            : "该实例未开启 Tailscale 访问授权，可在本行「私网设置」中勾选 Tailscale",
        };
      }
      return {
        text: "未授权局域网",
        title: opts.readOnly
          ? "当前实例只读，请在右上角「网络设置」中查看权限"
          : "该实例未开启局域网访问授权，可在本行「私网设置」中勾选 LAN",
      };
    }
    if (state === "pending") {
      if (address.reason === "public_unknown") {
        return {
          text: "公网状态待核实",
          title:
            opts.titleReason ||
            "当前无法核实公网监听状态（运行配置或监听核实异常），不能确认是否公开；" +
            "请在右上角「网络设置 → 风险与恢复」中刷新核查",
        };
      }
      if (address.reason === "residual_public") {
        var residualDetail = opts.titleReason ? "（" + opts.titleReason + "）" : "";
        return {
          text: "可能仍公开",
          title:
            "公网授权已撤销，但旧端口或监听可能仍在运行（撤回预览无配置变更）；" +
            "请核实旧监听已关闭，并在右上角「网络设置 → 风险与恢复」中查看恢复或保留释放指引" +
            residualDetail,
        };
      }
      if (address.reason === "outlet_disabled") {
        return {
          text: "出口已停用，待核实",
          title: "工作区公网出口已关闭但仍存在绑定，请在本行核实或撤回公网",
        };
      }
      if (address.reason === "host_stale") {
        return { text: "地址待核实", title: "Tailscale 状态待核实，暂不显示旧地址" };
      }
      if (address.reason === "mismatch") {
        return {
          text: "地址待核实",
          title: "列表与可见范围快照的入口不一致，等待刷新核实",
        };
      }
      return {
        text: "已授权，地址待核实",
        title: opts.titleReason || (
          mode === "public"
            ? "公网入口尚未核实或服务已停止；可在本行「公网发布」中查看状态"
            : "服务可能已停止或入口尚未核实；可在本行「私网设置」中查看地址说明"
        ),
      };
    }
    return null;
  };

  function aliasGuardBadgeHtml(i) {
    if (!i.aliasGuardResult) return "";
    var g = String(i.aliasGuardResult);
    var gCls =
      g.indexOf("failed") === 0
        ? "alias-guard-badge alias-guard-failed"
        : g.indexOf("passed") === 0
          ? "alias-guard-badge alias-guard-passed"
          : "alias-guard-badge alias-guard-skipped";
    var gTitle =
      "别名守卫：" +
      g +
      (i.aliasGuardError ? " — " + i.aliasGuardError : "") +
      (i.aliasProbeCoverage
        ? "（采样 " +
          (i.aliasProbeCoverage.checked || 0) +
          "/" +
          (i.aliasProbeCoverage.found || 0) +
          "）"
        : "");
    return (
      ' <em class="' +
      gCls +
      '" title="' +
      LWA.esc(gTitle) +
      '">' +
      LWA.esc(g) +
      "</em>"
    );
  }

  // 路径别名提示：新模型已核实入口也要保留「推荐」标记与端口直达白屏提示。
  function aliasPathMeta(i) {
    var host = i && typeof i.routeHost === "string"
      ? i.routeHost.replace(/^\/+|\/+$/g, "")
      : "";
    if (!host) return { hasAlias: false, prefix: "", hint: "" };
    return {
      hasAlias: true,
      prefix: "/" + host + "/",
      hint: "；若应用按别名 /" + host + "/ 构建，端口直达会白屏，请改用别名入口",
    };
  }

  function urlIsAliasPath(url, meta) {
    if (!meta || !meta.hasAlias) return false;
    try {
      var path = new URL(url).pathname || "/";
      // routeHost 已去掉首尾斜杠；前缀包含子路径，均视为按别名构建的入口。
      return path === meta.prefix.slice(0, -1) || path.indexOf(meta.prefix) === 0;
    } catch (_) {
      return false;
    }
  }

  // 新模型已核实入口的地址单元格：列表与详情共用同一判断。
  // 局域网视图允许并列本机回环链接；Tailscale 视图隐藏本机与其它范围别名；
  // 公网视图仅展示已核实 direct 链接，loopback 仅展示非链接回源说明。
  // 列表地址列统一采用「浅灰标签：链接」逐行排布（LAN：本机 / LAN-HTTPS / LAN-HTTP / 推荐状态；TS 与公网同理）。
  LWA.verifiedAddressHtml = function (i, mode, address) {
    var scope = mode === "tailscale" ? "tailscale" : (mode === "public" ? "public" : "lan");
    if (scope === "public") {
      if (address && address.state === "loopback") {
        var loopNote = address.note || "仅回环回源地址，供自有代理/隧道使用；不是互联网链接";
        var loopLines = [
          '<span class="url-line url-line-entry">' +
            addressTagPrefix("公网") +
            '<span class="cell-muted address-note" title="' +
            LWA.esc(loopNote) +
            '">回环回源</span></span>',
        ];
        if (address.origin) {
          loopLines.push(
            '<span class="url-line url-line-meta"><span class="cell-muted" title="' +
              LWA.esc(loopNote) +
              '">' +
              LWA.esc(address.origin) +
              "（仅本机代理）</span></span>"
          );
        }
        return '<span class="url-lines">' + loopLines.join("") + "</span>";
      }
      if (
        address &&
        address.state === "ready" &&
        typeof address.url === "string" &&
        /^https?:\/\//i.test(address.url)
      ) {
        var pubLabel = formatCompactUrl(address.url);
        var pubTag = protocolTagLabel("public", address.url);
        return (
          '<span class="url-lines">' +
          '<span class="url-line url-line-entry">' +
          addressTagPrefix(pubTag) +
          '<a href="' +
          LWA.esc(address.url) +
          '" target="_blank" rel="noopener" title="' +
          LWA.esc(address.note || "公网直接监听地址；不保证外部网络可达") +
          '">' +
          LWA.esc(pubLabel) +
          "</a>" +
          copyUrlBtnHtml(address.url, pubTag + " 链接") +
          "</span>" +
          '<span class="url-line url-line-meta"><span class="cell-muted">公网直连</span></span></span>'
        );
      }
      var pubLab = LWA.privateAddressLabel(address || { state: "unknown" }, "public", address || {});
      return (
        '<span class="url-lines"><span class="url-line url-line-entry">' +
        addressTagPrefix("公网") +
        '<span class="cell-muted address-note" title="' +
        LWA.esc(pubLab.title) +
        '">' +
        LWA.esc(pubLab.text) +
        "</span></span></span>"
      );
    }

    var alias = aliasPathMeta(i);
    var lines = [];
    if (
      scope === "lan" &&
      typeof i.localhostUrl === "string" &&
      /^https?:\/\//i.test(i.localhostUrl)
    ) {
      var portNoteHtml = i.portMappingLabel
        ? '<span class="url-port-note">（映射 ' + LWA.esc(i.portMappingLabel) + "）</span>"
        : "";
      lines.push(
        '<span class="url-line url-line-entry">' +
          addressTagPrefix("本机") +
          '<a href="' +
          LWA.esc(i.localhostUrl) +
          '" target="_blank" rel="noopener" title="' +
          LWA.esc("本机回环访问（" + i.localhostUrl + "，LAN IP 漂移时兜底）" + alias.hint) +
          '">' +
          LWA.esc(formatPortLabel(i.localhostUrl)) +
          "</a>" +
          portNoteHtml +
          copyUrlBtnHtml(i.localhostUrl, "本机链接") +
          "</span>"
      );
    }

    var metaHtml = "";
    var ready =
      address &&
      address.state === "ready" &&
      typeof address.url === "string" &&
      /^https?:\/\//i.test(address.url);
    if (ready) {
      var title = "私网入口（已核实）";
      var isAliasUrl = urlIsAliasPath(address.url, alias);
      var guardBadge = isAliasUrl ? aliasGuardBadgeHtml(i).trim() : "";
      var displayUrl = formatConciseEntryLabel(address.url);
      var primaryTag = protocolTagLabel(scope, address.url);
      try {
        var parsed = new URL(address.url);
        var path = parsed.pathname || "/";
        if (isAliasUrl) {
          title = "路径别名入口（推荐：按别名构建的应用只有此入口可用；已核实）：" + address.url;
        } else if (path && path !== "/") {
          title = (scope === "tailscale" ? "Tailscale 入口" : "局域网入口") + "（已核实）：" + address.url;
        } else {
          title = "私网专用入口（独立网关端口，非路径别名）：" + address.url;
        }
        if (!isAliasUrl && alias.hasAlias) {
          title += alias.hint;
        }
      } catch (_) {}
      lines.push(
        '<span class="url-line url-line-entry">' +
          addressTagPrefix(primaryTag) +
          '<a href="' +
          LWA.esc(address.url) +
          '" target="_blank" rel="noopener" title="' +
          LWA.esc(title) +
          '">' +
          LWA.esc(displayUrl) +
          "</a>" +
          copyUrlBtnHtml(address.url, primaryTag + " 链接") +
          "</span>"
      );
      var preferred = isAliasUrl
        ? '<em class="alias-preferred" title="按别名构建的应用端口直达会白屏，请优先使用此入口">推荐</em>'
        : "";
      var metaParts = [];
      if (preferred) metaParts.push(preferred);
      if (guardBadge) metaParts.push(guardBadge);
      if (metaParts.length) {
        metaHtml = '<span class="url-line url-line-meta">' + metaParts.join(" ") + "</span>";
      }
    } else {
      var fallbackTag = scope === "tailscale" ? "TS" : "LAN";
      var lab = LWA.privateAddressLabel(address || { state: "unknown" }, scope, address || {});
      lines.push(
        '<span class="url-line url-line-entry">' +
          addressTagPrefix(fallbackTag) +
          '<span class="cell-muted address-note" title="' +
          LWA.esc(lab.title) +
          '">' +
          LWA.esc(lab.text) +
          "</span></span>"
      );
    }

    var shareLineHtml =
      address && address.share
        ? LWA.httpShareLineHtml(address.share, scope)
        : "";
    if (shareLineHtml) lines.push(shareLineHtml);
    if (metaHtml) lines.push(metaHtml);
    return '<span class="url-lines">' + lines.join("") + "</span>";
  };

  LWA.urlHtml = function (i, mode, tailscaleIp, address) {
    if (address && address.state && address.state !== "legacy") {
      return LWA.verifiedAddressHtml(i, mode, address);
    }
    if (Array.isArray(i.visibilityPrivateScopes)) {
      var verified = LWA.privateEntryUrl(i, mode);
      i = Object.assign({}, i, {
        lanUrl: "", hostLanUrl: "", routeUrl: verified,
        localhostUrl: mode === "tailscale" ? "" : i.localhostUrl,
      });
    } else if (mode === "tailscale") {
      i = Object.assign({}, i, {
        lanUrl: LWA.tailscaleUrl(i.lanUrl, tailscaleIp),
        routeUrl: LWA.tailscaleUrl(i.routeUrl, tailscaleIp),
        localhostUrl: "", hostLanUrl: "", lanReachability: "tailscale"
      });
    }
    var primary = [];
    // #156：设置了路径别名的实例，应用常按别名绝对前缀构建（VITE_BASE=/<alias>/），
    // 端口直达会白屏。别名入口标「推荐」，端口链接 tooltip 说明并指向别名入口。
    var hasAlias = !!(i.routeUrl && i.routeHost);
    var portAliasHint = hasAlias
      ? "；若应用按别名 /" + i.routeHost + "/ 构建，端口直达会白屏，请改用别名入口"
      : "";
    if (i.lanUrl) {
      var hostOnly = i.lanReachability === "windows-host";
      primary.push(
        '<a href="' +
          LWA.esc(i.lanUrl) +
          '" target="_blank" rel="noopener" title="' +
          (hostOnly
            ? "WSL 内部地址，仅 Windows 宿主可达，不是局域网"
            : (mode === "tailscale" ? "Tailscale 端口访问" : "宿主端口访问（LAN IP）")) +
          LWA.esc(portAliasHint) +
          '">' +
          (hostOnly ? "宿主" : "端口") +
          "</a>"
      );
    }
    if (i.hostLanUrl) {
      var verified = i.lanExposure === "externally-verified";
      var staleObs = i.lanObservationStale;
      var lanTitle = verified
        ? "已从其他局域网设备验证"
        : staleObs
          ? "观测已失效：网络或入口不匹配，或缺少有效 URL"
          : "Windows 局域网候选，尚未从其他设备验证";
      var hostLanIsDirectPort = false;
      if (hasAlias) {
        try {
          var hostLanPath = new URL(i.hostLanUrl).pathname || "/";
          var aliasSeg = "/" + i.routeHost + "/";
          hostLanIsDirectPort =
            hostLanPath !== "/" + i.routeHost &&
            hostLanPath.indexOf(aliasSeg) === -1;
        } catch (_) {
          hostLanIsDirectPort = false;
        }
      }
      if (hostLanIsDirectPort) {
        lanTitle += portAliasHint;
      }
      var lanLabel = verified ? "局域网" : "局域网候选";
      primary.push(
        '<a href="' +
          LWA.esc(i.hostLanUrl) +
          '" target="_blank" rel="noopener" title="' +
          LWA.esc(lanTitle) +
          '">' +
          lanLabel +
          "</a>"
      );
    }
    // 建议项 D：始终提供 127.0.0.1 本机链接作兜底——DHCP/换网后 LAN IP 漂移，
    // 旧 lanUrl 打不开时，本机回环链接仍可用。
    if (i.localhostUrl) {
      primary.push(
        '<a href="' +
          LWA.esc(i.localhostUrl) +
          '" target="_blank" rel="noopener" title="本机回环访问（127.0.0.1，LAN IP 漂移时兜底）' +
          LWA.esc(portAliasHint) + '">本机</a>'
      );
    }
    var aliasHtml = "";
    var privateEntryHtml = "";
    if (i.routeUrl) {
      // S2-05：别名守卫状态徽标（passed/failed/skipped + 原因），失败原因悬浮可见。
      var guardBadge = aliasGuardBadgeHtml(i);
      if (hasAlias) {
        aliasHtml =
          '<a href="' +
          LWA.esc(i.routeUrl) +
          '" target="_blank" rel="noopener" title="路径别名入口（推荐：按别名构建的应用只有此入口可用）">/' +
          LWA.esc(i.routeHost) +
          "/</a>" +
          ' <em class="alias-preferred" title="按别名构建的应用端口直达会白屏，请优先使用此入口">推荐</em>' +
          guardBadge;
      } else {
        // 无路径别名（如仅授权 Tailscale 的根路径私网入口）：不是路径别名，
        // 不得渲染成 "//" 伪别名链接，按私网专用入口展示真实路径。
        var entryLabel = "私网入口";
        try {
          var entryUrl = new URL(i.routeUrl);
          var entryPath = entryUrl.pathname || "/";
          if (entryPath && entryPath !== "/") entryLabel = entryPath;
        } catch (_) { /* 非法 URL 时沿用通用标签 */ }
        privateEntryHtml =
          '<a href="' +
          LWA.esc(i.routeUrl) +
          '" target="_blank" rel="noopener" title="私网专用入口（独立网关端口，非路径别名）">' +
          LWA.esc(entryLabel) +
          "</a>" +
          guardBadge;
      }
    }
    if (privateEntryHtml) primary.push(privateEntryHtml);
    if (!primary.length && !aliasHtml) return '<span class="cell-muted">—</span>';
    var html = "";
    if (primary.length) {
      html +=
        '<span class="url-line">' +
        primary.join('<span class="cell-muted"> · </span>') +
        "</span>";
    }
    if (aliasHtml) {
      html += '<span class="url-line url-alias">' + aliasHtml + "</span>";
    }
    return '<span class="url-lines">' + html + "</span>";
  };

  LWA.portHtml = function (i) {
    if (!i.hostPort) return '<span class="cell-muted">—</span>';
    var main = LWA.esc(String(i.hostPort));
    if (i.portMappingLabel) {
      return (
        '<span class="port-cell" title="应用内部端口 → 宿主访问端口">' +
        '<span class="port-main">' + main + "</span>" +
        '<span class="port-sub">映射 ' + LWA.esc(i.portMappingLabel) + "</span>" +
        "</span>"
      );
    }
    return main;
  };

  LWA.resourceHtml = function (i) {
    var parts = [];
    if (i.lastMemoryBytes) parts.push(LWA.fmtBytes(i.lastMemoryBytes));
    if (i.lastCpuPercent != null) parts.push(i.lastCpuPercent.toFixed(1) + "%");
    return parts.length ? LWA.esc(parts.join(" ")) : "—";
  };

  // IMP-024（DEV-061）：浏览量单元格——命中数可点击展开详情。
  LWA.pageviewHtml = function (i, pageviewMap) {
    // 浏览量按钮：图标/数字入口须有可访问名称（BUG-170）
    var pv = pageviewMap && pageviewMap[i.id];
    if (!pv || !pv.hits) {
      return '<span class="cell-muted" title="暂无访问记录（静态站点访问后即统计）">—</span>';
    }
    var tip =
      "共 " + pv.hits + " 次访问，独立 IP " + (pv.uniqueIps || 0) + " 个" +
      (pv.source ? "（来源：" + LWA.sourceLabel(pv.source) + "）" : "");
    return (
      '<button class="pageview-btn" data-op="pageview" data-id="' +
      LWA.esc(i.id) +
      '" title="' +
      LWA.esc(tip) +
      '" aria-label="' +
      LWA.esc(tip) +
      '">' +
      Number(pv.hits).toLocaleString() +
      "</button>"
    );
  };

  LWA.sourceLabel = function (src) {
    return (
      {
        builtin: "内置网关日志",
        caddy: "Caddy 访问日志",
        container: "容器日志（近似）",
      }[src] || src
    );
  };

  // ---- 操作区按钮 ----

  LWA.opBtn = function (id, op, label, disabled, title) {
    var accessible = title || label;
    return (
      '<button class="btn btn-sm" data-op="' +
      op +
      '" data-id="' +
      id +
      '"' +
      (disabled ? " disabled" : "") +
      (title ? ' title="' + LWA.esc(title) + '"' : "") +
      (accessible ? ' aria-label="' + LWA.esc(accessible) + '"' : "") +
      ">" +
      label +
      "</button>"
    );
  };

  // ---- IMP-035：删除对话框状态机纯函数 ----

  LWA.canSubmitRemove = function (dlg) {
    if (!dlg || dlg.submitting) return false;
    if (dlg.step !== 2 && dlg.step !== 3) return false;
    if (dlg.confirmId !== dlg.instanceId) return false;
    if (dlg.mode === "purge" && !dlg.acknowledgeIrreversible) return false;
    if (dlg.needForce && !dlg.acknowledgeForce) return false;
    return true;
  };

  LWA.shouldElevateRemoveForce = function (errorCode) {
    return errorCode === "data_nonempty";
  };

  LWA.buildRemoveQuery = function (purge, force) {
    return (
      "purge=" +
      (purge ? "true" : "false") +
      "&force=" +
      (force ? "true" : "false")
    );
  };

  LWA.opsHtml = function (i) {
    var id = LWA.esc(i.id);
    var effective = LWA.resolveInstanceStatus(i);
    var isRunning = effective === "running" || effective === "degraded";
    var isBusy = LWA.isTransitionalStatus(effective);
    var inProgress = isBusy || effective === "pending";
    // IMP-035：删除在启停流转中也禁用（含 starting/stopping/removing）
    var removeBusy = inProgress || effective === "removing";
    var supportsAlias =
      i.runtime === "shared-static" || i.runtime === "docker-compose";
    var liveOp = i.lastOperation;
    var liveBuildInFlight = !!(
      liveOp &&
      !liveOp.finishedAt &&
      (liveOp.status === "building" || liveOp.status === "queued")
    );
    var canCancelBuild =
      effective === "building" || effective === "queued" || liveBuildInFlight;
    var html = "";
    html += LWA.opBtn(id, "logs", "日志", false);
    html += LWA.opBtn(
      id,
      "verification",
      "验证探针",
      inProgress,
      "配置就绪探针与自动探针开关"
    );
    html += LWA.opBtn(
      id,
      "path-alias",
      "路径别名",
      !supportsAlias || inProgress,
      !supportsAlias ? "该形态暂不支持路径别名" : ""
    );
    if (effective === "gateway_down" || effective === "config_invalid") {
      html += LWA.opBtn(
        id,
        "recover",
        "恢复",
        inProgress,
        effective === "gateway_down"
          ? "Caddy master 不可达，点此拉起网关并重启实例"
          : "站点路由/配置疑似异常，点此重启并重新加载配置"
      );
    }
    html += LWA.opBtn(id, "start", "启动", isRunning || inProgress);
    html += LWA.opBtn(id, "stop", "停止", !isRunning || inProgress);
    html += LWA.opBtn(id, "restart", "重启", inProgress);
    html += LWA.opBtn(id, "rebuild", "重建", inProgress);
    // IMP-047：文件夹源实例显示「从源更新」按钮
    // BUG-445：pending 不算更新忙态——允许修好源码后从源更新自愈；
    // 启动仍由上方 inProgress 禁用。
    if (i.sourceKind === "folder") {
      var updateBusy = isBusy;
      html += LWA.opBtn(
        id,
        "update-from-dir",
        i.sourceDirAvailable === false ? "源目录失联" : "从源更新",
        updateBusy || i.sourceDirAvailable === false,
        i.sourceDirAvailable === false ? "源目录不可用，查看实例详情重新关联。仍可用现有快照重建。" :
        updateBusy ? "实例正在构建/流转，暂时不能更新" : "从关联文件夹源同步更新"
      );
    }
    // IMP-065：git 源实例显示「从源更新」（走 update-from-git API；
    // 与 folder 分流，folder 实例不会打到 git 端点）
    if (i.sourceKind === "git") {
      var gitUpdateBusy = isBusy;
      html += LWA.opBtn(
        id,
        "update-from-git",
        "从源更新",
        gitUpdateBusy,
        gitUpdateBusy
          ? "实例正在构建/流转，暂时不能更新"
          : "探测 GitHub 远端，有新提交时原地更新（无变更不重建）"
      );
    }
    if (canCancelBuild || effective === "cancelling") {
      html += LWA.opBtn(
        id,
        "cancel-build",
        effective === "cancelling" ? "取消中…" : "取消构建",
        effective === "cancelling",
        effective === "cancelling"
          ? "正在终止构建进程树"
          : "取消排队或进行中的构建（不删缓存/镜像/用户数据）"
      );
    }
    // IMP-035：所有实例显示删除入口（不再仅 redundant）
    html += LWA.opBtn(
      id,
      "remove",
      "删除",
      removeBusy,
      removeBusy
        ? "实例正在启停/构建，暂时不能删除"
        : "移除实例（可选择仅清 registry 或彻底删除项目文件）"
    );
    return html;
  };

  // ---- 整行 HTML（Vue 组件用 v-html 渲染，保证与原生版本输出一致）----

  LWA.networkBadgesHtml = function (badges) {
    if (!Array.isArray(badges) || !badges.length) return "";
    return (
      '<span class="network-badges">' +
      badges
        .map(function (b) {
          if (!b || !b.label) return "";
          var cls = "network-badge" + (b.tone ? " network-badge-" + b.tone : "");
          return (
            '<span class="' +
            LWA.esc(cls) +
            '"' +
            (b.title ? ' title="' + LWA.esc(b.title) + '"' : "") +
            ">" +
            LWA.esc(b.label) +
            "</span>"
          );
        })
        .join(" ") +
      "</span>"
    );
  };

  // network 由 app.js 的 visibilityRowOptions 生成：共用一份状态和一组
  // network-private / network-public / network-revoke 按钮。
  //   { privateReason, publicReason, revokeOnly, compact, badges, address }
  // 列序遵循「基础与技术方案 → 网络访问 → 操作」，不显示「期望」与「资源」列（详情抽屉保留）：
  // compact=true：徽章与按钮在名称下方，共 11 列（名称·状态·形态·族·运行层·技术栈·访问地址·端口·浏览量·更新时间·操作）。
  // compact=false：在「访问地址」与「端口」间增加独立「网络范围」列，共 12 列。
  LWA.updatedAtHtml = function (value) {
    var text = LWA.formatLocalDateTime(value);
    var m = /^(.+?)(\(UTC[^)]*\))$/.exec(text);
    if (!m) return LWA.esc(text);
    return (
      '<span class="updated-lines">' +
      '<span class="updated-main">' + LWA.esc(m[1].trim()) + "</span>" +
      '<span class="updated-tz">' + LWA.esc(m[2]) + "</span>" +
      "</span>"
    );
  };

  LWA.rowHtml = function (i, pageviewMap, addressMode, tailscaleIp, network) {
    var effectiveStatus = LWA.resolveInstanceStatus(i);
    var classes = [];
    if (effectiveStatus === "failed") classes.push("row-failed");
    else if (effectiveStatus === "pending") classes.push("row-pending");
    else if (effectiveStatus === "gateway_down" || effectiveStatus === "config_invalid")
      classes.push("row-warn");
    if (i.redundant) classes.push("row-redundant");
    var rowClass = classes.join(" ");
    var displayName = LWA.esc(i.name || i.id);
    var compact = network ? !!network.compact : true;
    var mode = addressMode === "tailscale"
      ? "tailscale"
      : (addressMode === "public" ? "public" : "lan");
    var addressState =
      network && network.address ? network.address[mode] || null : null;
    var badgesHtml = network ? LWA.networkBadgesHtml(network.badges) : "";
    var networkButtons = "";
    if (network) {
      var id = LWA.esc(i.id);
      networkButtons = '<span class="network-ops">' +
        LWA.opBtn(id, "network-private", "私网设置", !!network.privateReason,
          "实例私网设置 · " + (network.privateReason || i.id)) +
        LWA.opBtn(id, "network-public", "公网发布", !!network.publicReason,
          "实例公网发布 · " + (network.publicReason || i.id)) +
        (network.revokeOnly ? LWA.opBtn(id, "network-revoke", "撤回公网", false,
          "撤回公网 · " + i.id) : "") +
        "</span>";
    }
    var networkBlock = network
      ? (badgesHtml ? '<div class="network-badges-row">' + badgesHtml + "</div>" : "") +
        networkButtons
      : "";
    var failNote = LWA.lastOpFailureNote(i);
    var nameCell =
      '<td class="cell-name">' +
      '<button type="button" class="cell-name-btn" data-detail="' +
      LWA.esc(i.id) +
      '" aria-label="查看 ' +
      displayName +
      ' 详情" title="' +
      displayName +
      '">' +
      displayName +
      (i.redundant
        ? ' <span class="redundant-badge" title="冗余：与同源 zip 的更早实例重复（每组保留最早导入者）。如两份是有意部署（不同别名各服务一份），忽略即可；否则可用「批量删除冗余」清理，携带独立配置（别名 / buildEnv）的实例会自动跳过">冗余</span>'
        : "") +
      (failNote
        ? ' <span class="op-fail-badge" title="' + LWA.esc(failNote.title) + '">' +
          LWA.esc(failNote.label) + "</span>"
        : "") +
      "</button>" + (compact ? networkBlock : "") + "</td>";
    var statusCell =
      '<td class="cell-status">' +
      LWA.badgeHtml(effectiveStatus, LWA.statusBadgeTitle(i)) +
      "</td>";
    var techCells =
      '<td class="cell-muted">' + LWA.esc(i.servingMode || "—") + "</td>" +
      "<td>" + LWA.esc(i.kind || "—") + "</td>" +
      '<td class="cell-muted">' + LWA.esc(i.runtime || "—") + "</td>" +
      "<td>" + LWA.stackHtml(i.stack, i.database) + "</td>";
    var addressCell = '<td class="cell-url">' + LWA.urlHtml(i, addressMode, tailscaleIp, addressState) + "</td>";
    var networkCell = compact ? "" : '<td class="cell-net">' + networkBlock + "</td>";
    var tailCells =
      "<td>" + LWA.pageviewHtml(i, pageviewMap) + "</td>" +
      '<td class="cell-muted cell-updated">' + LWA.updatedAtHtml(i.updatedAt) + "</td>" +
      '<td class="col-ops"><div class="ops">' + LWA.opsHtml(i) + "</div></td>";
    return (
      '<tr class="' + rowClass + '">' +
      nameCell + statusCell + techCells + networkCell + addressCell + tailCells +
      "</tr>"
    );
  };

  // ---- 筛选（纯函数：filters 由调用方注入，Vue 传响应式状态）----

  LWA.applyFilters = function (rows, filters) {
    filters = filters || {};
    var search = (filters.search || "").trim().toLowerCase();
    var status = filters.status || "";
    var form = filters.form || "";
    var filterPending = !!filters.pending;
    var filterRedundant = !!filters.redundant;
    return rows.filter(function (i) {
      var effectiveStatus = LWA.resolveInstanceStatus(i);
      if (status && effectiveStatus !== status) return false;
      if (form && i.servingMode !== form) return false;
      if (filterPending && !LWA.isActionableStatus(effectiveStatus)) return false;
      if (filterRedundant && !i.redundant) return false;
      if (search) {
        var hay = [
          i.name || "",
          i.id || "",
          i.kind || "",
          i.runtime || "",
          i.servingMode || "",
          (i.stack && i.stack.join(" ")) || "",
          i.routeHost || "",
        ]
          .join(" ")
          .toLowerCase();
        if (hay.indexOf(search) === -1) return false;
      }
      return true;
    });
  };

  // 管理页展示：剥掉 [ZIP_IMPORT_ERROR] 等 LwaError 前缀（code 已在 JSON 里）
  LWA.friendlyApiMessage = function (msg) {
    if (msg == null) return "";
    var text = String(msg);
    return text.replace(/^\[[A-Z][A-Z0-9_]*\]\s*/, "");
  };

  // IMP-051.b：文件夹导入结果文案（识别失败勿冒充成功）
  LWA.describeFolderImportOutcome = function (data) {
    return LWA._describeImportOutcome(data, {
      successPrefix: "已从文件夹导入：",
      pendingToast: "未能识别为可部署项目：",
      pendingHint:
        "常见原因：只选了 src/ 源码子目录——请改选项目根或 dist/，并删除待识别实例后重试。",
      pendingError:
        "未能识别该目录。请选择含 index.html / package.json / dist 的目录（不要只选 src/）。已创建的待识别实例可在列表中删除。",
    });
  };

  // IMP-065（065.24）：GitHub 导入结果文案（与 folder 同一 pending/成功护栏：
  // 真·未识别 status=pending 才报错；autoStart.action=pending 是成功——
  // 识别成功但档位 medium/heavy 不自动启动，不得误报「未能识别」）
  LWA.describeGitImportOutcome = function (data) {
    return LWA._describeImportOutcome(data, {
      successPrefix: "已从 GitHub 导入：",
      pendingToast: "未能识别为可部署项目：",
      pendingHint:
        "常见原因：仓库根没有可部署内容（只有文档/脚本），或 --subdir 指到了源码子目录（如 src/）。请删除待识别实例后，改用项目根目录或正确子目录重试。",
      pendingError:
        "未能识别该仓库。请确认仓库含 index.html / package.json / 可构建前端（子目录用「子目录」字段指定，不要指向 src/）。已创建的待识别实例可在列表中删除。",
    });
  };

  // 两种导入对话框共用的结果判定（BUG-449：仅 status=pending 才算未识别）
  LWA._describeImportOutcome = function (data, labels) {
    data = data || {};
    var id =
      data.instanceId ||
      (data.instance && (data.instance.id || data.instance.name)) ||
      "";
    var auto = data.autoStart || {};
    var status = (data.instance && data.instance.status) || "";
    // 只有 status=pending 才是真·未识别。autoStart.action="pending" 还覆盖
    // 「识别成功但档位 medium/heavy 不自动启动」——那种实例是 stopped 可启动的，
    // 绝不能报成「未能识别/请删除重试」（BUG-449）。
    if (status === "pending") {
      var note = auto.note || "未能识别项目类型";
      return {
        ok: false,
        toastKind: "error",
        toast: labels.pendingToast + note + "（实例 " + id + " 为待识别，无法启动）。" + labels.pendingHint,
        keepOpen: true,
        error: labels.pendingError,
      };
    }
    if (auto.action === "pending") {
      // 识别成功但资源档位较高，未自动启动：如实告知，可手动启动
      return {
        ok: true,
        toastKind: "success",
        toast:
          labels.successPrefix + id + "（" +
          (auto.note || "未自动启动，可在列表中手动启动") +
          "）",
        keepOpen: false,
        error: "",
      };
    }
    return {
      ok: true,
      toastKind: "success",
      toast: labels.successPrefix + id,
      keepOpen: false,
      error: "",
    };
  };

  // IMP-065（065.23）：git 源 errorKind 闭集 → 人话提示。
  // 未知 kind 走通用失败文案，不说「地址无效」（065.p）。
  LWA.gitErrorKindMessages = {
    invalid_url:
      "仓库地址无效：请使用 https://github.com/<owner>/<repo> 形式的仓库根地址（网页地址 /tree/、/blob/ 需改用「分支/标签」与「子目录」字段）",
    host_not_allowed:
      "仅支持 GitHub（github.com）仓库：请检查地址是否为 github.com 本站，且未带非 443 端口",
    userinfo_forbidden:
      "地址不能包含用户名/密码：私有仓凭据请配置在 LWA 宿主机的 git credential helper（不是这台浏览器所在的机器）",
    git_missing:
      "LWA 所在机器未安装 git：请在宿主机安装 git 后重试（zip / 文件夹导入不受影响）",
    remote_unreachable:
      "远端仓库不可达：请检查网络/代理（如需代理，在 LWA 宿主机配置 https_proxy 或 git http.proxy）；私有仓需宿主机已配置访问凭据",
    ref_not_found: "远端不存在该分支/标签：请核对「分支/标签」填写",
    clone_timeout: "克隆超时：仓库过大或网络过慢，请稍后重试",
    size_exceeded: "仓库超过 2 GiB 体积上限，无法导入",
    source_mismatch:
      "传入的仓库与该实例关联的仓库不一致：如需更换来源，请删除实例后重新导入",
  };

  LWA.describeGitError = function (err) {
    if (!err) return "";
    var kind =
      (err.detail && err.detail.kind) || err.kind || "";
    if (kind && LWA.gitErrorKindMessages[kind]) {
      return LWA.gitErrorKindMessages[kind];
    }
    // 未知 kind：通用失败，不冒充「地址无效」
    return err.message || "GitHub 导入失败，请稍后重试";
  };

  // ---- 导出 ----

  if (typeof window !== "undefined") {
    window.LWA = LWA;
    if (window.__LWA_TEST_HOOKS__) {
      window.__LWA_TEST_HOOKS__.formatLocalDateTime = LWA.formatLocalDateTime;
      window.__LWA_TEST_HOOKS__.updatedAtHtml = LWA.updatedAtHtml;
      window.__LWA_TEST_HOOKS__.statusLabel = LWA.statusLabel;
      window.__LWA_TEST_HOOKS__.resolveInstanceStatus = LWA.resolveInstanceStatus;
      window.__LWA_TEST_HOOKS__.statusBadgeTitle = LWA.statusBadgeTitle;
      window.__LWA_TEST_HOOKS__.isTransitionalStatus = LWA.isTransitionalStatus;
      window.__LWA_TEST_HOOKS__.badgeHtml = LWA.badgeHtml;
      window.__LWA_TEST_HOOKS__.isActionableStatus = LWA.isActionableStatus;
      window.__LWA_TEST_HOOKS__.applyFilters = LWA.applyFilters;
      window.__LWA_TEST_HOOKS__.opsHtml = LWA.opsHtml;
      window.__LWA_TEST_HOOKS__.urlHtml = LWA.urlHtml;
      window.__LWA_TEST_HOOKS__.privateEntryUrl = LWA.privateEntryUrl;
      window.__LWA_TEST_HOOKS__.privateAddressState = LWA.privateAddressState;
      window.__LWA_TEST_HOOKS__.httpShareInfo = LWA.httpShareInfo;
      window.__LWA_TEST_HOOKS__.httpShareLineHtml = LWA.httpShareLineHtml;
      window.__LWA_TEST_HOOKS__.publicAddressState = LWA.publicAddressState;
      window.__LWA_TEST_HOOKS__.privateAddressLabel = LWA.privateAddressLabel;
      window.__LWA_TEST_HOOKS__.networkBadgesHtml = LWA.networkBadgesHtml;
      window.__LWA_TEST_HOOKS__.rowHtml = LWA.rowHtml;
      window.__LWA_TEST_HOOKS__.pageviewHtml = LWA.pageviewHtml;
      window.__LWA_TEST_HOOKS__.sourceLabel = LWA.sourceLabel;
      window.__LWA_TEST_HOOKS__.canSubmitRemove = LWA.canSubmitRemove;
      window.__LWA_TEST_HOOKS__.shouldElevateRemoveForce = LWA.shouldElevateRemoveForce;
      window.__LWA_TEST_HOOKS__.buildRemoveQuery = LWA.buildRemoveQuery;
      window.__LWA_TEST_HOOKS__.describeFolderImportOutcome =
        LWA.describeFolderImportOutcome;
      window.__LWA_TEST_HOOKS__.describeGitImportOutcome =
        LWA.describeGitImportOutcome;
      window.__LWA_TEST_HOOKS__.describeGitError = LWA.describeGitError;
      window.__LWA_TEST_HOOKS__.friendlyApiMessage = LWA.friendlyApiMessage;
      window.__LWA_TEST_HOOKS__.operationChipHtml = LWA.operationChipHtml;
      window.__LWA_TEST_HOOKS__.operationSummaryText = LWA.operationSummaryText;
    }
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = LWA;
  }
})();
