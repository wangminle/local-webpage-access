/* Local Webpage Access Manager — Vue 3 前端（DEV-046）。

通过 importmap 以 ESM 引入 Vue 3（无 npm build），把原生 app.js 重写为
响应式组件：状态/轮询/弹窗由 Vue 管理，表格行仍复用 helpers.js 的纯函数
（``window.LWA.rowHtml``）经 ``v-html`` 渲染，保证输出与原生版本逐字节一致，
降低迁移期视觉回归风险。

依赖注入（``createManagerApp(vue, deps)``）：``vue.createApp`` 由 importmap 提供；
``deps`` 注入 document/fetch/location 等宿主能力，使本工厂可在 Node vm 中用
桩对象构造（不真正挂载），用于冒烟测试（见 test_manager_static_app.py）。
真正挂载由 boot.js 完成。 */

(function () {
  "use strict";

  var POLL_MS = 15000;
  var TOKEN_KEY = "lwa-token";

  function createManagerApp(vue, deps) {
    var LWA = (typeof window !== "undefined" && window.LWA) || {};
    deps = deps || {};
    var doc = deps.document || (typeof document !== "undefined" ? document : null);
    var fetchFn = deps.fetch || (typeof fetch !== "undefined" ? fetch : null);
    var loc = deps.location || (typeof location !== "undefined" ? location : null);
    var storage =
      deps.sessionStorage ||
      (typeof sessionStorage !== "undefined" ? sessionStorage : null);
    var historyObj = deps.history || (typeof history !== "undefined" ? history : null);
    var setIntervalFn = deps.setInterval || (typeof setInterval !== "undefined" ? setInterval : function () { return 0; });
    var setTimeoutFn = deps.setTimeout || (typeof setTimeout !== "undefined" ? setTimeout : function (fn) { fn(); });
    var clearTimeoutFn = deps.clearTimeout || (typeof clearTimeout !== "undefined" ? clearTimeout : function () {});
    var clearIntervalFn = deps.clearInterval || (typeof clearInterval !== "undefined" ? clearInterval : function () {});
    var URLSearchParamsCtor =
      deps.URLSearchParams ||
      (typeof URLSearchParams !== "undefined" ? URLSearchParams : null);

    var nowFn = deps.now || function () { return typeof performance !== "undefined" ? performance.now() : Date.now(); };

    // ---- token ----

    function isLocalhostAccess() {
      if (!loc) return true;
      var h = loc.hostname;
      // 后端 _is_loopback_host 认整个 127.0.0.0/8 与 ::1；前端须对齐，
      // 否则会对本机访问多要一次 token（BUG-289）。
      if (h === "localhost" || h === "[::1]" || h === "::1") return true;
      return /^127\.\d+\.\d+\.\d+$/.test(h);
    }

    function getToken() {
      var stored = storage ? storage.getItem(TOKEN_KEY) : null;
      if (stored) return stored;
      if (loc && URLSearchParamsCtor) {
        var params = new URLSearchParamsCtor(loc.search);
        var fromUrl = params.get("token");
        if (fromUrl) {
          if (storage) storage.setItem(TOKEN_KEY, fromUrl);
          params.delete("token");
          var clean = params.toString();
          if (historyObj) {
            historyObj.replaceState(
              null,
              "",
              loc.pathname + (clean ? "?" + clean : "")
            );
          }
          return fromUrl;
        }
      }
      return null;
    }

    // ---- API ----

    function apiFetch(self, path, opts) {
      opts = opts || {};
      opts.headers = opts.headers || {};
      var token = getToken();
      if (token) opts.headers["Authorization"] = "Bearer " + token;
      // BUG-457：带 JSON body 的 POST 须声明 Content-Type，否则浏览器默认
      // text/plain，FastAPI 校验失败返回 422 Unprocessable Content（「从源更新」等）。
      if (
        opts.body != null &&
        opts.body !== "" &&
        !opts.headers["Content-Type"] &&
        !opts.headers["content-type"]
      ) {
        opts.headers["Content-Type"] = "application/json";
      }
      return fetchFn(path, opts).then(function (resp) {
        if (resp.status === 401) {
          if (isLocalhostAccess()) throw new Error("unauthorized");
          if (storage) storage.removeItem(TOKEN_KEY);
          // IMP-046：提示可能因 token 自动轮换导致旧 token 失效
          self.toast("token 无效或已过期（可能已自动轮换），请重新输入", "error");
          // 评审-组9#3：401 后停轮询，避免 15s×3 重复 401/toast 刷屏；
          // submitToken 成功后 bootstrap 会重建定时器。
          if (self._timer) { clearIntervalFn(self._timer); self._timer = null; }
          setTimeoutFn(function () {
            self.requireToken();
          }, 800);
          throw new Error("unauthorized");
        }
        if (!resp.ok) {
          return resp.json().then(
            function (body) {
              var raw = extractApiErrorMessage(body, resp.statusText);
              var err = new Error(LWA.friendlyApiMessage(raw));
              err.code = (body && body.error && body.error.code) || "";
              // IMP-065：透出 error.detail（git 源闭集 errorKind 在 detail.kind）
              err.detail = (body && body.error && body.error.detail) || null;
              err.status = resp.status;
              throw err;
            },
            function () {
              var err = new Error(resp.statusText);
              err.code = "";
              err.status = resp.status;
              throw err;
            }
          );
        }
        return resp.json();
      });
    }

    // BUG-457：兼容 LWA {error.message} 与 FastAPI {detail:[…]} / {detail:"…"}
    function extractApiErrorMessage(body, statusText) {
      if (body && body.error && body.error.message) return body.error.message;
      if (body && body.detail != null) {
        if (typeof body.detail === "string") return body.detail;
        if (Array.isArray(body.detail) && body.detail.length) {
          var first = body.detail[0];
          if (typeof first === "string") return first;
          if (first && first.msg) return String(first.msg);
        }
      }
      return statusText || "请求失败";
    }

    // BUG-289：把 apiFetch 抛出的错误转成一句用户能看懂的中文。
    function loadErrorText(e) {
      var status = e && e.status;
      var detail = (e && e.message) || "未知错误";
      if (status) return "加载失败（HTTP " + status + "）：" + detail;
      return "加载失败：" + detail + "（请检查管理服务是否在运行）";
    }

    // ---- S2-09 / BUG-751：乐观并发 ----

    // 生命周期操作 URL 携带列表快照里的 revision（expectedRevision 查询参数）。
    // revision 缺失/非有限数时不携带，保持对旧后端的兼容。
    function opUrlWithRevision(id, op, revision) {
      var base = "/api/instances/" + encodeURIComponent(id) + "/" + op;
      if (typeof revision === "number" && isFinite(revision)) {
        return base + "?expectedRevision=" + revision;
      }
      return base;
    }

    // update 类操作把 revision 放进 JSON body（键存在才携带，null/undefined 不带）。
    function bodyWithRevision(body, revision) {
      var out = {};
      if (body) {
        for (var k in body) out[k] = body[k];
      }
      if (typeof revision === "number" && isFinite(revision)) {
        out.expectedRevision = revision;
      }
      return out;
    }

    // 409 revision_conflict：实例在列表快照之后已被其它通道更新
    function isRevisionConflict(e) {
      return !!(e && e.code === "revision_conflict");
    }

    // 操作类请求的统一错误出口：revision 冲突给固定提示并刷新列表，
    // 其余错误透传人话消息。prefix 形如「正在」+opLabel(op)。
    function opErrorToast(self, prefix, e) {
      if (isRevisionConflict(e)) {
        self.toast("实例已被其他操作更新，请刷新后重试", "error");
        self.refresh();
        return;
      }
      self.toast(prefix + "失败：" + e.message, "error");
    }

    // ---- 详情/弹窗渲染辅助（HTML 字符串，经 v-html 注入）----

    function section(title, content) {
      return (
        '<div class="detail-section"><h3>' +
        LWA.esc(title) +
        "</h3>" +
        content +
        "</div>"
      );
    }

    function kvList(obj, pairs) {
      var dl = '<dl class="detail-kv">';
      pairs.forEach(function (p) {
        var key = p[0];
        var label = p[1];
        var val = obj ? obj[key] : null;
        if (val === null || val === undefined || val === "") val = "—";
        else if (LWA.isDateTimeKey(key)) val = LWA.formatLocalDateTime(val);
        else if (key === "lanObservation" && typeof val === "object") {
          val = [val.vantage, val.protocol, val.evidence, val.statusCode, val.observedAt, val.url]
            .filter(function (part) { return part !== undefined && part !== null && part !== ""; })
            .join(" ");
        }
        dl += "<dt>" + LWA.esc(label) + "</dt><dd>" + LWA.esc(String(val)) + "</dd>";
      });
      return dl + "</dl>";
    }

    var opLabels = {
      start: "启动",
      stop: "停止",
      restart: "重启",
      rebuild: "重建",
      "cancel-build": "取消构建",
      recover: "恢复",
      remove: "删除",
    };
    function opLabel(op) {
      return opLabels[op] || op;
    }

    function sourceInfoHtml(inst) {
      if (inst.sourceKind === "git") {
        var html = '<dl class="detail-kv">';
        html += "<dt>来源类型</dt><dd>GitHub 仓库</dd>";
        if (inst.sourceGitUrl) {
          html += '<dt>仓库地址</dt><dd class="detail-path" title="' +
            LWA.esc(inst.sourceGitUrl) + '">' +
            LWA.esc(inst.sourceGitUrl) + "</dd>";
        }
        var refParts = [];
        if (inst.sourceGitRef) {
          // CHK-239 low-3：refKind 区分 分支/tag 展示
          var kindLabel = inst.sourceGitRefKind === "tag" ? "tag " : "";
          refParts.push(kindLabel + LWA.esc(inst.sourceGitRef));
        }
        if (inst.sourceGitCommit) {
          refParts.push("@" + LWA.esc(String(inst.sourceGitCommit).slice(0, 8)));
        }
        if (refParts.length) {
          html += "<dt>分支/标签</dt><dd>" + refParts.join(" ") + "</dd>";
        }
        if (inst.sourceGitSubdir) {
          html += "<dt>子目录</dt><dd>" + LWA.esc(inst.sourceGitSubdir) + "</dd>";
        }
        return html + "</dl>";
      }
      if (inst.sourceKind !== "folder") return "";
      var html = '<dl class="detail-kv">';
      html += "<dt>来源类型</dt><dd>本机文件夹</dd>";
      if (inst.sourceDirPath) {
        html += '<dt>关联目录</dt><dd class="detail-path" title="' +
          LWA.esc(inst.sourceDirPath) + '">' +
          LWA.esc(inst.sourceDirPath) + "</dd>";
      }
      return html + "</dl>";
    }

    function renderDetailHtml(data, addressMode, tailscaleIp) {
      var inst = data.instance || {};
      var manifest = data.manifest || {};
      var privateScopes = Array.isArray(inst.visibilityPrivateScopes)
        ? inst.visibilityPrivateScopes : null;
      var allowTailscale = !privateScopes || privateScopes.indexOf("tailscale") >= 0;
      var routeUrl = addressMode === "tailscale"
        ? (allowTailscale ? LWA.tailscaleUrl(inst.routeUrl, tailscaleIp) : "")
        : inst.routeUrl;
      var html = "";
      if (data.devServerWarning) {
        html += '<div class="remove-dialog-warn dev-server-fallback-alert" role="alert">' +
          '<strong>开发服务器 fallback（IMP-066）</strong><br>' +
          LWA.esc(data.devServerWarning) + "</div>";
      }
      html += section(
        "基本信息",
        kvList(inst, [
          ["id", "ID"], ["name", "名称"], ["status", "状态"],
          ["desiredState", "期望状态"], ["kind", "技术族"], ["runtime", "运行层"],
          ["lanUrl", "访问地址"], ["hostLanUrl", "局域网候选"], ["hostLanIp", "Windows 局域网 IP"],
          ["lanReachability", "地址范围"], ["lanExposure", "暴露状态"],
          ["lanObservation", "外部观测"], ["lanObservationStale", "观测已失效"],
          ["windowsListening", "Windows 监听"],
          ["accessScopeNote", "网络说明"], ["wslNetworkMode", "WSL 网络模式"],
          ["hostPort", "宿主端口"], ["internalPort", "内部端口"],
          ["portMappingLabel", "端口映射"], ["routeHost", "路径别名"],
          ["routeUrl", "路径入口"], ["lastError", "最近错误"],
          ["reconcileCircuit", "构建熔断"],
          ["observedState", "观测状态"], ["runtimeAccess", "运行时访问"],
          ["observationError", "观测错误"], ["lastTrustedState", "最后可信状态"],
          ["lastHealthCheckAt", "最近健康检查"], ["updatedAt", "更新时间"],
        ]) +
          (inst.lastOperation
            ? '<div class="detail-kv"><dt>最近操作</dt><dd>' +
              LWA.esc(LWA.operationSummaryText(inst.lastOperation)) +
              "</dd></div>"
            : "") +
          sourceInfoHtml(inst)
      );
      if (manifest && !manifest._error) {
        html += section(
          "local-web.json 摘要",
          kvList(manifest, [
            ["id", "ID"], ["name", "名称"], ["version", "版本"], ["kind", "技术族"],
            ["runtime", "运行层"], ["servingMode", "服务模式"], ["resourceProfile", "资源档位"],
          ]) +
            (manifest.stack && manifest.stack.length
              ? '<div class="detail-kv"><dt>技术栈</dt><dd>' +
                manifest.stack.map(LWA.esc).join("、 ") +
                "</dd></div>"
              : "")
        );
        if (manifest.container) {
          html += section(
            "容器配置",
            kvList(manifest.container, [
              ["image", "镜像"], ["hostPort", "宿主端口"], ["internalPort", "内部端口"],
            ])
          );
          html += section(
            "环境配置",
            '<p class="detail-hint">LWA 生成的 <code>.env</code> 会在 start/rebuild 时重生成；业务密钥请写入实例目录下的 <code>.env.local</code>（权限 0600），不会被覆盖。</p>' +
              '<p class="detail-hint">导入时源目录中的 <code>.env</code> <strong>不会</strong>进入镜像或工作区；若需保留其中的业务键，请手动迁移到 <code>.env.local</code> 后再启动。</p>' +
              '<p class="detail-hint">CLI：<code>lwa probe show/set/reset &lt;id&gt;</code> 可管理就绪探针；列表操作区「验证探针」可在线编辑。</p>'
          );
        }
        if (manifest.static) {
          html += section(
            "静态配置",
            kvList(manifest.static, [
              ["root", "根目录"], ["gateway", "网关"], ["hostPort", "宿主端口"],
              ["routeMode", "路由模式"], ["routeHost", "路径别名"],
            ])
          );
        }
      }
      if (inst.runtime === "shared-static" && !inst.routeHost) {
        html += section(
          "路径别名",
          '<p class="detail-hint">当前未启用路径别名，仅可通过宿主端口访问。</p>' +
            '<p class="detail-hint">可在列表操作区点击「路径别名」设置，或导入时在 CLI 指定：<code>lwa import inbox/foo.zip --path-alias my-slug</code></p>'
        );
      } else if (inst.routeHost) {
        var guardLine = "";
        if (inst.aliasGuardResult) {
          guardLine =
            '<p class="detail-hint">别名守卫：<code>' +
            LWA.esc(inst.aliasGuardResult) + "</code>" +
            (inst.aliasGuardCheckedAt
              ? "（检查于 " + LWA.esc(LWA.formatLocalDateTime(inst.aliasGuardCheckedAt)) + "）"
              : "") +
            (inst.aliasGuardError
              ? '<br><span class="cell-muted">' + LWA.esc(inst.aliasGuardError) + "</span>"
              : "") +
            (inst.aliasProbeCoverage
              ? '<br><span class="cell-muted">采样覆盖：' +
                (inst.aliasProbeCoverage.checked || 0) + "/" +
                (inst.aliasProbeCoverage.found || 0) +
                (inst.aliasProbeCoverage.truncated ? "（有截断）" : "") +
                "，外部引用跳过 " + (inst.aliasProbeCoverage.skippedExternal || 0) + " 条</span>"
              : "") +
            "</p>";
        }
        html += section(
          "路径别名",
          '<p class="detail-hint">已启用 <code>/' +
            LWA.esc(inst.routeHost) +
            "/</code>" +
            (routeUrl
              ? ' · <a href="' + LWA.esc(routeUrl) +
                '" target="_blank" rel="noopener">打开路径入口</a>'
              : "") +
            "</p>" +
            guardLine +
            '<p class="detail-hint cell-muted">可在操作区「路径别名」在线修改；原地更新 zip 会保留当前别名。</p>'
        );
      }
      if (data.versions) {
        // S3-01：版本留档面板（容器实例）；回滚按钮经 onDrawerClick 事件委托处理
        var vrows = data.versions.versions || [];
        var vhtml;
        if (!vrows.length) {
          vhtml =
            '<p class="detail-hint">暂无留档版本——成功部署容器实例后自动产生' +
            "（保留最近 " + LWA.esc(String(data.versions.retention)) + " 个）。</p>";
        } else {
          vhtml =
            '<table class="pv-recent"><thead><tr><th>构建</th><th>时间</th>' +
            "<th>源码哈希</th><th>镜像</th><th>结果</th><th></th></tr></thead><tbody>" +
            vrows.map(function (v) {
              var when = LWA.formatLocalDateTime(v.finishedAt || v.startedAt);
              var present = v.imagePresent ? "在" : "已清理";
              var canRollback = v.imagePresent && v.status === "success" && !v.inUse;
              var action = v.inUse
                ? '<span class="cell-muted">在用</span>'
                : canRollback
                  ? '<button class="btn btn-sm" type="button" data-rollback-build="' +
                    v.id + '">回滚</button>'
                  : '<span class="cell-muted">—</span>';
              return (
                "<tr><td>#" + v.id + "</td><td>" + LWA.esc(when) +
                '</td><td><code>' + LWA.esc((v.sourceHash || "-").slice(0, 12)) +
                "</code></td><td>" + present + "</td><td>" + LWA.esc(v.status || "?") +
                "</td><td>" + action + "</td></tr>"
              );
            }).join("") + "</tbody></table>";
          vhtml +=
            '<p class="detail-hint cell-muted">保留最近 ' +
            LWA.esc(String(data.versions.retention)) + " 个版本，合计占用 " +
            LWA.fmtBytes(data.versions.diskUsageBytes) + "。" +
            LWA.esc(data.versions.scopeNote || "") + "</p>";
        }
        html += section("版本", vhtml);
      }
      if (data.timeline && data.timeline.items && data.timeline.items.length) {
        // S3-04：最近操作（事件 / 构建 / 最近操作态合并，标注发起方来源）
        html += section(
          "最近操作",
          '<ul class="detail-events">' +
            data.timeline.items.slice(0, 12).map(function (t) {
              var st = t.status ? " · " + LWA.esc(t.status) : "";
              var dur = t.durationSeconds != null ? " · 耗时 " + t.durationSeconds + "s" : "";
              return (
                "<li><time>" + LWA.esc(LWA.formatLocalDateTime(t.at)) + "</time> " +
                '<span class="cell-muted">[' + LWA.esc(t.source || "unknown") + "]</span> " +
                LWA.esc(t.type || "") + st + dur +
                (t.message ? " — " + LWA.esc(t.message) : "") +
                "</li>"
              );
            }).join("") +
            "</ul>" +
            '<p class="detail-hint cell-muted">完整时间线：<code>lwa logs &lt;id&gt; --timeline</code></p>'
        );
      }
      if (data.builds && data.builds.length) {
        html += section(
          "构建记录",
          '<ul class="detail-events">' +
            data.builds.slice(0, 8).map(function (b) {
              return (
                "<li><time>" +
                LWA.esc(LWA.formatLocalDateTime(b.startedAt || b.started_at)) +
                "</time>" + LWA.esc(b.status || "") +
                (b.errorSummary || b.error_summary
                  ? " — " + LWA.esc(b.errorSummary || b.error_summary) : "") +
                "</li>"
              );
            }).join("") + "</ul>"
        );
      }
      if (data.events && data.events.length) {
        html += section(
          "最近事件",
          '<ul class="detail-events">' +
            data.events.slice(0, 15).map(function (ev) {
              return (
                "<li><time>" +
                LWA.esc(LWA.formatLocalDateTime(ev.createdAt || ev.created_at)) +
                "</time>[" + LWA.esc(ev.eventType || ev.event_type || "") + "] " +
                LWA.esc(ev.message || "") + "</li>"
              );
            }).join("") + "</ul>"
        );
      }
      return html;
    }

    function renderPageviewHtml(id, data, pv) {
      var byDay = data.byDay || [];
      var recent = data.recent || [];
      var ipList = data.uniqueIpList || [];
      var total = (pv && pv.hits) || byDay.reduce(function (a, d) { return a + (d.hits || 0); }, 0);
      var ipCount = (pv && pv.uniqueIps) || ipList.length;
      var ipDetails =
        '<details class="ip-list"><summary>' + Number(ipCount).toLocaleString() + " 个</summary>" +
        '<div class="ip-list-panel">';
      if (ipList.length) {
        ipDetails += "<ul>" +
          ipList
            .map(function (it) {
              var cls = it.local ? "ip-local" : "";
              var badge = it.local ? ' <em class="ip-badge">本机</em>' : "";
              return (
                '<li class="' +
                cls +
                '"><span class="ip-addr">' +
                LWA.esc(it.ip || "") +
                badge +
                '</span><span class="ip-meta">' +
                Number(it.count || 0).toLocaleString() +
                " 次 · " +
                LWA.esc(LWA.formatLocalDateTime(it.lastSeen)) +
                "</span></li>"
              );
            })
            .join("") +
          "</ul>";
      } else {
        ipDetails += '<p class="cell-muted">暂无</p>';
      }
      ipDetails += "</div></details>";
      var html = "";
      html += section(
        "概要",
        '<dl class="detail-kv">' +
          "<dt>累计访问</dt><dd>" + Number(total).toLocaleString() + " 次</dd>" +
          "<dt>独立 IP</dt><dd>" + ipDetails + "</dd>" +
          "<dt>数据来源</dt><dd>" + LWA.esc(LWA.sourceLabel((pv && pv.source) || data.source)) + "</dd>" +
          "<dt>最近访问</dt><dd>" + LWA.esc(LWA.formatLocalDateTime(pv && pv.lastSeen)) + "</dd>" +
          "</dl>"
      );
      if (byDay.length) {
        var maxHits = Math.max.apply(null, byDay.map(function (d) { return d.hits; }));
        html += section(
          "按天分布（近 30 天）",
          '<ul class="pv-bars">' +
            byDay.map(function (d) {
              var pct = maxHits ? Math.round((d.hits / maxHits) * 100) : 0;
              return (
                '<li><span class="pv-day">' + LWA.esc(d.day) +
                '</span><span class="pv-track"><span class="pv-fill" style="width:' +
                pct + '%"></span></span><span class="pv-num">' + d.hits + "</span></li>"
              );
            }).join("") + "</ul>"
        );
      }
      if (recent.length) {
        html += section(
          "最近命中（" + recent.length + " 条）",
          '<table class="pv-recent"><thead><tr><th>时间</th><th>方法</th><th>路径</th><th>状态</th><th>来源 IP</th></tr></thead><tbody>' +
            recent.map(function (r) {
              return (
                "<tr><td>" + LWA.esc(LWA.formatLocalDateTime(r.ts)) +
                "</td><td>" + LWA.esc(r.method || "") +
                "</td><td>" + LWA.esc(r.path || "") +
                "</td><td>" + LWA.esc(String(r.status || "")) +
                "</td><td>" + LWA.esc(r.remote || "") + "</td></tr>"
              );
            }).join("") + "</tbody></table>"
        );
      } else {
        html += section("最近命中", '<p class="cell-muted">暂无明细记录。</p>');
      }
      html +=
        '<p class="detail-hint cell-muted">数据为按日志惰性统计的近似值：静态站点读网关/访问日志，'
        + "容器实例尽力解析应用 access 行。访问量统计不影响业务运行。</p>";
      return html;
    }

    // IMP-026 修订：点击 IP 面板外任意处自动收起。
    // <details> 原生只在点击 summary 时切换开合，因此在 document 上委托一次：
    // 只要命中点不在任何 .ip-list 内，就关闭所有已展开的面板。
    function closeIpListsOnOutsideClick(e) {
      var t = e.target;
      if (t && t.closest && !t.closest(".ip-list")) {
        var opened = doc ? doc.querySelectorAll(".ip-list[open]") : [];
        for (var i = 0; i < opened.length; i++) opened[i].open = false;
      }
    }

    // ---- 根组件 ----

    var root = {
      data: function () {
        return {
          version: "",
          visibility: {
            loading: false,
            error: "",
            snapshot: null,
            managerPort: 17800,
            outletEnabled: false,
            management: { scope: "local", networksText: "", preview: null, error: "" },
            defaults: { "private": [], preview: null, error: "" },
            outletPreview: null,
            outletError: "",
            instancePrivate: {},
            instanceMode: {},
            instanceHost: {},
            instancePort: {},
            instancePreview: {},
            instancePrivatePreview: {},
            instanceError: {},
            revokePreview: {},
            preflight: {},
          },
          stats: {
            counts: { total: 0, running: 0, stopped: 0, pending: 0, failed: 0, gateway_down: 0, config_invalid: 0 },
            typeDistribution: {},
            databaseCount: 0,
            portPool: { allocated: 0, total: 0, start: 0, end: 0 },
            host: {},
          },
          instances: [],
          addressMode: "lan",
          networkContext: { available: false, selectedIp: null },
          networkExpiresAt: 0,
          networkToast: { show: false, msg: "", x: 0, y: 0 },
          pageviewMap: {},
          filters: { search: "", status: "", form: "", pending: false, redundant: false },
          // BUG-289：非 401 的加载失败（5xx / 断网 / 非 JSON）也要可见，
          // 否则页面看起来「已登录但什么都没有」，与真的没有实例无法区分。
          loadError: "",
          // 弹窗/抽屉状态
          needToken: false,
          tokenInput: "",
          tokenVisible: false,
          drawer: { open: false, title: "", body: "" },
          currentDetailId: null,
          // S3-01：版本回滚二次确认弹窗（D8 范围说明）
          rollbackDialog: {
            open: false,
            instanceId: null,
            buildId: null,
            requiresConfirm: false,
            submitting: false,
            acknowledged: false,
            error: "",
          },
          logs: { open: false, title: "", category: "run", content: "", instanceId: null },
          pathAlias: { open: false, title: "", value: "", skipCompatCheck: false, error: "", instanceId: null },
          verification: {
            open: false,
            title: "",
            instanceId: null,
            loading: false,
            saving: false,
            error: "",
            disableAutoProbes: false,
            probes: [],
            inheritedProbes: [],
            effectiveProbes: [],
            newPath: "",
            newExpectedStatus: 200,
          },
          // IMP-047：文件夹源导入弹窗
          // IMP-051：picking 防连点；canPickFolder 仅 loopback
          folderImport: { open: false, sourceDir: "", name: "", pathAlias: "", error: "", submitting: false, picking: false },
          // IMP-065：GitHub 源导入弹窗（不限 loopback，065.d）
          gitImport: { open: false, url: "", ref: "", subdir: "", name: "", pathAlias: "", error: "", submitting: false },
          buildProxy: {
            open: false,
            enabled: false,
            url: "",
            network: "",
            draftEnabled: false,
            draftUrl: "",
            draftHostNetwork: false,
            error: "",
            submitting: false,
            detecting: false,
          },
          pageview: { open: false, title: "", body: "", instanceId: null },
          // IMP-035：双阶段删除模态（step 1 选范围 → step 2 输 ID；needForce 再确认）
          removeDialog: {
            open: false,
            step: 1,
            instanceId: null,
            instanceName: "",
            status: "",
            mode: "keep", // keep=仅移除(purge=false) | purge=彻底删除
            confirmId: "",
            acknowledgeIrreversible: false,
            needForce: false,
            acknowledgeForce: false,
            submitting: false,
            error: "",
          },
          // issue #31：批量删除冗余确认弹窗（列明细 + 护栏提示，替代原生 confirm）
          redundantDialog: {
            allowConfigLoss: false,
            open: false,
            submitting: false,
            error: "",
          },
          toastState: { show: false, msg: "", kind: "" },
          // C.R03：降级确认弹窗
          fallbackDialog: {
            open: false,
            instanceId: null,
            primaryFailure: "",
            candidates: [],
            submitting: false,
          },
          capability: null,
          accessRefreshing: false,
          _detailReq: 0, // 详情请求竞态令牌（旧响应到达时丢弃）
          _pageviewReq: 0,
        };
      },
      computed: {
        counts: function () {
          return (this.stats && this.stats.counts) || {};
        },
        needsRecover: function () {
          var c = this.counts;
          return (c.gateway_down || 0) + (c.config_invalid || 0);
        },
        lanStaleBanner: function () {
          var list = this.instances || [];
          var stale = list.filter(function (i) { return i.lanAddressStale; });
          if (!stale.length) return null;
          var ip = (stale[0] && stale[0].currentLanIp) || "";
          return {
            count: stale.length,
            currentLanIp: ip,
          };
        },
        wslLanBanner: function () {
          var list = this.instances || [];
          var hit = list.filter(function (i) {
            return i.lanExposure === "entry-missing" || i.lanReachability === "windows-host";
          });
          if (!hit.length) return null;
          var first = hit[0] || {};
          return {
            note: first.accessScopeNote || "WSL NAT 下当前展示地址不是局域网入口",
            hostLanIp: first.hostLanIp || "",
            missing: hit.some(function (i) { return i.lanExposure === "entry-missing"; }),
          };
        },
        capabilityBanner: function () {
          var c = this.capability;
          if (!c || !c.overall || c.overall === "ready") return null;
          var caps = c.capabilities || {};
          var reason =
            caps.managerDockerAccess === "permission_denied"
              ? "manager 无 Docker 权限"
              : caps.daemonDockerAccess === "permission_denied"
                ? "daemon 无 Docker 权限"
                : caps.caddyRuntime === "owner_mismatch"
                  ? "Caddy 所有权不匹配"
                  : c.overall === "degraded"
                    ? "能力降级"
                    : "能力未就绪";
          return {
            overall: c.overall,
            reason: reason,
            action: c.action || "执行 lwa doctor --profile full",
            profile: c.profile || "default",
          };
        },
        dockerOpsBlocked: function () {
          var c = this.capability;
          if (!c || !c.capabilities) return false;
          var caps = c.capabilities;
          return (
            caps.managerDockerAccess === "permission_denied" ||
            caps.daemonDockerAccess === "permission_denied" ||
            caps.dockerAccess === "permission_denied" ||
            caps.sessionRefreshRequired === true
          );
        },
        statPortsText: function () {
          var pp = this.stats.portPool || {};
          return (pp.allocated || 0) + " / " + (pp.total || 0) + " 已分配（" +
            (pp.start || 0) + "-" + (pp.end || 0) + "）";
        },
        statTypesText: function () {
          var t = this.stats.typeDistribution || {};
          var keys = Object.keys(t);
          if (!keys.length) return "—";
          return keys.map(function (k) { return k + " ×" + t[k]; }).join("， ");
        },
        statMemText: function () {
          var h = this.stats.host || {};
          return h.memTotalBytes
            ? LWA.fmtBytes(h.memUsedBytes) + " / " + LWA.fmtBytes(h.memTotalBytes)
            : "（非 Linux，已跳过）";
        },
        statDiskText: function () {
          var h = this.stats.host || {};
          return h.diskTotalBytes
            ? LWA.fmtBytes(h.diskUsedBytes) + " / " + LWA.fmtBytes(h.diskTotalBytes)
            : "—";
        },
        filteredInstances: function () {
          return LWA.applyFilters(this.instances, this.filters);
        },
        tbodyHtml: function () {
          var self = this;
          if (!this.instances.length) {
            // BUG-289：加载失败与「真的没有实例」必须区分，否则空壳页面会被
            // 误读成「部署的站点不见了」。
            if (this.loadError) {
              return '<tr class="empty-row"><td colspan="13">' +
                LWA.esc(this.loadError) +
                "</td></tr>";
            }
            return '<tr class="empty-row"><td colspan="13">' +
              "暂无实例，把 zip 放进 inbox/ 或用 lwa import 导入" +
              "</td></tr>";
          }
          var rows = this.filteredInstances;
          if (!rows.length) {
            return '<tr class="empty-row"><td colspan="13">没有匹配的实例</td></tr>';
          }
          return rows.map(function (i) { return LWA.rowHtml(i, self.pageviewMap, self.addressMode, (self.networkContext || {}).selectedIp); }).join("");
        },
        // issue #31：冗余实例明细（含 configLossReasons，来自 /api/instances），
        // 供批量删除弹窗列出 id / 名称 / 状态 / 跳过原因。
        redundantInstances: function () {
          return this.instances.filter(function (i) { return i.redundant; });
        },
        redundantCount: function () {
          return this.redundantInstances.length;
        },
        redundantDeletableCount: function () {
          var allow = this.redundantDialog.allowConfigLoss;
          return this.redundantInstances.filter(function (i) {
            return !LWA.redundantRemovalReasons(i, allow).length;
          }).length;
        },
        redundantGuardedCount: function () {
          return this.redundantInstances.filter(function (i) {
            return i.configLossReasons && i.configLossReasons.length;
          }).length;
        },
      },
      methods: {
        // ---- W11：网络可见范围五处配置（管理面/应用默认/公网出口/实例私网/实例公网）----
        loadVisibility: function () {
          var self = this;
          if (!this.visibility) return Promise.resolve();
          this.visibility.loading = true;
          this.visibility.error = "";
          return apiFetch(this, "/api/visibility")
            .then(function (data) {
              self.visibility.loading = false;
              self.visibility.snapshot = data;
              if (data.management) {
                self.visibility.management.scope = data.management.scope || "local";
                self.visibility.management.networksText = (data.management.networks || []).join(", ");
              }
              if (data.applicationDefault) {
                self.visibility.defaults["private"] = (data.applicationDefault.private || []).slice();
              }
              self.visibility.outletEnabled = !!(data.outlet && data.outlet.enabled);
              return data;
            })
            .catch(function (e) {
              self.visibility.loading = false;
              self.visibility.error = loadErrorText(e);
            });
        },
        visibilityInstances: function () {
          var snap = this.visibility && this.visibility.snapshot;
          if (!snap || !snap.instances) return [];
          var out = [];
          Object.keys(snap.instances).forEach(function (id) {
            out.push(snap.instances[id]);
          });
          return out;
        },
        visibilityTargetInstances: function () {
          return this.visibilityInstances().filter(function (inst) {
            return inst && inst.managed;
          });
        },
        visibilityGatewayText: function () {
          var snap = this.visibility && this.visibility.snapshot;
          var gw = snap && snap.gateway;
          if (!gw) return "";
          if (gw.restricted) {
            return "实际网关受限：" + ((gw.reasons || []).join("；") || (gw.restrictions || []).join("；"));
          }
          return "实际网关：" + (gw.actualGateway || gw.expectedGateway || "");
        },
        visibilityPrivateList: function (instanceId) {
          if (this.visibility.instancePrivate[instanceId]) {
            return this.visibility.instancePrivate[instanceId].slice();
          }
          var inst = (this.visibility.snapshot && this.visibility.snapshot.instances || {})[instanceId] || {};
          return ((inst.authorized && inst.authorized["private"]) || []).slice();
        },
        hasVisibilityPrivate: function (instanceId, scope) {
          return this.visibilityPrivateList(instanceId).indexOf(scope) >= 0;
        },
        visibilityToggleInstancePrivate: function (instanceId, scope, checked) {
          var list = this.visibilityPrivateList(instanceId).filter(function (item) {
            return item !== scope;
          });
          if (checked) list.push(scope);
          list.sort();
          this.visibility.instancePrivate[instanceId] = list;
        },
        visibilityParseNetworks: function () {
          var text = (this.visibility.management.networksText || "").replace(/，/g, ",");
          return text.split(",").map(function (item) { return item.trim(); }).filter(function (item) { return !!item; });
        },
        visibilityPreviewManagement: function () {
          var self = this;
          var scope = this.visibility.management.scope;
          var target = { scope: scope, networks: scope === "lan" ? this.visibilityParseNetworks() : [] };
          this.visibility.management.error = "";
          return apiFetch(this, "/api/visibility/management/preview", {
            method: "POST",
            body: JSON.stringify({ target: target }),
          }).then(function (data) {
            self.visibility.management.preview = Object.assign({ target: target }, data.preview || {});
          }).catch(function (e) {
            self.visibility.management.error = loadErrorText(e);
          });
        },
        visibilityApplyManagement: function () {
          var self = this;
          var preview = this.visibility.management.preview;
          if (!preview) return;
          this.visibility.management.error = "";
          return apiFetch(this, "/api/visibility/management/apply", {
            method: "POST",
            body: JSON.stringify({
              target: preview.target,
              previewDigest: preview.confirmationDigest,
              confirmed: true,
            }),
          }).then(function (data) {
            var lost = (data && data.sessionLost) || preview.losesSessionAccess;
            self.visibility.management.preview = null;
            self.toast(
              lost
                ? "管理范围已更新；当前远程会话可能已失联，请使用本机回环恢复通道"
                : "管理范围已更新；本机回环恢复通道始终保留",
              lost ? "warn" : "ok"
            );
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.management.error = loadErrorText(e);
          });
        },
        visibilityPreviewDefaults: function () {
          var self = this;
          this.visibility.defaults.error = "";
          return apiFetch(this, "/api/visibility/defaults/preview", {
            method: "POST",
            body: JSON.stringify({ "private": this.visibility.defaults["private"].slice() }),
          }).then(function (data) {
            self.visibility.defaults.preview = data.preview || null;
          }).catch(function (e) {
            self.visibility.defaults.error = loadErrorText(e);
          });
        },
        visibilityApplyDefaults: function () {
          var self = this;
          var preview = this.visibility.defaults.preview;
          if (!preview) return;
          this.visibility.defaults.error = "";
          return apiFetch(this, "/api/visibility/defaults/apply", {
            method: "POST",
            body: JSON.stringify({
              "private": preview.target ? preview.target["private"] : this.visibility.defaults["private"],
              previewDigest: preview.confirmationDigest,
            }),
          }).then(function () {
            self.visibility.defaults.preview = null;
            self.toast("应用默认私网范围已保存（仅新实例生效，不追溯）", "ok");
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.defaults.error = loadErrorText(e);
          });
        },
        visibilityPreviewOutlet: function (enabled) {
          var self = this;
          this.visibility.outletError = "";
          return apiFetch(this, "/api/visibility/outlet/preview", {
            method: "POST",
            body: JSON.stringify({ enabled: !!enabled }),
          }).then(function (data) {
            self.visibility.outletPreview = { enabled: !!enabled, preview: data.preview || {} };
          }).catch(function (e) {
            self.visibility.outletError = loadErrorText(e);
          });
        },
        visibilityApplyOutlet: function () {
          var self = this;
          var pending = this.visibility.outletPreview;
          if (!pending) return;
          this.visibility.outletError = "";
          return apiFetch(this, "/api/visibility/outlet/apply", {
            method: "POST",
            body: JSON.stringify({
              enabled: !!pending.enabled,
              previewDigest: pending.preview.confirmationDigest,
              confirmed: true,
            }),
          }).then(function (data) {
            self.visibility.outletPreview = null;
            if (data.possiblyPublic) {
              self.toast("出口已停用，但部分实例撤回失败，可能仍公开，请重试", "error");
            } else if (data.enabled) {
              self.toast("公网出口已激活（空出口，未公开任何应用）", "ok");
            } else {
              self.toast("公网出口已停用并撤回关联实例", "ok");
            }
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.outletError = loadErrorText(e);
          });
        },
        visibilityInstanceBody: function (instanceId, includeConfirm) {
          var mode = this.visibility.instanceMode[instanceId] || "";
          var body = { "private": this.visibilityPrivateList(instanceId) };
          if (mode) {
            body.mode = mode;
            body.listenHost = (this.visibility.instanceHost[instanceId] || "").trim();
            body.listenPort = Number(this.visibility.instancePort[instanceId] || 0);
          }
          if (includeConfirm) body.confirmed = true;
          return body;
        },
        visibilityPreviewInstancePrivate: function (instanceId) {
          var self = this;
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/preview", {
            method: "POST",
            body: JSON.stringify({ "private": this.visibilityPrivateList(instanceId) }),
          }).then(function (data) {
            self.visibility.instancePrivatePreview[instanceId] = data.preview || null;
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityApplyInstancePrivate: function (instanceId) {
          var self = this;
          var preview = this.visibility.instancePrivatePreview[instanceId];
          if (!preview) return;
          var digest = preview.confirmation_digest || preview.confirmationDigest;
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/apply", {
            method: "POST",
            body: JSON.stringify({
              "private": this.visibilityPrivateList(instanceId),
              previewDigest: digest,
              confirmed: true,
            }),
          }).then(function () {
            self.visibility.instancePrivatePreview[instanceId] = null;
            self.toast("实例 " + instanceId + " 私网范围已更新；地址切换未改授权", "ok");
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityPreflight: function (instanceId) {
          var self = this;
          var mode = this.visibility.instanceMode[instanceId] || "direct";
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/preflight", {
            method: "POST",
            body: JSON.stringify({ instanceId: instanceId, mode: mode, protocol: "http" }),
          }).then(function (data) {
            self.visibility.preflight[instanceId] = data;
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityPreviewInstance: function (instanceId) {
          var self = this;
          var mode = this.visibility.instanceMode[instanceId] || "";
          this.visibility.instanceError[instanceId] = "";
          if (!mode) {
            this.visibility.instanceError[instanceId] = "公网发布必须显式选择直连（direct）或仅回环（loopback）方式";
            return Promise.resolve();
          }
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/preview", {
            method: "POST",
            body: JSON.stringify(this.visibilityInstanceBody(instanceId, false)),
          }).then(function (data) {
            self.visibility.instancePreview[instanceId] = data.preview || null;
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityApplyInstance: function (instanceId) {
          var self = this;
          var preview = this.visibility.instancePreview[instanceId];
          if (!preview) return;
          var digest = preview.confirmation_digest || preview.confirmationDigest;
          var body = this.visibilityInstanceBody(instanceId, true);
          body.previewDigest = digest;
          if (!body.mode) {
            this.visibility.instanceError[instanceId] = "旧预览缺少接入方式，请重新预览";
            return Promise.resolve();
          }
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function () {
            self.visibility.instancePreview[instanceId] = null;
            self.visibility.preflight[instanceId] = null;
            self.toast("实例 " + instanceId + " 可见范围已更新并核实", "ok");
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityCopyLoopback: function (instanceId) {
          var self = this;
          var preview = this.visibility.instancePreview[instanceId];
          var guide = preview && preview.loopback_guide;
          if (!guide || !guide.origin) return;
          var nav = (typeof navigator !== "undefined" && navigator) || null;
          if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
            nav.clipboard.writeText(guide.origin).then(function () {
              self.toast("已复制回环回源地址（不是互联网链接）", "ok");
            }).catch(function () {
              self.toast("复制失败，请手动选择：" + guide.origin, "error");
            });
          } else {
            self.toast("回环回源地址：" + guide.origin, "ok");
          }
        },
        visibilityPreviewRevoke: function (instanceId) {
          var self = this;
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/revoke", {
            method: "POST",
            body: JSON.stringify({ preview: true }),
          }).then(function (data) {
            self.visibility.revokePreview[instanceId] = data.preview || null;
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        visibilityApplyRevoke: function (instanceId) {
          var self = this;
          var preview = this.visibility.revokePreview[instanceId];
          if (!preview) return;
          this.visibility.instanceError[instanceId] = "";
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/revoke", {
            method: "POST",
            body: JSON.stringify({
              previewDigest: preview.confirmation_digest || preview.confirmationDigest,
              confirmed: true,
            }),
          }).then(function () {
            self.visibility.revokePreview[instanceId] = null;
            self.toast("实例 " + instanceId + " 公网授权已撤回；私网授权保留", "ok");
            self.loadVisibility();
          }).catch(function (e) {
            self.visibility.instanceError[instanceId] = loadErrorText(e);
          });
        },
        // ---- IMP-069：地址模式仅消费缓存；点击不触发系统探测 ----
        networkAvailable: function () {
          return this.networkContext.available && this.networkContext.selectedIp && nowFn() < this.networkExpiresAt;
        },
        showNetworkToast: function (event) {
          var el = event && event.currentTarget;
          if (!el && doc && doc.querySelector) el = doc.querySelector(".address-toggle");
          var rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : {left: 180, top: 160, width: 0};
          var mouse = event && event.detail > 0;
          var x = mouse ? event.clientX : rect.left + rect.width / 2;
          var y = mouse ? event.clientY : rect.top;
          var viewport = doc && doc.documentElement;
          var width = (viewport && viewport.clientWidth) || 800;
          var height = (viewport && viewport.clientHeight) || 600;
          var half = Math.min(160, (width - 24) / 2);
          this.networkToast = {
            show: true, msg: "lwa的运行环境中未发现tailscale组网",
            x: Math.max(half + 12, Math.min(x, width - half - 12)),
            y: Math.max(80, Math.min(y - 12, height - 12))
          };
          if (this._networkToastTimer) clearTimeoutFn(this._networkToastTimer);
          var self = this;
          this._networkToastTimer = setTimeoutFn(function () { self.networkToast.show = false; }, 3000);
        },
        toggleAddressMode: function (event) {
          if (this.addressMode === "tailscale") {
            this.addressMode = "lan";
            this.refreshDetailAddressMode();
            return;
          }
          if (!this.networkAvailable()) { this.showNetworkToast(event); return; }
          this.addressMode = "tailscale";
          this.networkToast.show = false;
          this.refreshDetailAddressMode();
        },
        refreshDetailAddressMode: function () {
          if (!this._detailData) return;
          this.drawer.body = renderDetailHtml(
            this._detailData, this.addressMode, (this.networkContext || {}).selectedIp
          );
        },
        acceptNetworkContext: function (data, elapsedMs) {
          if (this._networkExpiryTimer) clearTimeoutFn(this._networkExpiryTimer);
          var ttl = Math.max(0, Math.min(60, Number(data && data.validForSeconds) || 0) * 1000 - (elapsedMs || 0));
          var available = !!(data && data.available && data.selectedIp && ttl > 0);
          this.networkContext = Object.assign({}, data, {available: available});
          this.networkExpiresAt = nowFn() + ttl;
          if (!available && this.addressMode === "tailscale" && !(data && data.state === "stale")) {
            this.addressMode = "lan";
            this.showNetworkToast();
          }
          var self = this;
          if (available) this._networkExpiryTimer = setTimeoutFn(function () {
            self.acceptNetworkContext({available: false, state: "stale"});
          }, ttl);
          this.refreshDetailAddressMode();
        },
        loadNetworkContext: function () {
          var self = this;
          var request = (this._networkReq || 0) + 1;
          this._networkReq = request;
          var started = nowFn();
          return apiFetch(this, "/api/network-context").then(function (data) {
            if (self._networkReq === request) self.acceptNetworkContext(data, nowFn() - started);
          }).catch(function () {
            // 请求失败或缓存过期都不证明 Tailscale 已消失，等待新快照再判定。
            if (self._networkReq === request && !self.networkAvailable()) {
              self.acceptNetworkContext({available: false, state: "stale"});
            }
          });
        },
        onNetworkVisibility: function () {
          if (doc && doc.hidden) return;
          return this.loadNetworkContext();
        },

        // ---- token ----
        requireToken: function () {
          if (isLocalhostAccess()) {
            this.bootstrap();
            return;
          }
          var token = getToken();
          if (token) {
            this.bootstrap();
            return;
          }
          this.needToken = true;
          var self = this;
          setTimeoutFn(function () {
            var el = doc.getElementById("token-input");
            if (el) el.focus();
          }, 0);
        },
        submitToken: function () {
          var val = this.tokenInput.trim();
          if (!val) return;
          if (storage) storage.setItem(TOKEN_KEY, val);
          // BUG-289：先证明 token 能用再关弹窗；否则失败时只剩一个空壳页面。
          var self = this;
          apiFetch(this, "/api/instances")
            .then(function () {
              self.needToken = false;
              self.bootstrap();
            })
            .catch(function (e) {
              if (e && e.message === "unauthorized") return; // 已由 apiFetch 提示
              if (storage) storage.removeItem(TOKEN_KEY);
              self.toast(loadErrorText(e), "error");
            });
        },
        toggleTokenVisibility: function () {
          this.tokenVisible = !this.tokenVisible;
        },

        // ---- 启动 ----
        bootstrap: function () {
          var self = this;
          // 幂等：401 后 requireToken→submitToken 会再次进 bootstrap；先清旧定时器，
          // 避免多个轮询叠加（每次刷新重复请求、负载翻倍）。
          if (this._timer) { clearIntervalFn(this._timer); this._timer = null; }
          apiFetch(this, "/api/health").then(function (data) {
            self.version = data.version || "";
            if (typeof self.loadVisibility === "function") self.loadVisibility();
            self.capability = {
              profile: data.profile,
              overall: data.overall,
              capabilities: data.capabilities || {},
              action: data.action,
              serviceUser: data.serviceUser,
            };
          }).catch(function (e) { self.noteLoadError(e); });
          this.refresh();
          this.loadBuildProxy();
          this._timer = setIntervalFn(function () { self.refresh(); }, POLL_MS);
        },
        loadBuildProxy: function () {
          var self = this;
          apiFetch(this, "/api/build-proxy").then(function (data) {
            self.buildProxy.enabled = !!data.enabled;
            self.buildProxy.url = data.url || "";
            self.buildProxy.network = data.network || "";
          }).catch(function () { /* 顶栏状态失败时保持关闭，打开弹窗会再读一次 */ });
        },
        openBuildProxy: function () {
          var self = this;
          this.buildProxy.error = "";
          this.buildProxy.submitting = false;
          apiFetch(this, "/api/build-proxy").then(function (data) {
            self.buildProxy.enabled = !!data.enabled;
            self.buildProxy.url = data.url || "";
            self.buildProxy.network = data.network || "";
            self.buildProxy.draftEnabled = self.buildProxy.enabled;
            self.buildProxy.draftUrl = self.buildProxy.url;
            self.buildProxy.draftHostNetwork = self.buildProxy.network === "host";
            self.buildProxy.open = true;
          }).catch(function (e) {
            self.buildProxy.draftEnabled = self.buildProxy.enabled;
            self.buildProxy.draftUrl = self.buildProxy.url;
            self.buildProxy.draftHostNetwork = self.buildProxy.network === "host";
            self.buildProxy.error = e.message;
            self.buildProxy.open = true;
          });
        },
        closeBuildProxy: function () {
          if (this.buildProxy.submitting || this.buildProxy.detecting) return;
          this.buildProxy.open = false;
          this.buildProxy.error = "";
        },
        detectBuildProxy: function () {
          var self = this;
          if (this.buildProxy.detecting || this.buildProxy.submitting) return;
          this.buildProxy.error = "";
          this.buildProxy.detecting = true;
          apiFetch(this, "/api/build-proxy/detect").then(function (data) {
            if (data.url) self.buildProxy.draftUrl = data.url;
            else self.buildProxy.error = "未检测到可用的 HTTP/HTTPS 代理，请手动填写";
          }).catch(function (e) {
            self.buildProxy.error = e.message;
          }).finally(function () {
            self.buildProxy.detecting = false;
          });
        },
        saveBuildProxy: function () {
          var self = this;
          if (this.buildProxy.submitting || this.buildProxy.detecting) return;
          this.buildProxy.error = "";
          this.buildProxy.submitting = true;
          apiFetch(this, "/api/build-proxy", {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              enabled: !!this.buildProxy.draftEnabled,
              url: (this.buildProxy.draftUrl || "").trim(),
              network: this.buildProxy.draftHostNetwork ? "host" : "",
            }),
          }).then(function (data) {
            self.buildProxy.submitting = false;
            self.buildProxy.enabled = !!data.enabled;
            self.buildProxy.url = data.url || "";
            self.buildProxy.network = data.network || "";
            self.buildProxy.open = false;
            self.toast(data.enabled ? "构建代理已启用，下一次构建生效" : "构建代理已关闭");
          }).catch(function (e) {
            self.buildProxy.submitting = false;
            self.buildProxy.error = e.message;
          });
        },

        // ---- 刷新 ----
        refresh: function () {
          var self = this;
          this.loadNetworkContext();
          // 评审-组9#4：三个并行请求跨轮次乱序时旧响应可覆盖新数据；
          // 与详情/浏览量一致加递增令牌，只应用最新一轮的响应。
          var myReq = (this._refreshReq = (this._refreshReq || 0) + 1);
          apiFetch(this, "/api/stats").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.stats = data;
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); });
          apiFetch(this, "/api/pageviews").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.pageviewMap = (data && data.instances) || {};
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); });
          apiFetch(this, "/api/instances").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.instances = data.instances || [];
            self.loadError = "";
            if (self.currentDetailId) self.openDetail(self.currentDetailId);
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); });
        },

        // BUG-289：401 由 apiFetch 处理；其余失败必须让用户看见，且只在状态
        // 由「正常」翻转为「失败」时弹一次 toast，避免轮询刷屏。
        noteLoadError: function (e) {
          if (e && e.message === "unauthorized") return;
          var text = loadErrorText(e);
          if (this.loadError !== text) this.toast(text, "error");
          this.loadError = text;
        },

        // IMP-040：手动刷新落盘访问地址
        refreshAccessUrls: function () {
          var self = this;
          if (this.accessRefreshing) return;
          this.accessRefreshing = true;
          this.toast("正在刷新访问地址…");
          apiFetch(this, "/api/access/refresh", { method: "POST" })
            .then(function () {
              self.toast("访问地址已刷新", "success");
              self.refresh();
            })
            .catch(function (e) {
              self.toast("刷新访问地址失败：" + e.message, "error");
            })
            .then(function () {
              self.accessRefreshing = false;
            });
        },

        // ---- 表格事件委托 ----
        // 先判 data-op 再判 data-detail：操作按钮（位于操作列，无 data-detail）
        // 优先；避免点按钮时冒泡到行名单元格的 data-detail 误开详情。
        onTableClick: function (e) {
          var btn = e.target.closest ? e.target.closest("[data-op]") : null;
          if (btn) {
            var op = btn.getAttribute("data-op");
            var id = btn.getAttribute("data-id");
            if (op === "logs") { this.openLogs(id); return; }
            if (op === "path-alias") { this.openPathAlias(id); return; }
            if (op === "verification") { this.openVerification(id); return; }
            if (op === "remove") { this.openRemoveDialog(id); return; }
            if (op === "pageview") { this.openPageview(id); return; }
              if (op === "update-from-dir") { this.doUpdateFromDir(id); return; }
              if (op === "update-from-git") { this.doUpdateFromGit(id); return; }
            this.doOperation(id, op);
            return;
          }
          var detailEl = e.target.closest ? e.target.closest("[data-detail]") : null;
          if (detailEl) {
            this.openDetail(detailEl.getAttribute("data-detail"));
          }
        },

        doOperation: function (id, op) {
          var self = this;
          var dangerous = { start: 1, stop: 1, restart: 1, rebuild: 1, recover: 1 };
          if (dangerous[op] && this.dockerOpsBlocked) {
            var inst = (this.instances || []).find(function (x) { return x.id === id; });
            if (inst && inst.runtime === "docker-compose") {
              var banner = this.capabilityBanner;
              this.toast(
                "Docker 能力不可用，已阻断容器操作：" +
                  ((banner && banner.action) || "请先修复权限"),
                "error"
              );
              return;
            }
          }
          this.toast("正在" + opLabel(op) + "…");
          // S2-09 / BUG-751：携带列表快照里的 revision（cancel-build 无该参数）
          var revInst = (this.instances || []).find(function (x) { return x.id === id; });
          var opUrl = "/api/instances/" + encodeURIComponent(id) + "/" + op;
          if (op !== "cancel-build") {
            opUrl = opUrlWithRevision(id, op, revInst && revInst.revision);
          }
          apiFetch(this, opUrl, { method: "POST" })
            .then(function (data) {
              // C.R03：start 可能返回 pendingConfirmation（top-1 失败，需用户确认降级）
              if (op === "start" && data && data.pendingConfirmation) {
                self.fallbackDialog.open = true;
                self.fallbackDialog.instanceId = id;
                self.fallbackDialog.primaryFailure = data.primaryFailure || "";
                self.fallbackDialog.candidates = data.equivalentCandidates || [];
                self.fallbackDialog.submitting = false;
                self.toast(
                  "top-1 候选失败，存在 " +
                    (data.equivalentCandidates || []).length +
                    " 个等价候选，请确认是否降级",
                  "info"
                );
                return;
              }
              if (op === "cancel-build") {
                // 评审-组9#7：cancel_failed 后端直接 409（走 catch），此分支不可达，已删
                var outcome = (data && data.outcome) || "";
                if (outcome === "cancelled") {
                  self.toast("构建已取消", "success");
                } else if (outcome === "already_done" || outcome === "noop") {
                  self.toast((data && data.message) || "无活动构建", "info");
                } else {
                  self.toast(opLabel(op) + "：" + (outcome || "完成"), "success");
                }
              } else {
                self.toast(opLabel(op) + "完成", "success");
              }
              self.refresh();
            })
            .catch(function (e) { opErrorToast(self, opLabel(op), e); });
        },

        // C.R03：确认降级到等价 fallback 候选
        confirmFallback: function () {
          var self = this;
          var id = this.fallbackDialog.instanceId;
          if (!id) return;
          this.fallbackDialog.submitting = true;
          // S2-09 / BUG-751：降级重试同样携带列表快照里的 revision
          var fbInst = (this.instances || []).find(function (x) { return x.id === id; });
          apiFetch(
            this,
            opUrlWithRevision(id, "confirm-fallback", fbInst && fbInst.revision),
            { method: "POST" }
          )
            .then(function (data) {
              self.fallbackDialog.open = false;
              self.fallbackDialog.submitting = false;
              // confirm-fallback 也可能返回 pendingConfirmation（再次失败）
              if (data && data.pendingConfirmation) {
                self.fallbackDialog.open = true;
                self.fallbackDialog.primaryFailure = data.primaryFailure || "";
                self.fallbackDialog.candidates = data.equivalentCandidates || [];
                self.toast("降级后仍失败，还有更多等价候选", "info");
              } else {
                self.toast("降级启动完成", "success");
                self.refresh();
              }
            })
            .catch(function (e) {
              self.fallbackDialog.submitting = false;
              opErrorToast(self, "降级", e);
            });
        },

        // C.R03：取消降级确认
        cancelFallback: function () {
          this.fallbackDialog.open = false;
          this.fallbackDialog.submitting = false;
          this.toast("已取消降级", "info");
          this.refresh();
        },

        // IMP-047：从关联文件夹源更新
        doUpdateFromDir: function (id) {
          var self = this;
          this.toast("正在从文件夹源更新…");
          // S2-09 / BUG-751：携带列表快照里的 revision（JSON body）
          var dirInst = (this.instances || []).find(function (x) { return x.id === id; });
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/update-from-dir", {
            method: "POST",
            body: JSON.stringify(
              bodyWithRevision({ restart: true, keepData: true }, dirInst && dirInst.revision)
            ),
          })
            .then(function (data) {
              if (data.skipped) {
                self.toast("文件夹源内容未变化，无需更新", "info");
              } else {
                self.toast("已从文件夹源更新", "success");
              }
              self.refresh();
            })
            .catch(function (e) { opErrorToast(self, "从文件夹源更新", e); });
        },

        // IMP-065：从 GitHub 远端更新 git 源实例（先 ls-remote 探测，
        // 无变更零重建；失败经 errorKind 人话表提示）
        doUpdateFromGit: function (id) {
          var self = this;
          this.toast("正在探测 GitHub 远端…");
          // S2-09 / BUG-751：携带列表快照里的 revision（JSON body）
          var gitInst = (this.instances || []).find(function (x) { return x.id === id; });
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/update-from-git", {
            method: "POST",
            body: JSON.stringify(
              bodyWithRevision({ restart: true, keepData: true }, gitInst && gitInst.revision)
            ),
          })
            .then(function (data) {
              if (data.skipped) {
                self.toast("远端无新提交，无需更新", "info");
              } else {
                self.toast("已从 GitHub 更新", "success");
              }
              self.refresh();
            })
            .catch(function (e) {
              if (isRevisionConflict(e)) {
                self.toast("实例已被其他操作更新，请刷新后重试", "error");
                self.refresh();
                return;
              }
              self.toast("从 GitHub 更新失败：" + LWA.describeGitError(e), "error");
            });
        },

        // ---- IMP-035：双阶段安全删除 ----
        openRemoveDialog: function (id) {
          var inst = (this.instances || []).find(function (x) { return x.id === id; });
          // BUG-264：记住触发点，关闭后恢复焦点
          this._removeFocusBefore = (doc && doc.activeElement) || null;
          this.removeDialog = {
            open: true,
            step: 1,
            instanceId: id,
            instanceName: (inst && (inst.name || inst.id)) || id,
            status: (inst && inst.status) || "",
            mode: "keep",
            confirmId: "",
            acknowledgeIrreversible: false,
            needForce: false,
            acknowledgeForce: false,
            submitting: false,
            error: "",
          };
          var self = this;
          setTimeoutFn(function () { self._focusRemoveDialog(); }, 0);
        },
        closeRemoveDialog: function () {
          if (this.removeDialog.submitting) return;
          this.removeDialog.open = false;
          this.removeDialog.error = "";
          this._restoreRemoveFocus();
        },
        _focusRemoveDialog: function () {
          if (!doc) return;
          var box = doc.querySelector(".remove-dialog-box");
          if (!box) return;
          var focusable = box.querySelectorAll(
            'button:not([disabled]), input:not([disabled]), [href], select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          );
          var list = Array.prototype.filter.call(focusable, function (el) {
            return el.offsetParent !== null || el === doc.activeElement;
          });
          if (list.length) list[0].focus();
        },
        _restoreRemoveFocus: function () {
          var prev = this._removeFocusBefore;
          this._removeFocusBefore = null;
          if (prev && typeof prev.focus === "function") {
            try { prev.focus(); } catch (_e) { /* ignore */ }
          }
        },
        _trapRemoveDialogFocus: function (e) {
          if (!doc || e.key !== "Tab" || !this.removeDialog.open) return;
          var box = doc.querySelector(".remove-dialog-box");
          if (!box) return;
          var focusable = box.querySelectorAll(
            'button:not([disabled]), input:not([disabled]), [href], select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
          );
          var list = Array.prototype.filter.call(focusable, function (el) {
            return el.offsetParent !== null || el === doc.activeElement;
          });
          if (!list.length) return;
          var first = list[0];
          var last = list[list.length - 1];
          if (e.shiftKey && doc.activeElement === first) {
            e.preventDefault();
            last.focus();
          } else if (!e.shiftKey && doc.activeElement === last) {
            e.preventDefault();
            first.focus();
          }
        },
        advanceRemoveDialog: function () {
          if (this.removeDialog.step !== 1) return;
          if (this.removeDialog.mode !== "keep" && this.removeDialog.mode !== "purge") return;
          this.removeDialog.step = 2;
          this.removeDialog.confirmId = "";
          this.removeDialog.acknowledgeIrreversible = false;
          this.removeDialog.needForce = false;
          this.removeDialog.acknowledgeForce = false;
          this.removeDialog.error = "";
          var self = this;
          setTimeoutFn(function () { self._focusRemoveDialog(); }, 0);
        },
        backRemoveDialog: function () {
          if (this.removeDialog.submitting) return;
          if (this.removeDialog.needForce) {
            this.removeDialog.needForce = false;
            this.removeDialog.acknowledgeForce = false;
            this.removeDialog.error = "";
            var self = this;
            setTimeoutFn(function () { self._focusRemoveDialog(); }, 0);
            return;
          }
          if (this.removeDialog.step === 2) {
            this.removeDialog.step = 1;
            this.removeDialog.confirmId = "";
            this.removeDialog.acknowledgeIrreversible = false;
            this.removeDialog.error = "";
            var selfBack = this;
            setTimeoutFn(function () { selfBack._focusRemoveDialog(); }, 0);
          }
        },
        canSubmitRemoveDialog: function () {
          return LWA.canSubmitRemove(this.removeDialog);
        },
        submitRemoveDialog: function () {
          var dlg = this.removeDialog;
          if (!LWA.canSubmitRemove(dlg) || !dlg.instanceId) return;
          var self = this;
          var id = dlg.instanceId;
          var purge = dlg.mode === "purge";
          var force = !!(dlg.needForce && dlg.acknowledgeForce);
          var qs = LWA.buildRemoveQuery(purge, force);
          dlg.submitting = true;
          dlg.error = "";
          this.toast("正在删除…");
          apiFetch(
            this,
            "/api/instances/" + encodeURIComponent(id) + "/remove?" + qs,
            {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ confirmId: dlg.confirmId })
            }
          )
            .then(function () {
              self.toast(
                purge ? ("已彻底删除 " + id) : ("已移除 " + id + "（保留项目文件）"),
                "success"
              );
              self.removeDialog.open = false;
              self.removeDialog.submitting = false;
              self._restoreRemoveFocus();
              if (self.currentDetailId === id) self.closeDetail();
              if (self.logs.open && self.logs.instanceId === id) self.closeLogs();
              if (self.pageview.open && self.pageview.instanceId === id) self.closePageview();
              if (self.pathAlias.open && self.pathAlias.instanceId === id) self.closePathAlias();
              self.refresh();
            })
            .catch(function (e) {
              self.removeDialog.submitting = false;
              if (
                purge &&
                !force &&
                LWA.shouldElevateRemoveForce(e.code)
              ) {
                // 仅 data_nonempty 进入 force 再确认；不自动重试
                self.removeDialog.needForce = true;
                self.removeDialog.acknowledgeForce = false;
                self.removeDialog.error =
                  e.message || "data/ 目录非空，需再次确认后强制删除";
                setTimeoutFn(function () { self._focusRemoveDialog(); }, 0);
                return;
              }
              self.removeDialog.error = e.message || "删除失败";
              self.toast("删除失败：" + (e.message || "未知错误"), "error");
            });
        },

        // ---- issue #31：批量删除冗余弹窗 ----
        openRedundantDialog: function () {
          if (!this.redundantInstances.length) {
            this.toast("当前没有冗余实例", "error");
            return;
          }
          this.redundantDialog.error = "";
          this.redundantDialog.allowConfigLoss = false;
          this.redundantDialog.open = true;
        },
        closeRedundantDialog: function () {
          if (this.redundantDialog.submitting) return;
          this.redundantDialog.open = false;
        },
        redundantRemovalReasons: function (i) {
          return LWA.redundantRemovalReasons(i, this.redundantDialog.allowConfigLoss);
        },
        acknowledgeRedundant: function (id) {
          if (this.redundantDialog.submitting) return;
          var self = this;
          this.redundantDialog.submitting = true;
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/settings", {
            method: "PATCH", headers: {"Content-Type": "application/json"},
            body: JSON.stringify({redundancyAcknowledged: true})
          }).then(function () {
            self.instances = self.instances.map(function (i) {
              return i.id === id ? Object.assign({}, i, {redundant: false}) : i;
            });
            self.toast("已标记为有意保留；可用 lwa configure 撤销", "success");
            self.refresh();
          }).catch(function (e) {
            self.redundantDialog.error = e.message;
          }).finally(function () { self.redundantDialog.submitting = false; });
        },
        submitRedundantDialog: function () {
          if (this.redundantDialog.submitting || !this.redundantDeletableCount) return;
          var self = this;
          this.redundantDialog.submitting = true;
          this.redundantDialog.error = "";
          this.toast("正在批量清理冗余…");
          apiFetch(this, "/api/redundant/remove?allowConfigLoss=" + this.redundantDialog.allowConfigLoss, { method: "POST" })
            .then(function (data) {
              self.redundantDialog.open = false;
              self.redundantDialog.submitting = false;
              var skipped = (data.skipped || []).length;
              var msg = "已清理 " + (data.count || 0) + " 个冗余实例";
              if (skipped) msg += "，跳过 " + skipped + " 个（受保护或清理失败）";
              self.toast(msg, "success");
              self.refresh();
            })
            .catch(function (e) {
              self.redundantDialog.submitting = false;
              self.redundantDialog.error = e.message || "批量清理失败";
              self.toast("批量清理失败：" + e.message, "error");
            });
        },

        // ---- 详情抽屉 ----
        openDetail: function (id) {
          var self = this;
          this.currentDetailId = id;
          var myReq = ++this._detailReq; // 竞态令牌：只接受最新一次请求的响应
          apiFetch(this, "/api/instances/" + encodeURIComponent(id))
            .then(function (data) {
              if (self._detailReq !== myReq) return; // 已有更新的请求，丢弃旧响应
              var inst = data.instance || {};
              self._detailData = data; // S3-01：版本面板回滚按钮需要 requiresConfirm
              self.drawer.title = inst.name || inst.id || "实例详情";
              self.drawer.body = renderDetailHtml(
                data, self.addressMode, (self.networkContext || {}).selectedIp
              );
              self.drawer.open = true;
            })
            .catch(function (e) {
              if (self._detailReq !== myReq) return;
              self.toast("加载详情失败：" + e.message, "error");
            });
        },
        closeDetail: function () {
          this.currentDetailId = null;
          this._detailData = null;
          this.drawer.open = false;
        },

        // S3-01：详情抽屉里的「回滚」按钮（v-html 注入，走事件委托）
        onDrawerClick: function (e) {
          var btn = e.target.closest ? e.target.closest("[data-rollback-build]") : null;
          if (!btn) return;
          e.preventDefault();
          this.openRollbackDialog(parseInt(btn.getAttribute("data-rollback-build"), 10));
        },
        openRollbackDialog: function (buildId) {
          var info = (this._detailData && this._detailData.versions) || {};
          var versions = info.versions || [];
          var selected = null;
          for (var i = 0; i < versions.length; i++) {
            if (Number(versions[i].id) === Number(buildId)) {
              selected = versions[i];
              break;
            }
          }
          this.rollbackDialog.open = true;
          this.rollbackDialog.instanceId = this.currentDetailId;
          this.rollbackDialog.buildId = buildId;
          // 与服务端 rollback 相同：当前配置或该目标版本留档命令含迁移才要求确认。
          this.rollbackDialog.requiresConfirm = selected && typeof selected.requiresConfirm === "boolean"
            ? !!selected.requiresConfirm
            : !!info.requiresConfirm;
          this.rollbackDialog.submitting = false;
          this.rollbackDialog.acknowledged = false;
          this.rollbackDialog.error = "";
        },
        closeRollbackDialog: function () {
          this.rollbackDialog.open = false;
          this.rollbackDialog.submitting = false;
        },
        submitRollbackDialog: function () {
          var self = this;
          var id = this.rollbackDialog.instanceId;
          if (!id) return;
          if (this.rollbackDialog.requiresConfirm && !this.rollbackDialog.acknowledged) {
            this.rollbackDialog.error = "请先勾选「我已了解风险」";
            return;
          }
          this.rollbackDialog.submitting = true;
          this.rollbackDialog.error = "";
          // S2-09：携带列表快照里的 revision（JSON body）
          var revInst = (this.instances || []).find(function (x) { return x.id === id; });
          var body = bodyWithRevision(
            { toBuildId: this.rollbackDialog.buildId, confirm: true },
            revInst && revInst.revision
          );
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/rollback", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          })
            .then(function () {
              self.rollbackDialog.open = false;
              self.rollbackDialog.submitting = false;
              self.toast("回滚完成", "success");
              self.refresh();
            })
            .catch(function (e) {
              self.rollbackDialog.submitting = false;
              if (e && e.code === "rollback_needs_yes") {
                // D8：preStart 含迁移命令——要求勾选风险确认后重试
                self.rollbackDialog.requiresConfirm = true;
                self.rollbackDialog.error = e.message || "";
                return;
              }
              opErrorToast(self, "回滚", e);
            });
        },

        // ---- 日志 ----
        openLogs: function (id, category) {
          this.logs.instanceId = id;
          this.logs.title = "日志：" + id;
          this.logs.category = category || "run";
          this.logs.open = true;
          this.fetchLogs(id, this.logs.category);
        },
        fetchLogs: function (id, category) {
          var self = this;
          // 评审-组9#5：快速切换类别时旧请求后到会覆盖新内容，加请求令牌
          var myReq = (this._logsReq = (this._logsReq || 0) + 1);
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) +
            "/logs?category=" + encodeURIComponent(category) + "&tail=300")
            .then(function (data) {
              if (self._logsReq !== myReq) return;
              self.logs.content = data.content || "（日志为空）";
            })
            .catch(function (e) {
              if (self._logsReq !== myReq) return;
              self.logs.content = "加载失败：" + e.message;
            });
        },
        onLogsCategoryChange: function () {
          this.fetchLogs(this.logs.instanceId, this.logs.category);
        },
        closeLogs: function () { this.logs.open = false; },

        // ---- 路径别名 ----
        openPathAlias: function (id) {
          this.pathAlias.instanceId = id;
          var inst = this.instances.filter(function (x) { return x.id === id; })[0];
          this.pathAlias.value = (inst && inst.routeHost) || "";
          this.pathAlias.skipCompatCheck = false;
          this.pathAlias.error = "";
          this.pathAlias.title = "路径别名 · " + id;
          this.pathAlias.open = true;
        },
        closePathAlias: function () { this.pathAlias.open = false; this.pathAlias.error = ""; },
        submitPathAlias: function (alias) {
          if (!this.pathAlias.instanceId) return;
          var savedId = this.pathAlias.instanceId;
          var self = this;
          this.pathAlias.error = "";
          apiFetch(this, "/api/instances/" + encodeURIComponent(savedId) + "/path-alias", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ alias: alias, skipCompatCheck: !!this.pathAlias.skipCompatCheck }),
          })
            .then(function (data) {
              self.pathAlias.open = false;
              if (data.aliasEntryEnabled === false && data.alias) {
                self.toast("别名已保存（builtin 模式仅端口可达）", "success");
              } else {
                self.toast("路径别名已更新", "success");
              }
              self.refresh();
              if (self.currentDetailId === savedId) self.openDetail(savedId);
            })
            .catch(function (e) { self.pathAlias.error = e.message; });
        },
        savePathAlias: function () {
          this.submitPathAlias(this.pathAlias.value.trim() || null);
        },
        clearPathAlias: function () { this.submitPathAlias(null); },

        // ---- 验证探针 ----
        openVerification: function (id) {
          var self = this;
          this.verification.instanceId = id;
          this.verification.title = "验证探针 · " + id;
          this.verification.open = true;
          this.verification.loading = true;
          this.verification.error = "";
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/verification")
            .then(function (data) {
              self.verification.loading = false;
              var ov = data.overrides || {};
              self.verification.disableAutoProbes = !!ov.disableAutoProbes;
              self.verification.probes = (ov.probes || []).slice();
              self.verification.inheritedProbes = data.inheritedProbes || [];
              self.verification.effectiveProbes = data.effectiveProbes || [];
            })
            .catch(function (e) {
              self.verification.loading = false;
              self.verification.error = e.message;
            });
        },
        closeVerification: function () {
          this.verification.open = false;
          this.verification.error = "";
        },
        addVerificationProbe: function () {
          var path = (this.verification.newPath || "").trim();
          if (!path) return;
          if (path.charAt(0) !== "/") path = "/" + path;
          this.verification.probes.push({
            path: path,
            method: "GET",
            expectedStatus: Number(this.verification.newExpectedStatus) || 200,
            description: "用户显式配置探针",
          });
          this.verification.newPath = "";
        },
        removeVerificationProbe: function (idx) {
          this.verification.probes.splice(idx, 1);
        },
        saveVerification: function () {
          var self = this;
          var id = this.verification.instanceId;
          if (!id) return;
          this.verification.saving = true;
          this.verification.error = "";
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/verification", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              disableAutoProbes: !!this.verification.disableAutoProbes,
              probes: this.verification.probes,
            }),
          })
            .then(function () {
              self.verification.saving = false;
              self.verification.open = false;
              self.toast("验证探针已保存", "success");
              self.refresh();
            })
            .catch(function (e) {
              self.verification.saving = false;
              self.verification.error = e.message;
            });
        },
        resetVerification: function () {
          var self = this;
          var id = this.verification.instanceId;
          if (!id || !window.confirm("确认清除该实例的探针覆盖层？")) return;
          this.verification.saving = true;
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/verification", {
            method: "PATCH",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ reset: true }),
          })
            .then(function () {
              self.verification.saving = false;
              self.verification.open = false;
              self.toast("已恢复默认探针", "success");
              self.refresh();
            })
            .catch(function (e) {
              self.verification.saving = false;
              self.verification.error = e.message;
            });
        },

        // ---- IMP-047：文件夹源导入 ----
        openFolderImport: function () {
          this.folderImport.sourceDir = "";
          this.folderImport.name = "";
          this.folderImport.pathAlias = "";
          this.folderImport.error = "";
          this.folderImport.submitting = false;
          this.folderImport.picking = false;
          this.folderImport.open = true;
        },
        closeFolderImport: function () {
          this.folderImport.open = false;
          this.folderImport.error = "";
          this.folderImport.picking = false;
        },
        // IMP-051：仅 loopback 可点；与后端 /api/pick-directory 门禁一致
        canPickFolder: function () {
          return isLocalhostAccess();
        },
        pickFolder: function () {
          if (!isLocalhostAccess()) {
            this.toast(
              "目录选择器仅在本机（127.0.0.1）打开管理页时可用，请粘贴 LWA 机器上的绝对路径",
              "error"
            );
            return;
          }
          if (this.folderImport.picking || this.folderImport.submitting) return;
          var self = this;
          this.folderImport.error = "";
          this.folderImport.picking = true;
          apiFetch(this, "/api/pick-directory", { method: "POST" })
            .then(function (data) {
              self.folderImport.picking = false;
              if (data && data.path) {
                self.folderImport.sourceDir = data.path;
              }
            })
            .catch(function (e) {
              self.folderImport.picking = false;
              if (e && e.code === "cancelled") {
                // 用户取消：不改输入、不报错
                return;
              }
              var msg =
                (e && e.message) ||
                "无法打开目录选择器，请手动粘贴绝对路径";
              self.toast(msg, "error");
            });
        },
        doFolderImport: function () {
          // CHK-239 low-2：输入框 Enter 可在 submitting 期间重复触发提交，
          // 克隆窗口长（git 最长 180s），必须在入口防连点（按钮 disabled 之外）。
          if (this.folderImport.submitting || this.folderImport.picking) return;
          var dir = this.folderImport.sourceDir.trim();
          if (!dir) {
            this.folderImport.error = "请输入源目录的绝对路径";
            return;
          }
          if (!dir.startsWith("/")) {
            this.folderImport.error = "路径必须是绝对路径（以 / 开头）";
            return;
          }
          var self = this;
          this.folderImport.error = "";
          this.folderImport.submitting = true;
          var body = { sourceDir: dir };
          var name = this.folderImport.name.trim();
          if (name) body.name = name;
          var alias = this.folderImport.pathAlias.trim();
          if (alias) body.pathAlias = alias;
          apiFetch(this, "/api/import-from-dir", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          })
            .then(function (data) {
              self.folderImport.submitting = false;
              var outcome = LWA.describeFolderImportOutcome(data);
              self.toast(outcome.toast, outcome.toastKind);
              self.refresh();
              if (outcome.keepOpen) {
                self.folderImport.error = outcome.error;
                return;
              }
              self.folderImport.open = false;
              self.folderImport.error = "";
            })
            .catch(function (e) {
              self.folderImport.submitting = false;
              self.folderImport.error = e.message;
            });
        },

        // ---- IMP-065：GitHub 源导入（不限 loopback，LAN + token 可用） ----
        openGitImport: function () {
          this.gitImport.url = "";
          this.gitImport.ref = "";
          this.gitImport.subdir = "";
          this.gitImport.name = "";
          this.gitImport.pathAlias = "";
          this.gitImport.error = "";
          this.gitImport.submitting = false;
          this.gitImport.open = true;
        },
        closeGitImport: function () {
          this.gitImport.open = false;
          this.gitImport.error = "";
        },
        doGitImport: function () {
          // CHK-239 low-2：Enter 在克隆进行中（最长 180s）不得重复提交
          if (this.gitImport.submitting) return;
          var url = this.gitImport.url.trim();
          if (!url) {
            this.gitImport.error = "请输入 GitHub 仓库地址";
            return;
          }
          if (url.indexOf("https://github.com/") !== 0) {
            this.gitImport.error =
              "仓库地址必须形如 https://github.com/<owner>/<repo>（MVP 不支持 SSH / 其他平台）";
            return;
          }
          var self = this;
          this.gitImport.error = "";
          this.gitImport.submitting = true;
          var body = { url: url };
          var ref = this.gitImport.ref.trim();
          if (ref) body.ref = ref;
          var subdir = this.gitImport.subdir.trim();
          if (subdir) body.subdir = subdir;
          var name = this.gitImport.name.trim();
          if (name) body.name = name;
          var alias = this.gitImport.pathAlias.trim();
          if (alias) body.pathAlias = alias;
          apiFetch(this, "/api/import-from-git", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(body),
          })
            .then(function (data) {
              self.gitImport.submitting = false;
              var outcome = LWA.describeGitImportOutcome(data);
              self.toast(outcome.toast, outcome.toastKind);
              self.refresh();
              if (outcome.keepOpen) {
                self.gitImport.error = outcome.error;
                return;
              }
              self.gitImport.open = false;
              self.gitImport.error = "";
            })
            .catch(function (e) {
              self.gitImport.submitting = false;
              // 065.23：闭集 errorKind 出人话；未知 kind 走通用失败
              self.gitImport.error = LWA.describeGitError(e);
            });
        },

        // ---- 浏览量详情 ----
        openPageview: function (id) {
          var self = this;
          this.pageview.instanceId = id;
          this.pageview.title = "浏览量 · " + id;
          this.pageview.body = '<p class="cell-muted">加载中…</p>';
          this.pageview.open = true;
          var myReq = ++this._pageviewReq; // 竞态令牌
          apiFetch(this, "/api/instances/" + encodeURIComponent(id) + "/pageviews?limit=50")
            .then(function (data) {
              if (self._pageviewReq !== myReq) return;
              self.pageview.body = renderPageviewHtml(id, data, self.pageviewMap[id]);
            })
            .catch(function (e) {
              if (self._pageviewReq !== myReq) return;
              self.pageview.body = '<p class="cell-muted">加载失败：' + LWA.esc(e.message) + "</p>";
            });
        },
        closePageview: function () { this.pageview.open = false; },

        // ---- 全局键盘 ----
        // Escape 只关最上层一层（而非一次全关），符合弹窗层叠直觉，
        // 也避免在多弹窗叠加时一按 Esc 把背后的抽屉一起关掉。
        // BUG-264：删除模态打开时 Tab 焦点约束在对话框内。
        onKeydown: function (e) {
          if (this.removeDialog.open && e.key === "Tab") {
            this._trapRemoveDialogFocus(e);
            return;
          }
          if (e.key !== "Escape") return;
          if (this.removeDialog.open) this.closeRemoveDialog();
          else if (this.buildProxy.open) this.closeBuildProxy();
          else if (this.redundantDialog.open) this.closeRedundantDialog();
          else if (this.folderImport.open) this.closeFolderImport();
          else if (this.fallbackDialog.open) this.cancelFallback();
          else if (this.gitImport.open) this.closeGitImport();
          else if (this.pageview.open) this.closePageview();
          else if (this.pathAlias.open) this.closePathAlias();
          else if (this.verification.open) this.closeVerification();
          else if (this.logs.open) this.closeLogs();
          else if (this.drawer.open) this.closeDetail();
        },

        // ---- toast ----
        toast: function (msg, kind) {
          this.toastState = { show: true, msg: msg, kind: kind || "" };
          var self = this;
          if (this._toastTimer) clearTimeoutFn(this._toastTimer);
          this._toastTimer = setTimeoutFn(function () {
            self.toastState = { show: false, msg: "", kind: "" };
          }, 3000);
        },

        esc: LWA.esc,
        statusLabel: LWA.statusLabel,
      },
      template: ROOT_TEMPLATE,
      mounted: function () {
        this.requireToken();
        if (typeof this.loadVisibility === "function") this.loadVisibility();
        if (doc) {
          doc.addEventListener("visibilitychange", this.onNetworkVisibility);
          doc.addEventListener("keydown", this.onKeydown);
          doc.addEventListener("click", closeIpListsOnOutsideClick);
        }
      },
      unmounted: function () {
        if (this._timer) clearIntervalFn(this._timer);
        if (this._networkExpiryTimer) clearTimeoutFn(this._networkExpiryTimer);
        if (this._networkToastTimer) clearTimeoutFn(this._networkToastTimer);
        this._networkReq = (this._networkReq || 0) + 1;
        if (doc) {
          doc.removeEventListener("visibilitychange", this.onNetworkVisibility);
          doc.removeEventListener("keydown", this.onKeydown);
          doc.removeEventListener("click", closeIpListsOnOutsideClick);
        }
      },
    };

    // IMP-026：暴露纯渲染函数供测试（renderPageviewHtml 等定义在本作用域内）
    if (typeof window !== "undefined" && window.__LWA_TEST_HOOKS__) {
      window.__LWA_TEST_HOOKS__.renderPageviewHtml = renderPageviewHtml;
      window.__LWA_TEST_HOOKS__.renderDetailHtml = renderDetailHtml;
      window.__LWA_TEST_HOOKS__.closeIpListsOnOutsideClick = closeIpListsOnOutsideClick;
      // S2-09 / BUG-751：乐观并发纯函数
      window.__LWA_TEST_HOOKS__.opUrlWithRevision = opUrlWithRevision;
      window.__LWA_TEST_HOOKS__.bodyWithRevision = bodyWithRevision;
      window.__LWA_TEST_HOOKS__.isRevisionConflict = isRevisionConflict;
    }

    var app = vue.createApp(root);
    return {
      app: app,
      _root: root,
      mount: function (el) {
        return app.mount(el);
      },
    };
  }

  // ---- 根模板（复刻 index.html 主体结构，动态部分由 Vue 绑定）----
  // 行/单元格经 v-html 注入 window.LWA.* 输出，与原生版本逐字节一致。
  var ROOT_TEMPLATE = [
    '<header class="topbar">',
    '  <div class="topbar-title">',
    '    <img class="topbar-logo" src="/logo.svg" width="38" height="38" alt="" />',
    '    <h1>Local Webpage Access</h1>',
    '    <span class="version">{{ version }}</span>',
    "  </div>",
    '  <div class="topbar-actions">',
    '    <button class="btn btn-ghost" type="button" :title="buildProxy.enabled ? \'构建代理已启用，下一次构建和前端安装会使用它\' : \'为镜像构建和宿主机前端安装配置代理\'" @click="openBuildProxy">{{ buildProxy.enabled ? "构建代理 · 开" : "构建代理" }}</button>',
    '    <button class="btn btn-ghost" title="立即刷新" aria-label="立即刷新" @click="refresh">↻ 刷新</button>',
    "  </div>",
    "</header>",
    // IMP-033：Full / 能力降级横幅
    '<div class="capability-banner" v-if="capabilityBanner" role="status" :data-overall="capabilityBanner.overall">',
    '  <strong>{{ capabilityBanner.profile === "full" ? "Full Profile" : "能力" }}：{{ capabilityBanner.reason }}</strong>',
    '  <span>{{ capabilityBanner.action }}</span>',
    '  <button class="btn btn-sm btn-ghost" type="button" @click="bootstrap">重新检测</button>',
    "</div>",
    // IMP-040：LAN 地址漂移提示
    '<div class="capability-banner" v-if="lanStaleBanner" role="status" data-overall="degraded">',
    '  <strong>局域网入口待复核</strong>',
    '  <span v-if="lanStaleBanner.currentLanIp">有 {{ lanStaleBanner.count }} 个实例的入口需要同步。当前 IP 为 {{ lanStaleBanner.currentLanIp }}。</span>',
    '  <span v-else>当前 LAN 地址无法确认。{{ lanStaleBanner.count }} 个实例的旧入口待复核，请用 lwa access lan show 查看候选。</span>',
    '  <button v-if="lanStaleBanner.currentLanIp" class="btn btn-sm btn-ghost" type="button" :disabled="accessRefreshing" @click="refreshAccessUrls">刷新访问地址</button>',
    "</div>",
    '<div class="capability-banner" v-if="wslLanBanner" role="status" data-overall="degraded">',
    '  <strong>WSL 地址不是局域网入口</strong>',
    '  <span>{{ wslLanBanner.note }}',
    '<span v-if="wslLanBanner.hostLanIp"> Windows 局域网 IP {{ wslLanBanner.hostLanIp }}。</span>',
    ' LWA 不会自动修改 Windows 网络，详见 lwa doctor。</span>',
    "</div>",
    // 顶部统计
    '<section class="stats" aria-label="整机与实例统计">',
    '  <div class="stat-cards">',
    '    <div class="stat-card"><span class="stat-label">实例</span><span class="stat-value">{{ counts.total || 0 }}</span></div>',
    '    <div class="stat-card stat-running"><span class="stat-label">运行中</span><span class="stat-value">{{ counts.running || 0 }}</span></div>',
    '    <div class="stat-card stat-stopped"><span class="stat-label">已停止</span><span class="stat-value">{{ counts.stopped || 0 }}</span></div>',
    '    <div class="stat-card stat-pending"><span class="stat-label">待处理</span><span class="stat-value">{{ counts.pending || 0 }}</span></div>',
    '    <div class="stat-card stat-failed"><span class="stat-label">失败</span><span class="stat-value">{{ counts.failed || 0 }}</span></div>',
    '    <div class="stat-card stat-warn"><span class="stat-label">需恢复</span><span class="stat-value">{{ needsRecover }}</span></div>',
    '    <div class="stat-card"><span class="stat-label">数据库实例</span><span class="stat-value">{{ stats.databaseCount || 0 }}</span></div>',
    "  </div>",
    '  <div class="stat-detail">',
    '    <div class="stat-line"><span>端口池</span><span>{{ statPortsText }}</span></div>',
    '    <div class="stat-line"><span>类型分布</span><span>{{ statTypesText }}</span></div>',
    '    <div class="stat-line"><span>整机内存</span><span>{{ statMemText }}</span></div>',
    '    <div class="stat-line"><span>整机磁盘</span><span>{{ statDiskText }}</span></div>',
    "  </div>",
    "</section>",
    // 实例列表
    '<main class="main">',
    '<section class="panel visibility-panel" data-visibility-panel aria-label="网络可见范围">',
    '  <div class="panel-head"><h2>网络可见范围</h2><button class="btn btn-sm btn-ghost" type="button" @click="loadVisibility">{{ visibility.loading ? "加载中…" : "刷新状态" }}</button></div>',
    '  <p class="detail-hint">默认仅本机回环；管理面与应用均不提供 public 选项。发布应用不会产生管理路由。</p>',
    '  <p class="remove-dialog-error" role="alert" v-if="visibility.error">{{ visibility.error }}</p>',
    '  <div class="capability-banner" v-if="visibility.snapshot && visibility.snapshot.gateway && visibility.snapshot.gateway.restricted" role="status" data-overall="degraded">{{ visibilityGatewayText() }}</div>',
    '  <fieldset class="visibility-fieldset" data-section="management"><legend>1. 工作区管理面</legend>',
    '    <label>范围 <select v-model="visibility.management.scope" aria-label="管理范围"><option value="local">local（仅本机）</option><option value="lan">lan（指定网段）</option><option value="tailscale">tailscale</option></select></label>',
    '    <label v-if="visibility.management.scope === \'lan\'">LAN 网段 <input type="text" v-model="visibility.management.networksText" placeholder="192.168.1.0/24, 10.0.0.5/32" aria-label="LAN 网段" /></label>',
    '    <button class="btn btn-sm" type="button" @click="visibilityPreviewManagement">预览影响</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.management.preview" @click="visibilityApplyManagement">确认应用管理范围</button>',
    '    <p class="detail-hint" v-if="visibility.management.preview">当前会话失联风险：{{ visibility.management.preview.losesSessionAccess ? "是" : "否" }}；确认摘要：{{ visibility.management.preview.confirmationDigest }}</p>',
    '    <p class="path-alias-error" v-if="visibility.management.error">{{ visibility.management.error }}</p>',
    '    <p class="detail-hint">本机恢复通道：<code>http://127.0.0.1:{{ visibility.managerPort || 17800 }}/</code>（变更不关闭回环管理）</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="defaults"><legend>2. 工作区应用默认值（仅私有、仅新实例、不追溯）</legend>',
    '    <label><input type="checkbox" value="lan" v-model="visibility.defaults.private" /> LAN</label>',
    '    <label><input type="checkbox" value="tailscale" v-model="visibility.defaults.private" /> Tailscale</label>',
    '    <button class="btn btn-sm" type="button" @click="visibilityPreviewDefaults">预览默认值</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.defaults.preview" @click="visibilityApplyDefaults">确认应用默认值</button>',
    '    <p class="detail-hint">inbox 投递与后续新导入采用该默认值；已有实例不改。界面与 API 均拒绝 public 默认值。</p>',
    '    <p class="path-alias-error" v-if="visibility.defaults.error">{{ visibility.defaults.error }}</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="outlet"><legend>3. 工作区公网出口</legend>',
    '    <p>状态：<strong>{{ visibility.outletEnabled ? "已激活" : "未激活" }}</strong>；依赖实例：{{ ((visibility.snapshot && visibility.snapshot.outlet && visibility.snapshot.outlet.dependencies) || []).length }} 个</p>',
    '    <button class="btn btn-sm" type="button" @click="visibilityPreviewOutlet(!visibility.outletEnabled)">预览{{ visibility.outletEnabled ? "停用" : "激活" }}出口</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.outletPreview" @click="visibilityApplyOutlet">确认{{ visibility.outletPreview && visibility.outletPreview.enabled ? "激活" : "停用" }}出口</button>',
    '    <p class="detail-hint" v-if="visibility.outletPreview">将影响 {{ (visibility.outletPreview.preview.dependencies || []).map(function(d){return d.instance_id;}).join(", ") || "无" }}；{{ visibility.outletPreview.preview.reenableRule }}</p>',
    '    <p class="path-alias-error" v-if="visibility.outletError">{{ visibility.outletError }}</p>',
    '    <p class="detail-hint">只检查自身网关能力；不检测、不登记任何上层代理/域名/凭据。空出口不公开应用，重新启用不复活旧授权。</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="instance-private"><legend>4. 实例私网设置（独立于公网发布与地址显示）</legend>',
    '    <p class="detail-hint">允许来源多选；从集合切回单项不会静默丢授权，地址显示切换不改变策略。未授权链接不可点击。</p>',
    '    <div class="visibility-instance-row" v-for="inst in visibilityTargetInstances()" :key="\'priv-\' + inst.instanceId" :data-instance-id="inst.instanceId" data-instance-section="private">',
    '      <div><strong>{{ inst.instanceId }}</strong> <span class="cell-muted">{{ inst.statusLabel }} · {{ inst.reason }}</span>；已授权私网：{{ ((inst.authorized && inst.authorized["private"]) || []).join(", ") || "无" }}</div>',
    '      <label><input type="checkbox" :checked="hasVisibilityPrivate(inst.instanceId, \'lan\')" @change="visibilityToggleInstancePrivate(inst.instanceId, \'lan\', $event.target.checked)" /> LAN</label>',
    '      <label><input type="checkbox" :checked="hasVisibilityPrivate(inst.instanceId, \'tailscale\')" @change="visibilityToggleInstancePrivate(inst.instanceId, \'tailscale\', $event.target.checked)" /> Tailscale</label>',
    '      <button class="btn btn-sm" type="button" @click="visibilityPreviewInstancePrivate(inst.instanceId)">预览私网变更</button>',
    '      <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.instancePrivatePreview[inst.instanceId]" @click="visibilityApplyInstancePrivate(inst.instanceId)">确认应用私网变更</button>',
    '      <div class="visibility-preview" v-if="visibility.instancePrivatePreview[inst.instanceId]">',
    '        <p v-if="visibility.instancePrivatePreview[inst.instanceId].blocked">阻塞原因：{{ (visibility.instancePrivatePreview[inst.instanceId].blocked_reasons || []).join("；") }}</p>',
    '        <p>确认摘要：{{ visibility.instancePrivatePreview[inst.instanceId].confirmation_digest }}；变更：{{ (visibility.instancePrivatePreview[inst.instanceId].added || []).length }} 增 / {{ (visibility.instancePrivatePreview[inst.instanceId].removed || []).length }} 撤</p>',
    '      </div>',
    '      <p class="path-alias-error" v-if="visibility.instanceError[inst.instanceId]">{{ visibility.instanceError[inst.instanceId] }}</p>',
    '    </div>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="instance-public"><legend>5. 实例公网发布（逐实例授权）</legend>',
    '    <p class="detail-hint">公网必须显式二选一（loopback 仅回环回源 / direct 直接对外），预览后确认；不检测上层代理。切换方式或扩大范围必须重新预览确认，旧预览不可复用。撤回公网保留私网授权。</p>',
    '    <div class="visibility-instance-row" v-for="inst in visibilityTargetInstances()" :key="\'pub-\' + inst.instanceId" :data-instance-id="inst.instanceId" data-instance-section="public">',
    '      <div><strong>{{ inst.instanceId }}</strong> <span class="cell-muted">{{ inst.statusLabel }} · {{ inst.reason }}</span></div>',
    '      <label>接入方式（必须二选一） <select v-model="visibility.instanceMode[inst.instanceId]" :aria-label="\'实例 \' + inst.instanceId + \' 公网接入方式\'"><option value="">请选择接入方式</option><option value="loopback">loopback（仅回环，供自带代理/隧道回源）</option><option value="direct">direct（直接对外监听）</option></select></label>',
    '      <template v-if="visibility.instanceMode[inst.instanceId]">',
    '        <input type="text" v-model="visibility.instanceHost[inst.instanceId]" :placeholder="visibility.instanceMode[inst.instanceId] === \'loopback\' ? \'回环地址，如 127.0.0.1\' : \'明确非回环地址，如 203.0.113.10（禁止通配）\'" :aria-label="\'实例 \' + inst.instanceId + \' 公网监听地址\'" />',
    '        <input type="number" v-model.number="visibility.instancePort[inst.instanceId]" placeholder="网关专用端口" :aria-label="\'实例 \' + inst.instanceId + \' 公网监听端口\'" />',
    '        <span class="detail-hint" v-if="visibility.instanceMode[inst.instanceId] === \'direct\'">实际协议：http；对外监听由地址与端口决定，不隐式增加 IPv6/全网卡，不宣称公网必达或可信证书</span>',
    '        <span class="detail-hint" v-else>仅在指定回环地址监听；不是互联网链接，代理缺失不会转为直接对外</span>',
    '      </template>',
    '      <button class="btn btn-sm" type="button" @click="visibilityPreflight(inst.instanceId)">公开前自检</button>',
    '      <button class="btn btn-sm" type="button" @click="visibilityPreviewInstance(inst.instanceId)">预览公网发布/切换</button>',
    '      <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.instancePreview[inst.instanceId]" @click="visibilityApplyInstance(inst.instanceId)">确认应用公网发布</button>',
    '      <button class="btn btn-sm btn-warn" type="button" @click="visibilityPreviewRevoke(inst.instanceId)">预览单独撤回公网</button>',
    '      <button class="btn btn-sm btn-danger" type="button" :disabled="!visibility.revokePreview[inst.instanceId]" @click="visibilityApplyRevoke(inst.instanceId)">确认只撤回公网</button>',
    '      <div class="visibility-preview" v-if="visibility.preflight[inst.instanceId]">',
    '        <p>公开前自检（全部通过：{{ visibility.preflight[inst.instanceId].allPassed ? "是" : "否，未知项不会默认通过" }}）</p>',
    '        <ul><li v-for="chk in visibility.preflight[inst.instanceId].checks" :key="chk.name">{{ chk.name }}：{{ chk.status }} — {{ chk.message }}</li></ul>',
    '      </div>',
    '      <div class="visibility-preview" v-if="visibility.instancePreview[inst.instanceId]">',
    '        <p v-if="visibility.instancePreview[inst.instanceId].blocked">阻塞原因：{{ (visibility.instancePreview[inst.instanceId].blocked_reasons || []).join("；") }}</p>',
    '        <p>确认摘要：{{ visibility.instancePreview[inst.instanceId].confirmation_digest }}；需要确认：{{ visibility.instancePreview[inst.instanceId].requires_confirmation ? "是" : "否" }}；目标方式：{{ visibility.instancePreview[inst.instanceId].mode }}</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].mode === \'direct\'">实际协议：{{ visibility.instancePreview[inst.instanceId].protocol }}；对外监听：{{ visibility.instancePreview[inst.instanceId].listen_host }}:{{ visibility.instancePreview[inst.instanceId].listen_port }}（{{ visibility.instancePreview[inst.instanceId].address_family }}）</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].warnings">提示：{{ (visibility.instancePreview[inst.instanceId].warnings || []).join("；") }}</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].loopback_guide">回源地址（仅回环，不是互联网链接）：<code>{{ visibility.instancePreview[inst.instanceId].loopback_guide.origin }}</code> <button class="btn btn-sm" type="button" @click="visibilityCopyLoopback(inst.instanceId)">复制回源地址</button></p>',
    '        <ul v-if="visibility.instancePreview[inst.instanceId].security_checks"><li v-for="chk in visibility.instancePreview[inst.instanceId].security_checks" :key="chk.name">{{ chk.name }}：{{ chk.status }} — {{ chk.message }}</li></ul>',
    '      </div>',
    '      <p class="path-alias-error" v-if="visibility.instanceError[inst.instanceId]">{{ visibility.instanceError[inst.instanceId] }}</p>',
    '      <p class="visibility-public-risk" v-if="inst.possiblyPublic && inst.status !== \'effective\'" role="alert">可能仍公开：{{ inst.reason }}</p>',
    '      <ul class="visibility-recommended" v-if="(inst.recommendedUrls || []).length" aria-label="可用访问地址"><li v-for="u in inst.recommendedUrls" :key="u.kind + u.url">{{ u.kind }}：{{ u.url }}<span v-if="u.note">（{{ u.note }}）</span></li></ul>',
    '      <p class="detail-hint" v-for="w in (inst.addressWarnings || [])" :key="w">地址提示：{{ w }}</p>',
    '    </div>',
    '  </fieldset>',
    '</section>',
    '<section class="panel">',
    '  <div class="panel-head">',
    "    <h2>实例</h2>",
    '    <div class="filter">',
    '      <input type="search" class="filter-input" placeholder="搜索名称 / ID / 技术栈…" autocomplete="off" aria-label="搜索实例" v-model="filters.search" />',
    '      <select class="filter-select" title="按状态筛选" aria-label="按状态筛选" v-model="filters.status">',
    '        <option value="">全部状态</option>',
    '        <option value="running">运行中</option><option value="stopped">已停止</option>',
    '        <option value="pending">待识别</option><option value="building">构建中</option>',
    '        <option value="failed">失败</option><option value="queued">排队中</option>',
    '        <option value="gateway_down">网关不可达</option><option value="config_invalid">配置无效</option>',
    "      </select>",
    '      <select class="filter-select" title="按形态筛选" aria-label="按形态筛选" v-model="filters.form">',
    '        <option value="">全部形态</option>',
    '        <option value="shared-static">静态站点</option><option value="container">容器</option>',
    "      </select>",
    '      <label><input type="checkbox" v-model="filters.pending" /> 仅待处理/失败</label>',
    '      <label title="琥珀色竖条 = 同一原始 zip 重复导入产生的冗余实例（保留每组最早导入者）"><input type="checkbox" v-model="filters.redundant" /> 仅冗余</label>',
    '      <button class="btn btn-sm btn-warn" title="移除同包重复导入的冗余实例（保留每组最早者）；携带独立配置（路径别名 / buildEnv）的实例默认跳过" @click="openRedundantDialog">批量删除冗余</button>',
    '      <span v-if="redundantCount" class="redundant-hint">琥珀竖条 = 同源 zip 重复导入，保留最早者；携带独立配置（别名 / buildEnv）的实例清理时自动跳过</span>',
    '      <button class="btn btn-sm" title="从本机文件夹导入（复制进工作区，非就地运行）" @click="openFolderImport">导入文件夹</button>',
    '      <button class="btn btn-sm" title="从 GitHub 仓库导入（浅克隆后复制进工作区；本机与局域网均可）" @click="openGitImport">从 GitHub 导入</button>',
    "    </div>",
    "  </div>",
    '  <div class="table-wrap">',
    '    <table class="instances">',
    "      <thead><tr>",
    "        <th>名称</th><th>状态</th><th>期望</th><th>形态</th><th>族</th><th>运行层</th>",
    '        <th>技术栈</th><th>访问地址 <button class="address-toggle" type="button" role="switch" :aria-checked="String(addressMode === \'tailscale\')" aria-label="使用 Tailscale 访问地址" @click="toggleAddressMode($event)"><span class="address-toggle-track" aria-hidden="true"></span><span class="address-toggle-label">{{ addressMode === \'tailscale\' ? "tailscale" : "局域网" }}</span></button></th><th>端口</th><th>资源</th><th>浏览量</th><th>更新时间</th><th class="col-ops">操作</th>',
    "      </tr></thead>",
    '      <tbody v-html="tbodyHtml" @click="onTableClick"></tbody>',
    "    </table>",
    "  </div>",
    "</section></main>",
    '<div class="network-toast" role="status" aria-live="polite" :hidden="!networkToast.show" :style="{left: networkToast.x + \'px\', top: networkToast.y + \'px\'}">{{ networkToast.msg }}</div>',
    // 详情抽屉
    '<aside class="drawer" :hidden="!drawer.open" :aria-hidden="String(!drawer.open)">',
    '  <div class="drawer-head"><h2>{{ drawer.title || "实例详情" }}</h2>',
    '    <button class="btn btn-ghost" title="关闭" aria-label="关闭详情" @click="closeDetail">✕</button></div>',
    '  <div class="drawer-body" v-html="drawer.body" @click="onDrawerClick"></div>',
    "</aside>",
    '<div class="drawer-mask" :hidden="!drawer.open" @click="closeDetail"></div>',
    // 日志
    '<div class="modal" :hidden="!logs.open">',
    '  <div class="modal-inner"><div class="modal-head">',
    '    <h2>{{ logs.title }}</h2>',
    '    <div class="logs-controls">',
    '      <select v-model="logs.category" aria-label="日志类别" @change="onLogsCategoryChange">',
    '        <option value="run">run</option><option value="build">build</option><option value="gateway">gateway</option><option value="import">import</option><option value="scan">scan</option>',
    "      </select>",
    '      <button class="btn btn-ghost" title="刷新日志" aria-label="刷新日志" @click="fetchLogs(logs.instanceId, logs.category)">↻</button>',
    '      <button class="btn btn-ghost" title="关闭日志" aria-label="关闭日志" @click="closeLogs">✕</button>',
    "    </div></div>",
    '    <pre class="logs-content">{{ logs.content }}</pre>',
    "  </div></div>",
    // token
    '<div class="modal" :hidden="!needToken">',
    '  <div class="token-box"><h2>需要 API token</h2>',
    '    <p>请输入管理页 token（由 <code>lwa manager on</code> / <code>lwa manager start</code> 输出；本机 127.0.0.1 访问免 token）：</p>',
    '    <div class="token-input-wrap">',
    '      <input id="token-input" :type="tokenVisible ? \'text\' : \'password\'" placeholder="API token" autocomplete="off" aria-label="API token" v-model="tokenInput" @keydown.enter="submitToken" />',
    '      <button type="button" class="token-visibility-btn" @click="toggleTokenVisibility"',
    '        :aria-label="tokenVisible ? \'隐藏 token\' : \'显示 token\'"',
    '        :title="tokenVisible ? \'隐藏\' : \'显示\'">',
    '        <svg v-if="!tokenVisible" class="token-visibility-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">',
    '          <path fill="currentColor" d="M12 5c-5 0-9.27 3.11-11 7 1.73 3.89 6 7 11 7s9.27-3.11 11-7c-1.73-3.89-6-7-11-7zm0 12a5 5 0 1 1 0-10 5 5 0 0 1 0 10zm0-8a3 3 0 1 0 0 6 3 3 0 0 0 0-6z"/>',
    "        </svg>",
    '        <svg v-else class="token-visibility-icon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">',
    '          <path fill="currentColor" d="M2.1 3.51 3.51 2.1l18.39 18.39-1.41 1.41-3.28-3.28A11.7 11.7 0 0 1 12 19c-5 0-9.27-3.11-11-7a12.7 12.7 0 0 1 4.68-5.41L2.1 3.51zM12 7a5 5 0 0 1 4.9 6.09l-1.57-1.57A3 3 0 0 0 12 9a3 3 0 0 0-.52.05L9.9 7.47A4.9 4.9 0 0 1 12 7zm0 10c1.2 0 2.33-.24 3.36-.67l-1.6-1.6A3 3 0 0 1 9.27 10.9L7.7 9.33A4.98 4.98 0 0 0 12 17zM12 5c5 0 9.27 3.11 11 7a12.8 12.8 0 0 1-3.16 4.33l-1.45-1.45A10.7 10.7 0 0 0 21.05 12 10.7 10.7 0 0 0 12 7c-.5 0-1 .04-1.48.11L8.96 5.55C9.92 5.2 10.94 5 12 5z"/>',
    "        </svg>",
    "      </button>",
    "    </div>",
    '    <div class="token-actions"><button class="btn btn-primary" @click="submitToken">进入</button></div>',
    '    <p class="token-hint">token 保存在浏览器 sessionStorage，关闭标签页即清除。从局域网打开新标签时可用 <code>?token=</code> 传递（会进入浏览器历史与可能的访问日志，用后请从地址栏清除）。</p>',
    "  </div></div>",
    // 路径别名
    '<div class="modal" :hidden="!pathAlias.open">',
    '  <div class="modal-inner path-alias-box"><div class="modal-head">',
    '    <h2>{{ pathAlias.title }}</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭路径别名" @click="closePathAlias">✕</button></div>',
    '    <p class="path-alias-hint">设置后可通过统一入口 <code>http://&lt;LAN-IP&gt;:&lt;staticGatewayPort&gt;/&lt;slug&gt;/</code> 访问（Caddy 模式）。</p>',
    '    <label class="path-alias-field"><span>别名 slug</span>',
    '      <input type="text" placeholder="my-app-demo" autocomplete="off" spellcheck="false" v-model="pathAlias.value" @keydown.enter="savePathAlias" /></label>',
    '    <label class="path-alias-field path-alias-checkbox">',
    '      <input type="checkbox" v-model="pathAlias.skipCompatCheck" />',
    '      <span>跳过兼容检查（不跑别名入口活验证；仅在你确认构建已带 <code>--base=/{slug}/</code> 时使用）</span></label>',
    '    <p class="path-alias-error" :hidden="!pathAlias.error">{{ pathAlias.error }}</p>',
    '    <div class="path-alias-actions">',
    '      <button class="btn btn-ghost" type="button" @click="clearPathAlias">清除别名</button>',
    '      <div class="path-alias-actions-main">',
    '        <button class="btn btn-ghost" type="button" @click="closePathAlias">取消</button>',
    '        <button class="btn btn-primary" type="button" @click="savePathAlias">保存</button>',
    "      </div></div></div></div>",
    // CHK-252：验证探针编辑
    '<div class="modal" :hidden="!verification.open">',
    '  <div class="modal-inner path-alias-box verification-box"><div class="modal-head">',
    '    <h2>{{ verification.title }}</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭验证探针" @click="closeVerification">✕</button></div>',
    '    <p class="path-alias-hint" v-if="verification.loading">加载中…</p>',
    '    <template v-else>',
    '      <p class="path-alias-hint">用户显式探针才会作为就绪门槛；契约中 guessed/discovered 探针默认仅诊断。</p>',
    '      <label class="path-alias-field path-alias-checkbox">',
    '        <input type="checkbox" v-model="verification.disableAutoProbes" />',
    '        <span>关闭自动探针（不执行 guessed/discovered）</span></label>',
    '      <div class="verification-probe-list" v-if="verification.probes.length">',
    '        <p class="detail-hint">用户探针</p>',
    '        <ul><li v-for="(p, idx) in verification.probes" :key="idx">',
    '          <code>{{ p.path }}</code> → {{ p.expectedStatus }}',
    '          <button class="btn btn-ghost btn-sm" type="button" @click="removeVerificationProbe(idx)">删除</button>',
    "        </li></ul></div>",
    '      <label class="path-alias-field"><span>新增就绪探针路径</span>',
    '        <input type="text" placeholder="/health" autocomplete="off" spellcheck="false" v-model="verification.newPath" @keydown.enter="addVerificationProbe" /></label>',
    '      <label class="path-alias-field"><span>期望状态码</span>',
    '        <input type="number" min="100" max="599" v-model.number="verification.newExpectedStatus" /></label>',
    '      <div class="verification-effective" v-if="verification.effectiveProbes.length">',
    '        <p class="detail-hint">有效探针（合并后）</p>',
    '        <ul><li v-for="(p, idx) in verification.effectiveProbes" :key="\'eff-\'+idx">',
    '          <code>{{ p.path }}</code> · mandatory={{ p.isMandatory }} · {{ p.source }}',
    "        </li></ul></div>",
    '    </template>',
    '    <p class="path-alias-error" :hidden="!verification.error">{{ verification.error }}</p>',
    '    <div class="path-alias-actions">',
    '      <button class="btn btn-ghost" type="button" :disabled="verification.saving" @click="resetVerification">恢复默认</button>',
    '      <div class="path-alias-actions-main">',
    '        <button class="btn btn-ghost" type="button" @click="closeVerification">取消</button>',
    '        <button class="btn btn-primary" type="button" :disabled="verification.saving || verification.loading" @click="addVerificationProbe">添加</button>',
    '        <button class="btn btn-primary" type="button" :disabled="verification.saving || verification.loading" @click="saveVerification">{{ verification.saving ? "保存中…" : "保存" }}</button>',
    "      </div></div></div></div>",
    // IMP-047：文件夹源导入
    '<div class="modal" :hidden="!folderImport.open">',
    '  <div class="modal-inner path-alias-box"><div class="modal-head">',
    '    <h2>从文件夹导入</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭" @click="closeFolderImport">✕</button></div>',
    '    <p class="path-alias-hint">填写 <strong>LWA 所在机器</strong>上的文件夹绝对路径；内容会<strong>复制</strong>进工作区（非就地运行）。请选<strong>项目根或 dist/</strong>（含 index.html / package.json），不要只选 src/。本机访问时可点「选择文件夹」用系统对话框挑选。</p>',
    '    <label class="path-alias-field"><span>源目录路径</span>',
    '      <div class="path-with-browse">',
    '        <input type="text" placeholder="/home/user/my-site" autocomplete="off" spellcheck="false" v-model="folderImport.sourceDir" @keydown.enter="doFolderImport" />',
    '        <button class="btn btn-sm" type="button" title="在 LWA 本机打开目录选择器（仅 loopback）" :disabled="!canPickFolder() || folderImport.picking || folderImport.submitting" @click="pickFolder">{{ folderImport.picking ? "选择中…" : "选择文件夹" }}</button>',
    "      </div>",
    '      <p class="path-browse-note" v-if="!canPickFolder()">当前非本机地址访问：选择器已禁用，请粘贴 LWA 机器上的绝对路径（或改用 http://127.0.0.1 打开管理页）。</p>',
    "    </label>",
    '    <label class="path-alias-field"><span>实例名称（可选）</span>',
    '      <input type="text" placeholder="留空则用目录名" autocomplete="off" spellcheck="false" v-model="folderImport.name" @keydown.enter="doFolderImport" /></label>',
    '    <label class="path-alias-field"><span>路径别名（可选）</span>',
    '      <input type="text" placeholder="my-slug" autocomplete="off" spellcheck="false" v-model="folderImport.pathAlias" @keydown.enter="doFolderImport" /></label>',
    '    <p class="path-alias-error" :hidden="!folderImport.error">{{ folderImport.error }}</p>',
    '    <div class="path-alias-actions">',
    '      <div class="path-alias-actions-main">',
    '        <button class="btn btn-ghost" type="button" @click="closeFolderImport">取消</button>',
    '        <button class="btn btn-primary" type="button" :disabled="folderImport.submitting || folderImport.picking" @click="doFolderImport">{{ folderImport.submitting ? "导入中…" : "导入" }}</button>',
    "      </div></div></div></div>",
    // IMP-065：GitHub 源导入（不限 loopback）
    '<div class="modal" :hidden="!gitImport.open">',
    '  <div class="modal-inner path-alias-box"><div class="modal-head">',
    '    <h2>从 GitHub 导入</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭" @click="closeGitImport">✕</button></div>',
    '    <p class="path-alias-hint">填写<strong>公开</strong> GitHub 仓库地址（形如 <code>https://github.com/&lt;owner&gt;/&lt;repo&gt;</code>），LWA 会在宿主机<strong>浅克隆</strong>后复制进工作区运行。私有仓需要在 <strong>LWA 所在机器</strong>上配置好 git 凭据（credential helper / gh auth）；代理同样配置在宿主机（<code>https_proxy</code>）。本机与局域网（带 token）均可操作。</p>',
    '    <label class="path-alias-field"><span>仓库地址（必填）</span>',
    '      <input type="text" placeholder="https://github.com/owner/repo" autocomplete="off" spellcheck="false" v-model="gitImport.url" @keydown.enter="doGitImport" /></label>',
    '    <label class="path-alias-field"><span>分支 / 标签（可选）</span>',
    '      <input type="text" placeholder="留空跟默认分支" autocomplete="off" spellcheck="false" v-model="gitImport.ref" @keydown.enter="doGitImport" /></label>',
    '    <label class="path-alias-field"><span>子目录（可选，monorepo）</span>',
    '      <input type="text" placeholder="如 frontend（留空扫整仓）" autocomplete="off" spellcheck="false" v-model="gitImport.subdir" @keydown.enter="doGitImport" /></label>',
    '    <label class="path-alias-field"><span>实例名称（可选）</span>',
    '      <input type="text" placeholder="留空则用仓库名" autocomplete="off" spellcheck="false" v-model="gitImport.name" @keydown.enter="doGitImport" /></label>',
    '    <label class="path-alias-field"><span>路径别名（可选）</span>',
    '      <input type="text" placeholder="my-slug" autocomplete="off" spellcheck="false" v-model="gitImport.pathAlias" @keydown.enter="doGitImport" /></label>',
    '    <p class="path-alias-error" :hidden="!gitImport.error">{{ gitImport.error }}</p>',
    '    <div class="path-alias-actions">',
    '      <div class="path-alias-actions-main">',
    '        <button class="btn btn-ghost" type="button" @click="closeGitImport">取消</button>',
    '        <button class="btn btn-primary" type="button" :disabled="gitImport.submitting" @click="doGitImport">{{ gitImport.submitting ? "克隆中…" : "导入" }}</button>',
    "      </div></div></div></div>",
    '<div class="modal" :hidden="!pageview.open">',
    '  <div class="modal-inner pageview-box"><div class="modal-head">',
    '    <h2>{{ pageview.title }}</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭浏览量" @click="closePageview">✕</button></div>',
    '    <div class="pageview-body" v-html="pageview.body"></div>',
    "  </div></div>",
    // IMP-035：双阶段删除确认
    '<div class="modal" :hidden="!buildProxy.open" role="dialog" aria-modal="true" aria-labelledby="build-proxy-title">',
    '  <div class="modal-inner path-alias-box"><div class="modal-head">',
    '    <h2 id="build-proxy-title">构建代理</h2><button class="modal-x" type="button" @click="closeBuildProxy" aria-label="关闭">×</button>',
    "  </div>",
    '    <p class="path-alias-hint">启用后，下一次镜像构建的容器内安装命令和宿主机前端安装会走这个地址；已经运行的应用不使用它。填本机回环地址（如 http://127.0.0.1:10808）时，容器内会改用 host.docker.internal 访问宿主机，代理需开启「允许局域网连接」。拉取基础镜像由 Docker daemon 执行，需要时请在 Docker 设置里单独配置代理。</p>',
    '    <label class="build-proxy-enable"><input type="checkbox" v-model="buildProxy.draftEnabled" /> <span>启用</span></label>',
    '    <label class="remove-dialog-field"><span>代理地址</span>',
    '      <input type="text" placeholder="http://127.0.0.1:10808" autocomplete="off" spellcheck="false" :disabled="buildProxy.detecting" v-model="buildProxy.draftUrl" @keydown.enter="saveBuildProxy" /></label>',
    '    <label class="build-proxy-enable"><input type="checkbox" v-model="buildProxy.draftHostNetwork" /> <span>构建使用宿主网络（原生 Linux Docker 且代理只监听 127.0.0.1 时勾选）</span></label>',
    '    <button class="btn" type="button" :disabled="buildProxy.detecting || buildProxy.submitting" @click="detectBuildProxy">{{ buildProxy.detecting ? "检测中…" : "检测系统代理" }}</button>',
    '    <p class="path-alias-error" :hidden="!buildProxy.error">{{ buildProxy.error }}</p>',
    '    <div class="remove-dialog-actions">',
    '      <button class="btn" type="button" :disabled="buildProxy.submitting || buildProxy.detecting" @click="closeBuildProxy">取消</button>',
    '      <button class="btn btn-primary" type="button" :disabled="buildProxy.submitting || buildProxy.detecting" @click="saveBuildProxy">{{ buildProxy.submitting ? "保存中…" : "保存" }}</button>',
    "    </div>",
    "  </div>",
    "</div>",
    '<div class="modal" :hidden="!removeDialog.open" role="dialog" aria-modal="true" aria-labelledby="remove-dialog-title">',
    '  <div class="modal-inner remove-dialog-box"><div class="modal-head">',
    '    <h2 id="remove-dialog-title">删除实例</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭删除确认" @click="closeRemoveDialog" :disabled="removeDialog.submitting">✕</button></div>',
    '    <div class="remove-dialog-meta">',
    '      <p><strong>{{ removeDialog.instanceName }}</strong></p>',
    '      <p class="remove-dialog-id">ID：<code>{{ removeDialog.instanceId }}</code> · 状态：{{ statusLabel(removeDialog.status) }}</p>',
    "    </div>",
    // step 1
    '    <div v-if="removeDialog.step === 1" class="remove-dialog-step">',
    '      <p class="remove-dialog-hint">请选择删除范围（默认更安全的「仅移除」）：</p>',
    '      <label class="remove-option"><input type="radio" value="keep" v-model="removeDialog.mode" />',
    '        <span><strong>仅移除</strong> — 停服并清理登记，保留 <code>apps/&lt;id&gt;/</code> 项目文件</span></label>',
    '      <label class="remove-option"><input type="radio" value="purge" v-model="removeDialog.mode" />',
    '        <span><strong>彻底删除</strong> — 停服、清登记，并删除项目文件与数据（不可恢复）</span></label>',
    '      <div class="remove-dialog-actions">',
    '        <button class="btn btn-ghost" type="button" @click="closeRemoveDialog">取消</button>',
    '        <button class="btn btn-primary" type="button" @click="advanceRemoveDialog">继续</button>',
    "      </div></div>",
    // step 2 / force
    '    <div v-else class="remove-dialog-step">',
    '      <p class="remove-dialog-hint" v-if="!removeDialog.needForce">',
    '        {{ removeDialog.mode === "purge" ? "即将彻底删除项目文件与数据。" : "即将仅移除登记并停服，保留项目文件。" }}',
    '        请输入完整项目 ID 以确认：</p>',
    '      <p class="remove-dialog-warn" v-if="removeDialog.needForce" role="alert">',
    '        该实例 <code>data/</code> 目录非空。强制删除后数据不可恢复。请再次确认。</p>',
    '      <label class="remove-dialog-field"><span>项目 ID</span>',
    '        <input type="text" autocomplete="off" spellcheck="false" v-model="removeDialog.confirmId" :disabled="removeDialog.submitting" @keydown.enter="submitRemoveDialog" /></label>',
    "      <label class=\"remove-option\" v-if=\"removeDialog.mode === 'purge' && !removeDialog.needForce\">",
    '        <input type="checkbox" v-model="removeDialog.acknowledgeIrreversible" :disabled="removeDialog.submitting" />',
    '        <span>我理解数据不可恢复</span></label>',
    '      <label class="remove-option" v-if="removeDialog.needForce">',
    '        <input type="checkbox" v-model="removeDialog.acknowledgeForce" :disabled="removeDialog.submitting" />',
    '        <span>我确认强制删除非空 data/（不可恢复）</span></label>',
    '      <p class="remove-dialog-error" :hidden="!removeDialog.error">{{ removeDialog.error }}</p>',
    '      <div class="remove-dialog-actions">',
    '        <button class="btn btn-ghost" type="button" @click="backRemoveDialog" :disabled="removeDialog.submitting">上一步</button>',
    '        <button class="btn btn-ghost" type="button" @click="closeRemoveDialog" :disabled="removeDialog.submitting">取消</button>',
    '        <button class="btn btn-danger" type="button" @click="submitRemoveDialog" :disabled="!canSubmitRemoveDialog() || removeDialog.submitting">',
    '          {{ removeDialog.submitting ? "删除中…" : (removeDialog.needForce ? "强制彻底删除" : (removeDialog.mode === "purge" ? "确认彻底删除" : "确认仅移除")) }}',
    "        </button>",
    "      </div></div>",
    "  </div></div>",
    // issue #31：批量删除冗余确认（列明细 + 护栏提示，替代原生 confirm）
    '<div class="modal" :hidden="!redundantDialog.open" role="dialog" aria-modal="true" aria-labelledby="redundant-dialog-title">',
    '  <div class="modal-card redundant-modal-card">',
    '    <div class="modal-header"><h2 id="redundant-dialog-title">批量删除冗余实例</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭批量删除冗余" @click="closeRedundantDialog" :disabled="redundantDialog.submitting">✕</button></div>',
    '    <div class="modal-body">',
    '      <p class="remove-dialog-hint">以下 {{ redundantInstances.length }} 个实例与同源 zip 的更早实例重复（行首琥珀竖条）。清理<b>保留每组最早导入者</b>，最早者与唯一实例不受影响。</p>',
    '      <div class="redundant-table-scroll"><table class="redundant-dialog-table">',
    '        <thead><tr><th>实例</th><th>状态</th><th>别名</th><th>更新时间</th><th>处置</th><th>保留</th></tr></thead>',
    '        <tbody>',
    '          <tr v-for="i in redundantInstances" :key="i.id">',
    '            <td><code>{{ i.id }}</code><span class="cell-muted">{{ i.name ? " · " + i.name : "" }}</span></td>',
    '            <td>{{ statusLabel(i.status) }}</td>',
    '            <td>{{ i.pathAlias ? "/" + i.pathAlias + "/" : "—" }}</td>',
    '            <td>{{ i.updatedAt || "—" }}</td>',
    '            <td v-if="redundantRemovalReasons(i).length" class="remove-dialog-warn">将跳过：{{ redundantRemovalReasons(i).join("；") }}</td>',
    '            <td v-else class="cell-muted">{{ i.configLossReasons && i.configLossReasons.length ? "将移除（含独立配置）" : "将移除" }}</td>',
    '            <td><button class="btn btn-sm" @click="acknowledgeRedundant(i.id)" :disabled="redundantDialog.submitting">有意保留</button></td>',
    "          </tr>",
    "        </tbody>",
    "      </table></div>",
    '      <label v-if="redundantGuardedCount"><input type="checkbox" v-model="redundantDialog.allowConfigLoss" :disabled="redundantDialog.submitting">我确认允许丢失这些实例的独立配置（别名、构建环境）</label>',
    '      <p class="remove-dialog-warn">运行中或过渡态实例始终跳过，请先停止。可清理 {{ redundantDeletableCount }} 个；0 个时不能确认。</p>',
    '      <p class="remove-dialog-error" :hidden="!redundantDialog.error">{{ redundantDialog.error }}</p>',
    '    </div>',
    '    <div class="modal-footer" style="display:flex; justify-content:flex-end; gap:0.5rem;">',
    '      <button class="btn btn-ghost" type="button" @click="closeRedundantDialog" :disabled="redundantDialog.submitting">取消</button>',
    '      <button class="btn btn-danger" type="button" @click="submitRedundantDialog" :disabled="redundantDialog.submitting || !redundantDeletableCount">',
    '        {{ redundantDialog.submitting ? "清理中…" : "确认清理" }}',
    "      </button>",
    '    </div>',
    "  </div>",
    "</div>",
    // C.R03：降级确认弹窗
    '<div class="modal" :hidden="!fallbackDialog.open" role="dialog" aria-modal="true" aria-labelledby="fallback-dialog-title">',
    '  <div class="modal-card">',
    '    <div class="modal-header"><h2 id="fallback-dialog-title">部署降级确认</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭降级确认" @click="cancelFallback" :disabled="fallbackDialog.submitting">✕</button></div>',
    '    <div class="modal-body">',
    '      <p>实例 <code>{{ fallbackDialog.instanceId }}</code> 的 top-1 候选部署失败：</p>',
    '      <p class="remove-dialog-warn" role="alert" style="white-space: pre-wrap; word-break: break-all;">{{ fallbackDialog.primaryFailure }}</p>',
    '      <p v-if="fallbackDialog.candidates.length">存在 {{ fallbackDialog.candidates.length }} 个等价 fallback 候选：</p>',
    '      <ul v-if="fallbackDialog.candidates.length" class="instance-meta-list" style="margin: 0.5rem 0; padding-left: 1.5rem;">',
    '        <li v-for="c in fallbackDialog.candidates" :key="c.index">',
    '          <strong>#{{ c.index }}</strong> {{ c.kind }}（tier={{ c.confidenceTier }}）',
    '        </li>',
    '      </ul>',
    '      <p class="remove-dialog-hint">确认后将自动降级到等价候选并重试启动。取消则保持当前状态。</p>',
    '    </div>',
    '    <div class="modal-footer" style="display:flex; justify-content:flex-end; gap:0.5rem;">',
    '      <button class="btn btn-ghost" type="button" @click="cancelFallback" :disabled="fallbackDialog.submitting">取消</button>',
    '      <button class="btn btn-primary" type="button" @click="confirmFallback" :disabled="fallbackDialog.submitting">',
    '        {{ fallbackDialog.submitting ? "降级中…" : "确认降级" }}',
    '      </button>',
    '    </div>',
    '  </div>',
    '</div>',
    // S3-01：版本回滚二次确认（D8 范围说明）
    '<div class="modal" :hidden="!rollbackDialog.open" role="dialog" aria-modal="true" aria-labelledby="rollback-dialog-title">',
    '  <div class="modal-card">',
    '    <div class="modal-header"><h2 id="rollback-dialog-title">回滚确认</h2>',
    '    <button class="btn btn-ghost" type="button" title="关闭" aria-label="关闭回滚确认" @click="closeRollbackDialog" :disabled="rollbackDialog.submitting">✕</button></div>',
    '    <div class="modal-body">',
    '      <p>即将把实例 <code>{{ rollbackDialog.instanceId }}</code> 回滚到构建 <strong>#{{ rollbackDialog.buildId }}</strong>。</p>',
    '      <p class="remove-dialog-warn" role="alert">回滚范围（D8）：只还原镜像与生成配置（compose / Dockerfile / .env），<strong>不回滚 data/ 数据库</strong>。回滚后会执行实证验证，失败时自动恢复原版本。</p>',
    '      <p v-if="rollbackDialog.requiresConfirm" class="remove-dialog-warn" role="alert">当前配置或目标版本留档的启动命令含数据库迁移命令：启动旧镜像可能执行迁移，<strong>data/ 不会回滚，数据库修改也无法随镜像补偿撤销</strong>。旧版本代码可能无法兼容当前数据库结构。</p>',
    '      <label v-if="rollbackDialog.requiresConfirm" class="remove-option">',
    '        <input type="checkbox" v-model="rollbackDialog.acknowledged" :disabled="rollbackDialog.submitting" />',
    '        <span>我已了解风险：回滚不回滚 data/，数据库结构可能不兼容</span></label>',
    '      <p class="remove-dialog-error" :hidden="!rollbackDialog.error">{{ rollbackDialog.error }}</p>',
    '    </div>',
    '    <div class="modal-footer" style="display:flex; justify-content:flex-end; gap:0.5rem;">',
    '      <button class="btn btn-ghost" type="button" @click="closeRollbackDialog" :disabled="rollbackDialog.submitting">取消</button>',
    '      <button class="btn btn-danger" type="button" @click="submitRollbackDialog" :disabled="rollbackDialog.submitting">',
    '        {{ rollbackDialog.submitting ? "回滚中…" : "确认回滚" }}',
    '      </button>',
    '    </div>',
    '  </div>',
    '</div>',
    // toast
    '<div class="toast" role="status" aria-live="polite" aria-atomic="true" :hidden="!toastState.show" :class="toastState.kind ? \'toast toast-\' + toastState.kind : \'toast\'">{{ toastState.msg }}</div>',
  ].join("\n");

  // ---- 导出 ----
  if (typeof window !== "undefined") {
    window.LWA = window.LWA || {};
    window.LWA.createManagerApp = createManagerApp;
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = { createManagerApp: createManagerApp };
  }
})();
