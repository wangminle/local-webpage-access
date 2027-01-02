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
  var VISIBILITY_READ_MS = 12000; // 整轮 GET（含响应体读取与退避）不得占住下一轮轮询。
  var TOKEN_KEY = "lwa-token";
  var EXPECTED_API_VERSION = "1";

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

    function setApiVersionError(self, actual, source) {
      if (!self || !self.visibility) return;
      var actualText = actual === null || actual === undefined ? "" : String(actual);
      var field = source === "health" ? "healthVersionError" : "visibilityVersionError";
      if (actualText !== EXPECTED_API_VERSION) {
        self.visibility[field] =
          "管理页与后端 API 版本不兼容（页面期望 " + EXPECTED_API_VERSION +
          "，后端返回 " + (actualText || "未声明") + "）；请刷新管理页或更新 LWA 后重试";
      } else {
        self.visibility[field] = "";
      }
      self.visibility.apiVersionError =
        self.visibility.healthVersionError || self.visibility.visibilityVersionError || "";
    }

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
      var resumeAction = opts._tokenResumeAction || null;
      if ("_tokenResumeAction" in opts) delete opts._tokenResumeAction;
      var snapshotSeq = self.visibility && self.visibility.loadSeq;
      return fetchFn(path, opts).catch(function (netErr) {
        if (netErr && typeof netErr === "object") netErr.network = true;
        throw netErr;
      }).then(function (resp) {
        if (path === "/api/visibility" && self.visibility && self.visibility.loadSeq !== snapshotSeq) {
          return null;
        }
        try {
          var apiHeader = null;
          if (resp && resp.headers && typeof resp.headers.get === "function") {
            apiHeader = resp.headers.get("X-LWA-API-Version") || resp.headers.get("X-API-Version");
          }
          if (apiHeader && path === "/api/visibility" && self.visibility &&
              self.visibility.loadSeq === snapshotSeq) setApiVersionError(self, apiHeader, "snapshot");
        } catch (_) { /* 响应头读取失败不阻断业务请求 */ }
        if (apiHeader && apiHeader !== EXPECTED_API_VERSION && path.indexOf("/api/visibility/") === 0) {
          throw responseContractError("可见范围", "API 版本 " + apiHeader);
        }
        if (resp.status === 401) {
          if (isLocalhostAccess()) {
            if (storage) storage.removeItem(TOKEN_KEY);
            if (!self.needToken) {
              if (typeof self.captureTokenResumeContext === "function") {
                self.captureTokenResumeContext(resumeAction);
              }
              self.needToken = true;
            }
            self.toast("token 无效或已过期，请重新输入", "error");
            throw new Error("unauthorized");
          }
          if (storage) storage.removeItem(TOKEN_KEY);
          if (typeof self.captureTokenResumeContext === "function") {
            self.captureTokenResumeContext(resumeAction);
          }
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
              // 保留完整错误体供 409 部分失败等场景读取 possiblyPublic/failed 等字段。
              err.body = body || null;
              if (err.code === "csrf_forbidden" && isLocalhostAccess() && !getToken()) {
                if (typeof self.captureTokenResumeContext === "function") {
                  self.captureTokenResumeContext(resumeAction);
                }
                self.needToken = true;
              }
              throw err;
            },
            function () {
              var err = new Error(resp.statusText);
              err.code = "";
              err.status = resp.status;
              err.body = null;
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

    // W11：写操作错误不是「加载失败」，并保留 409 冲突的可操作提示。
    function writeErrorText(e, action) {
      var status = e && e.status;
      var detail = (e && e.message) || "未知错误";
      var prefix = action || "操作";
      if (status) {
        return prefix + "失败（HTTP " + status + "）：" + detail +
          (status === 409 ? "（请刷新状态并重新预览后重试）" : "");
      }
      return prefix + "失败：" + detail;
    }

    function newOperationId(prefix) {
      var rnd = "";
      try {
        if (typeof crypto !== "undefined" && crypto && typeof crypto.randomUUID === "function") {
          rnd = crypto.randomUUID().replace(/-/g, "").slice(0, 16);
        }
      } catch (_) { /* ignore */ }
      if (!rnd) rnd = Math.random().toString(36).slice(2, 12);
      return (prefix || "vis") + "-" + Date.now().toString(36) + "-" + rnd;
    }

    function parseNetworkText(text) {
      return String(text || "").replace(/，/g, ",").split(",").map(function (item) {
        return item.trim();
      }).filter(function (item) { return !!item; });
    }

    function sameJson(a, b) {
      try { return JSON.stringify(a) === JSON.stringify(b); } catch (_) { return false; }
    }

    function sameStringList(a, b) {
      var left = (a || []).slice().sort();
      var right = (b || []).slice().sort();
      if (left.length !== right.length) return false;
      for (var i = 0; i < left.length; i++) {
        if (left[i] !== right[i]) return false;
      }
      return true;
    }

    // W11：无原型映射与自有键访问，避免实例名 constructor/__proto__ 命中原型。
    function emptyVisMap() {
      return typeof Object.create === "function" ? Object.create(null) : {};
    }

    function hasOwn(obj, key) {
      return !!obj && Object.prototype.hasOwnProperty.call(obj, key);
    }

    function mapGet(map, key) {
      return hasOwn(map, key) ? map[key] : undefined;
    }

    function mapSet(map, key, value) {
      if (!map) return;
      if (key === "__proto__") {
        try {
          Object.defineProperty(map, key, {
            value: value, writable: true, enumerable: true, configurable: true,
          });
          return;
        } catch (_) { /* fall through */ }
      }
      map[key] = value;
    }

    function mapDelete(map, key) {
      if (!hasOwn(map, key)) return;
      try { delete map[key]; } catch (_) { mapSet(map, key, undefined); }
    }

    function isPlainObject(value) {
      return !!value && typeof value === "object" && !Array.isArray(value);
    }

    function bodyErrorMessage(body) {
      if (!body || typeof body !== "object") return "";
      if (body.error && body.error.message) return String(body.error.message);
      if (typeof body.detail === "string") return body.detail;
      if (Array.isArray(body.detail) && body.detail.length) {
        var first = body.detail[0];
        if (first && first.msg) return String(first.msg);
      }
      return "";
    }

    function responseContractError(label, detail) {
      var err = new Error(
        (label || "接口") + "响应不兼容：" + detail +
        "；请刷新页面或更新 LWA 后重试"
      );
      err.code = "invalid_response";
      err.contract = true;
      return err;
    }

    // 每个表单独立跟踪在途预览。编辑、取消或加载新策略后忽略迟到的成功和失败响应。
    function invalidateRead(v, key) {
      if (!v.readSeq) v.readSeq = emptyVisMap();
      v.readSeq[key] = (v.readSeq[key] || 0) + 1;
    }

    function beginRead(v, key) {
      invalidateRead(v, key);
      var requests = v.readSeq, seq = requests[key];
      return function () { return requests === v.readSeq && requests[key] === seq; };
    }

    function hasActiveIdentity(inst) {
      return !!inst && inst.identityState === "active" &&
        typeof inst.instanceIdentity === "string" && inst.instanceIdentity.trim().length > 0;
    }

    function initialVisibilityLoading(v) {
      return !v.snapshot && !!v.loading && !v.error;
    }

    // 写入期间加密列表读取。列表接口也会检查网关，但不替代可见范围快照。
    function operationRequest(self, id, op, url, options) {
      if (op === "cancel-build") return apiFetch(self, url, options);
      if (!self.pendingOperations) self.pendingOperations = Object.create(null);
      self.pendingOperations[id] = op;
      if (self.currentDetailId === id && self.drawer && self.drawer.open &&
          typeof self.refreshDetailAddressMode === "function") {
        self.refreshDetailAddressMode();
      }
      if (!self._operationTimer) {
        self._operationTimer = setIntervalFn(function () {
          if (self._operationReading || self.needToken ||
              (self.visibility && self.visibility.management && self.visibility.management.lost)) return;
          var generation = self._refreshReq;
          self._operationReading = true;
          apiFetch(self, "/api/instances").then(function (data) {
            if (generation === self._refreshReq && self._operationTimer) {
              self.instances = data.instances || [];
              if (self.currentDetailId) self.refreshDetailAddressMode();
            }
          }).catch(function () { /* 常规轮询统一报告读取失败 */ })
            .finally(function () { self._operationReading = false; });
        }, 1500);
      }
      return apiFetch(self, url, options).finally(function () {
        if (self.pendingOperations && self.pendingOperations[id] === op) {
          delete self.pendingOperations[id];
        }
        if (self.currentDetailId === id && self.drawer && self.drawer.open &&
            typeof self.refreshDetailAddressMode === "function") {
          self.refreshDetailAddressMode();
        }
        if (!self.pendingOperations || !Object.keys(self.pendingOperations).length) {
          if (self._operationTimer) {
            clearIntervalFn(self._operationTimer);
            self._operationTimer = null;
          }
        }
      });
    }

    function validateVisibilitySnapshot(data) {
      if (!isPlainObject(data)) {
        throw responseContractError("可见范围加载", "响应不是 JSON 对象");
      }
      if (data.ok !== true) {
        throw responseContractError(
          "可见范围加载",
          "返回失败（" + (bodyErrorMessage(data) || "ok=false") + "）"
        );
      }
      if (data.model !== "visibility-v1" && data.model !== "legacy") {
        throw responseContractError(
          "可见范围加载",
          "未知 model：" + (data.model === undefined ? "未声明" : String(data.model))
        );
      }
      if (!isPlainObject(data.instances)) {
        throw responseContractError("可见范围加载", "缺少 instances 对象");
      }
      if (data.model === "visibility-v1" && (
          !isPlainObject(data.management) ||
          ["local", "lan", "tailscale"].indexOf(data.management.scope) < 0 ||
          !Array.isArray(data.management.networks) ||
          !isPlainObject(data.applicationDefault) || !Array.isArray(data.applicationDefault.private) ||
          !isPlainObject(data.gateway) || typeof data.gateway.restricted !== "boolean" ||
          !isPlainObject(data.outlet) || typeof data.outlet.enabled !== "boolean" ||
          Object.keys(data.instances).some(function (id) {
            var inst = data.instances[id];
            return !isPlainObject(inst) || (inst.managed && !inst.orphan &&
              (inst.instanceId !== id || !inst.authorized || !Array.isArray(inst.authorized.private)));
          }))) {
        throw responseContractError("可见范围加载", "工作区或实例策略字段缺失或无效");
      }
    }

    function isTransientVisibilityError(err) {
      if (!err || err.contract || err.message === "unauthorized") return false;
      if (err.network === true || err.runtimeUnavailable === true) return true;
      if (typeof err.status === "number") {
        return err.status === 502 || err.status === 503 || err.status === 504;
      }
      return false;
    }

    function withPendingOperation(self, inst) {
      if (!inst || typeof inst !== "object") return inst;
      var pending = self && self.pendingOperations && self.pendingOperations[inst.id];
      return pending ? Object.assign({}, inst, { pendingOperation: pending }) : inst;
    }

    var LIFECYCLE_REFRESH_OPTS = { poll: true, retryTransient: true, freshAfterWrite: true };

    function startPolling(self) {
      self._timer = setIntervalFn(function () {
        self.refresh({ poll: true, retryTransient: true });
      }, POLL_MS);
    }

    function markManagementLost(self, notice) {
      var v = self.visibility;
      // 失联前发出的查询即使晚到，也不能作为应用后的恢复证据。
      v.loadSeq++;
      if (self._cancelVisibilityRead) self._cancelVisibilityRead();
      v.loading = false;
      v.refreshingDrafts = false;
      v.management.lost = true;
      v.management.recoveryNotice = notice;
      if (self._timer) {
        clearIntervalFn(self._timer);
        self._timer = null;
        self._resumeAfterRecovery = true;
      }
    }

    function visibilityWorkspaceDraftKey(snap) {
      if (!snap) return null;
      return [snap.model, snap.management, snap.applicationDefault, snap.outlet];
    }

    function visibilityInstanceDraftKey(inst) {
      if (!inst) return null;
      return [
        inst.instanceIdentity, inst.identityState, inst.policyRevision,
        inst.authorized, inst.lanNetworks, inst.writable,
      ];
    }

    function visibilityPolicyKey(snap) {
      if (!snap) return null;
      return [snap.model, snap.workspaceRevision, snap.management, snap.applicationDefault,
        snap.gateway, snap.outlet, snap.managementTransport, snap.routePlan,
        snap.applyState, snap.reservations, snap.unfinishedOperations,
        Object.keys(snap.instances).sort().map(function (id) {
          var inst = snap.instances[id];
          return [id, inst.instanceIdentity, inst.identityState, inst.policyRevision,
            inst.routeVersion, inst.authorized, inst.lanNetworks, inst.availableAliases,
            inst.writable, inst.operationStage, inst.reviewRequired, inst.recoverRequired,
            inst.possiblyPublic, inst.status];
        })];
    }

    function validatePreviewResponse(data, label, opts) {
      opts = opts || {};
      if (!isPlainObject(data)) {
        return { ok: false, error: responseContractError(label, "响应不是 JSON 对象") };
      }
      if (data.ok !== true) {
        var reason = bodyErrorMessage(data) || "缺少成功标记";
        return { ok: false, error: responseContractError(label, "返回失败（" + reason + "）") };
      }
      if (!isPlainObject(data.preview)) {
        return { ok: false, error: responseContractError(label, "缺少 preview 对象") };
      }
      var preview = data.preview;
      var digest = preview.confirmationDigest || preview.confirmation_digest ||
        preview.previewDigest || preview.preview_digest;
      if (typeof digest !== "string" || !digest.trim()) {
        return { ok: false, error: responseContractError(label, "缺少确认摘要 confirmationDigest") };
      }
      if (opts.requireTarget && !isPlainObject(preview.target)) {
        return { ok: false, error: responseContractError(label, "preview.target 结构缺失") };
      }
      if (opts.requireTargetEnabled && typeof preview.targetEnabled !== "boolean") {
        return { ok: false, error: responseContractError(label, "preview.targetEnabled 不是布尔值") };
      }
      if (opts.requireDependencies && !Array.isArray(preview.dependencies)) {
        return { ok: false, error: responseContractError(label, "preview.dependencies 不是列表") };
      }
      if (opts.requireArrays && (!Array.isArray(preview.added) || !Array.isArray(preview.removed))) {
        return { ok: false, error: responseContractError(label, "preview 缺少 added/removed 列表") };
      }
      if (opts.requireMode && (typeof preview.mode !== "string" || !preview.mode.trim())) {
        return { ok: false, error: responseContractError(label, "preview.mode 缺失或格式错误") };
      }
      return { ok: true, preview: preview };
    }

    function validateOkResponse(data, label) {
      if (!isPlainObject(data)) {
        throw responseContractError(label, "响应不是 JSON 对象");
      }
      if (data.ok !== true) {
        var reason = bodyErrorMessage(data) || (data.ok === false ? "后端返回 ok=false" : "缺少 ok=true 成功标记");
        throw responseContractError(label, reason);
      }
      return data;
    }

    function markContractError(self, err, source) {
      if (!self || !self.visibility || !err) return;
      self.visibility.apiContractError = err.message || "接口响应不兼容";
      self.visibility.apiContractErrorSource = source || "preview";
    }

    function clearContractError(self, source) {
      if (!self || !self.visibility) return;
      if (source && self.visibility.apiContractErrorSource &&
          self.visibility.apiContractErrorSource !== source) {
        return;
      }
      self.visibility.apiContractError = "";
      self.visibility.apiContractErrorSource = "";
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
        self.refresh(LIFECYCLE_REFRESH_OPTS);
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
      if (inst.sourceDirAvailable === false) {
        html += "<dt>源目录失联</dt><dd>请恢复原目录，或核对新目录后执行 " +
          "<code>lwa import --from-dir &lt;新目录&gt; --update " + LWA.esc(inst.id) +
          "</code> 重新关联并更新。重建仍可使用现有快照。</dd>";
      }
      return html + "</dl>";
    }

    function renderDetailHtml(data, addressMode, tailscaleIp, addressState, addressRow, visInst) {
      var hasVisInstArg = arguments.length >= 6;
      var inst = data.instance || {};
      var addressInst = addressRow || inst;
      var manifest = data.manifest || {};
      // 新模型（addressState 已由调用方按同一快照与宿主状态计算）只展示
      // 与列表一致的已核实入口；旧模型沿用原有主机名替换逻辑。
      var structured = !!(addressState && addressState.state !== "legacy");
      var routeUrl;
      if (structured) {
        routeUrl = addressState.state === "ready" ? addressState.url : "";
      } else if (Array.isArray(addressInst.visibilityPrivateScopes)) {
        routeUrl = LWA.privateEntryUrl(addressInst, addressMode);
      } else {
        routeUrl = addressMode === "tailscale"
          ? LWA.tailscaleUrl(addressInst.routeUrl, tailscaleIp)
          : addressInst.routeUrl;
      }
      var addressLabel = structured
        ? LWA.privateAddressLabel(addressState, addressMode, addressState)
        : null;
      var html = "";
      if (data.devServerWarning) {
        html += '<div class="remove-dialog-warn dev-server-fallback-alert" role="alert">' +
          '<strong>开发服务器 fallback（IMP-066）</strong><br>' +
          LWA.esc(data.devServerWarning) + "</div>";
      }
      var basicPairs = [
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
        ["observationError", "观测错误"], ["observationMessage", "观测说明"],
        ["lastTrustedState", "最后可信状态"],
        ["lastHealthCheckAt", "最近健康检查"], ["updatedAt", "更新时间"],
      ];
      if (structured) {
        basicPairs = basicPairs.filter(function (pair) {
          return pair[0] !== "lanUrl" && pair[0] !== "hostLanUrl" && pair[0] !== "routeUrl";
        });
      }
      var addressRows = "";
      if (structured) {
        var primaryCopy = "";
        var primaryUrl = String(addressState.url || "");
        var primaryName = /^https:\/\//i.test(primaryUrl) ? "HTTPS 主入口"
          : /^http:\/\/(127\.0\.0\.1|localhost|\[::1\])[:\/]/i.test(primaryUrl) ? "本机"
          : /^http:\/\//i.test(primaryUrl) ? "HTTP 明文" : "";
        var primaryTitle = "访问地址" + (primaryName ? "（" + primaryName + "）" : "");
        if (addressState.state === "ready" && addressState.url) {
          primaryCopy = ' <button class="btn btn-sm" type="button" data-copy-url="' +
            LWA.esc(addressState.url) + '" data-copy-label="' +
            LWA.esc(primaryName || "链接") + '">复制</button>';
        }
        addressRows +=
          '<div class="detail-kv"><dt>' + LWA.esc(primaryTitle) + '</dt><dd>' +
          LWA.urlHtml(addressInst, addressMode, tailscaleIp, addressState) +
          primaryCopy + "</dd></div>";
        var shareSnapshotInvalid =
          addressState.state === "unknown" || (hasVisInstArg && !visInst);
        ["lan", "tailscale"].forEach(function (scope) {
          if (typeof LWA.httpShareInfo !== "function") return;
          if (shareSnapshotInvalid) return;
          var shareInst = hasVisInstArg ? visInst : addressInst;
          var shareRow = hasVisInstArg ? null : addressInst;
          var info = LWA.httpShareInfo(shareInst, scope, shareRow);
          if (!info.authorized && !info.risk && !info.verified) return;
          var title = info.label + " 分享（明文）";
          if (info.verified && info.url) {
            addressRows +=
              '<div class="detail-kv" data-detail-http-share="' + LWA.esc(scope) + '"><dt>' +
              LWA.esc(title) + '</dt><dd><span class="network-badge network-badge-http">' +
              LWA.esc(info.label) + '</span> <a href="' + LWA.esc(info.url) +
              '" target="_blank" rel="noopener">' + LWA.esc(info.url) +
              '</a> <button class="btn btn-sm" type="button" data-copy-url="' +
              LWA.esc(info.url) + '" data-copy-label="' + LWA.esc(info.label + " 分享") +
              '">复制</button></dd></div>';
          } else if (info.inactive && info.authorized && !info.risk) {
            addressRows +=
              '<div class="detail-kv" data-detail-http-share="' + LWA.esc(scope) + '"><dt>' +
              LWA.esc(title) + '</dt><dd><span class="cell-muted" title="实例已停止，启动后恢复 HTTP 分享入口">' +
              '已授权，实例已停止（启动后恢复）</span></dd></div>';
          } else {
            addressRows +=
              '<div class="detail-kv" data-detail-http-share="' + LWA.esc(scope) + '"><dt>' +
              LWA.esc(title) + '</dt><dd><span class="cell-muted" title="' +
              LWA.esc(info.risk || "HTTP 分享入口尚未核实，不可复制") + '">' +
              LWA.esc(info.risk || "已授权，入口待核实（不可复制）") + "</span></dd></div>";
          }
        });
        var routeCell;
        if (addressState.state === "ready") {
          routeCell = '<a href="' + LWA.esc(addressState.url) +
            '" target="_blank" rel="noopener">' + LWA.esc(addressState.url) + "</a>";
        } else if (addressState.state === "loopback") {
          var loopDetail = addressState.origin
            ? "回环回源：" + addressState.origin + "（仅本机代理）"
            : "回环回源";
          routeCell = '<span class="cell-muted">' + LWA.esc(loopDetail) + "</span>";
        } else {
          var routeText = addressLabel ? addressLabel.text : "—";
          routeCell = '<span class="cell-muted">' + LWA.esc(routeText) + "</span>";
        }
        addressRows +=
          '<div class="detail-kv"><dt>路径入口</dt><dd>' + routeCell + "</dd></div>";
        if (addressState.titleReason) {
          addressRows +=
            '<p class="detail-hint" data-address-reason>地址说明：' +
            LWA.esc(addressState.titleReason) + "</p>";
        }
      }
      // 详情状态以本次详情接口返回为准，仅叠入本地在途 pendingOperation；
      // 不得用较旧列表行覆盖详情刚拿回的新状态，同时保证停服途中与列表同显「停止中」。
      var statusInst = (addressInst && addressInst.pendingOperation && !inst.pendingOperation)
        ? Object.assign({}, inst, { pendingOperation: addressInst.pendingOperation })
        : inst;
      var detailInst = Object.assign({}, inst, {
        status: LWA.statusLabel(LWA.resolveInstanceStatus(statusInst)),
      });
      html += section(
        "基本信息",
        kvList(detailInst, basicPairs) +
          '<div class="detail-kv"><dt>资源占用</dt><dd title="最近一次采样的内存与 CPU 实际用量">' +
          LWA.resourceHtml(inst) + "</dd></div>" +
          addressRows +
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
              : structured && addressLabel
                ? ' · <span class="cell-muted">' + LWA.esc(addressLabel.text) + "</span>"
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
          visibilityDialog: null,
          visibility: {
            loading: false,
            error: "",
            snapshot: null,
            managerPort: 17800,
            localRecoveryUrl: "",
            localRecoveryAvailable: true,
            localRecoveryHint: "",
            managementTransport: null,
            apiVersionError: "",
            apiContractError: "",
            apiContractErrorSource: "",
            stale: false,
            loadSeq: 0,
            workspaceRevision: null,
            outletEnabled: false,
            management: {
              scope: "local",
              networksText: "",
              preview: null,
              error: "",
              submitting: false,
              lost: false,
              recoveryNotice: "",
              certificates: [],
            },
            defaults: { "private": [], preview: null, error: "", submitting: false },
            outletPreview: null,
            outletError: "",
            outletSubmitting: false,
            outletConfirmStop: false,
            dialogSeq: 0,
            shareManual: { show: false, url: "", label: "" },
            diagnostics: {
              loading: false,
              error: "",
              capacity: null,
              migration: null,
            },
            instancePrivate: emptyVisMap(),
            instanceHttpShare: emptyVisMap(),
            instanceLanNetworks: emptyVisMap(),
            instanceMode: emptyVisMap(),
            instanceHost: emptyVisMap(),
            instancePort: emptyVisMap(),
            instanceAddressFamily: emptyVisMap(),
            instancePreview: emptyVisMap(),
            instancePrivatePreview: emptyVisMap(),
            instanceError: emptyVisMap(),
            instancePrivateError: emptyVisMap(),
            instancePrivateSubmitting: emptyVisMap(),
            instancePublicSubmitting: emptyVisMap(),
            instanceRevokeSubmitting: emptyVisMap(),
            instanceAppliedLoopback: emptyVisMap(),
            revokePreview: emptyVisMap(),
            preflight: emptyVisMap(),
            support: {
              operator: "",
              reason: "",
              recoverConfirmed: false,
              releaseConfirmed: emptyVisMap(),
              submitting: emptyVisMap(),
              error: "",
            },
          },
          stats: {
            counts: { total: 0, running: 0, stopped: 0, pending: 0, failed: 0, gateway_down: 0, config_invalid: 0 },
            typeDistribution: {},
            databaseCount: 0,
            portPool: { allocated: 0, total: 0, start: 0, end: 0 },
            host: {},
          },
          instances: [],
          pendingOperations: Object.create(null),
          addressMode: "lan",
          // 实例表容器可用宽度（ResizeObserver 测量）；未测量前按窄屏处理。
          tableWidth: null,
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
      watch: {
        needToken: function (required) {
          if (required) {
            if (this.visibilityDialog) {
              if (!this._pendingTokenResume && typeof this.captureTokenResumeContext === "function") {
                this.captureTokenResumeContext(null);
              }
              this.closeVisibilityDialog();
            }
            setTimeoutFn(function () {
              var el = doc && typeof doc.getElementById === "function"
                ? doc.getElementById("token-input")
                : null;
              if (el && typeof el.focus === "function") el.focus();
            }, 0);
          }
        },
        networkSettingsRisk: function (hasRisk) {
          if (hasRisk && this.visibilityDialog && this.visibilityDialog.kind === "workspace") {
            this.syncVisibilitySupportOpen();
          }
        },
      },
      computed: {
        compactTable: function () {
          var w = this.tableWidth;
          if (w === null || w === undefined || w === 0) return true;
          return w < 900;
        },
        visibilityRiskSummary: function () {
          var enabled = !!(this.visibility && this.visibility.outletEnabled);
          var entries = typeof this.visibilityInstances === "function" ? this.visibilityInstances() : [];
          var publicInstances = entries.filter(function (inst) {
            return (inst.possiblyPublic && inst.status !== "effective") ||
              (!enabled && (inst.possiblyPublic || (inst.authorized && inst.authorized.public)));
          });
          var review = this.visibilityReviewInstances();
          var blockReuse = this.visibilityHasBlockReuse();
          var shareRiskInstances = entries.filter(function (inst) {
            var share = inst && inst.httpShare;
            return !!(
              share &&
              (share.corrupt || share.status === "risk" || share.status === "missing" || share.status === "unverified")
            );
          });
          return {
            publicInstances: publicInstances,
            publicIds: publicInstances.map(function (inst) { return inst.instanceId; }),
            reviewCount: review.length,
            reviewEntries: review,
            blockReuse: blockReuse,
            shareRiskCount: shareRiskInstances.length,
            shareRiskIds: shareRiskInstances.map(function (inst) { return inst.instanceId; }),
            hasRisk: !!(publicInstances.length || review.length || blockReuse || shareRiskInstances.length),
          };
        },
        visibilityHttpShareRisks: function () {
          var self = this;
          var out = [];
          if (typeof this.visibilityInstances !== "function") return out;
          this.visibilityInstances().forEach(function (inst) {
            if (!inst) return;
            var share = inst.httpShare;
            if (!share || !(share.corrupt || share.status === "risk" || share.status === "missing" || share.status === "unverified")) return;
            if (share.corrupt) {
              out.push({
                key: inst.instanceId + ":record",
                instanceId: inst.instanceId,
                scope: "",
                label: "HTTP 分享",
                status: share.status || "risk",
                authorized: false,
                verified: false,
                risk: "私网 HTTP 分享记录损坏或越权",
              });
              return;
            }
            ["lan", "tailscale"].forEach(function (scope) {
              var info = LWA.httpShareInfo(inst, scope);
              if (!info.authorized && !info.risk) return;
              // 实例级状态由最差范围决定：已核实且无风险的范围不得跟着列为待处理。
              if (info.verified && !info.risk) return;
              out.push({
                key: inst.instanceId + ":" + scope,
                instanceId: inst.instanceId,
                scope: scope,
                label: info.label,
                status: share.status || "risk",
                authorized: info.authorized,
                verified: info.verified,
                risk: info.risk || (info.verified ? "" : "入口与授权不一致或待核实"),
              });
            });
          });
          return out;
        },
        networkSettingsRisk: function () {
          return this.visibilityRiskSummary.hasRisk;
        },
        networkSettingsLabel: function () {
          var v = this.visibility || {};
          if (v.stale || v.apiVersionError || v.apiContractError) {
            return "网络设置 · 待核实";
          }
          if (v.outletEnabled) return "网络设置 · 出口已开";
          return "网络设置";
        },
        networkSettingsSummary: function () {
          var v = this.visibility || {};
          var snap = v.snapshot;
          if (!snap) return initialVisibilityLoading(v)
            ? "网络可见范围 · 正在读取" : "网络可见范围 · 待核实，请刷新状态";
          var scopeLabels = { local: "仅本机", lan: "局域网", tailscale: "Tailscale" };
          var scope = (snap.management && snap.management.scope) || "local";
          var defaults = (snap.applicationDefault && Array.isArray(snap.applicationDefault["private"]))
            ? snap.applicationDefault["private"]
            : [];
          var defaultText = defaults.length
            ? defaults.map(function (s) { return s === "tailscale" ? "Tailscale" : "LAN"; }).join("、")
            : "仅本机";
          var outletText = v.outletEnabled ? "公网出口已开启" : "公网出口未开启";
          return "网络可见范围 · 管理面 " + (scopeLabels[scope] || scope) +
            " · 新实例默认 " + defaultText + " · " + outletText;
        },
        visibilityDialogTitle: function () {
          var dialog = this.visibilityDialog;
          if (!dialog || dialog.kind === "workspace") return "网络可见范围";
          var titles = { private: "实例私网设置", public: "实例公网发布", revoke: "撤回公网" };
          return titles[dialog.kind] + " · " + dialog.id;
        },
        visibilityEditorTargets: function () {
          var dialog = this.visibilityDialog;
          if (!dialog || dialog.kind === "workspace" || this.visibilityIsLegacy() ||
              (dialog.kind === "public" && !this.visibility.outletEnabled)) return [];
          // 轮询期间同名实例可能已重建，不能把打开的编辑器转给新身份。
          return this.visibilityTargetInstances().filter(function (inst) {
            return inst.instanceId === dialog.id && inst.instanceIdentity === dialog.identity;
          });
        },
        visibilityPublicRisks: function () {
          var enabled = this.visibility.outletEnabled;
          return this.visibilityInstances().filter(function (inst) {
            return (inst.possiblyPublic && inst.status !== "effective") ||
              (!enabled && (inst.possiblyPublic || (inst.authorized && inst.authorized.public)));
          });
        },
        visibilityWritablePublicRisks: function () {
          var self = this;
          // 与 visibilitySupportEntries 按可写性互斥分组。同名的旧身份和新实例各有风险。
          return this.visibilityPublicRisks.filter(function (inst) {
            return self.visibilityIsWritableInstance(inst);
          });
        },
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
          var base = (pp.allocated || 0) + " / " + (pp.total || 0) + " 已分配（" +
            (pp.start || 0) + "-" + (pp.end || 0) + "）";
          if (typeof pp.bindable === "number") {
            base += " · 可绑定 " + pp.bindable
              + (typeof pp.bookedFree === "number" ? " / 账面余量 " + pp.bookedFree : "");
          }
          return base;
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
          var self = this;
          var rows = (this.instances || []).map(function (i) {
            return withPendingOperation(self, i);
          });
          return LWA.applyFilters(rows, this.filters);
        },
        tbodyHtml: function () {
          var self = this;
          var compact = this.compactTable !== false;
          var colspan = compact ? 10 : 11;
          if (!this.instances.length) {
            // BUG-289：加载失败与「真的没有实例」必须区分，否则空壳页面会被
            // 误读成「部署的站点不见了」。
            if (this.loadError) {
              return '<tr class="empty-row"><td colspan="' + colspan + '">' +
                LWA.esc(this.loadError) +
                "</td></tr>";
            }
            return '<tr class="empty-row"><td colspan="' + colspan + '">' +
              "暂无实例，把 zip 放进 inbox/ 或用 lwa import 导入" +
              "</td></tr>";
          }
          var rows = this.filteredInstances;
          if (!rows.length) {
            return '<tr class="empty-row"><td colspan="' + colspan + '">没有匹配的实例</td></tr>';
          }
          return rows.map(function (i) {
            var options = self.visibilityRowOptions(i.id, i);
            options.compact = compact;
            return LWA.rowHtml(withPendingOperation(self, i), self.pageviewMap, self.addressMode,
              (self.networkContext || {}).selectedIp, options);
          }).join("");
        },
        // issue #31：冗余实例明细（含 configLossReasons，来自 /api/instances），
        // 供批量删除弹窗列出 id / 名称 / 状态 / 跳过原因。
        redundantInstances: function () {
          var self = this;
          return this.instances.filter(function (i) { return i.redundant; }).map(function (i) {
            return withPendingOperation(self, i);
          });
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
        // 列表与详情共用同一判断：宿主能力 → 授权快照 → 入口核实。
        visibilityAddressFor: function (row, mode) {
          var v = this.visibility || {};
          var snap = v.snapshot;
          var legacyRow = !row || !Array.isArray(row.visibilityPrivateScopes);
          if (!snap) {
            return {
              state: "unknown",
              loading: initialVisibilityLoading(v),
            };
          }
          if (v.stale || v.apiVersionError || v.apiContractError) {
            return { state: "unknown", loading: false };
          }
          if (v.refreshingDrafts) return { state: "unknown", loading: true };
          if (snap.model === "legacy") {
            if (mode === "public") return { state: "legacy_no_public" };
            if (row && legacyRow) return { state: "legacy", legacy: true };
            return { state: "unknown", loading: false };
          }
          if (snap.model !== "visibility-v1") return { state: "unknown", loading: false };
          if (legacyRow) {
            // 新模型工作区缺少实例字段：不得退回旧版主机名替换。
            return { state: "unknown", loading: false };
          }
          var inst = this.visibilityInstanceById(row.id);
          if (!hasActiveIdentity(inst)) return { state: "unknown", loading: false };
          if (mode === "public") {
            var pubSt = LWA.publicAddressState(row, inst, !!v.outletEnabled);
            var pubOut = { state: pubSt.state };
            if (pubSt.url) pubOut.url = pubSt.url;
            if (pubSt.origin) pubOut.origin = pubSt.origin;
            if (pubSt.mode) pubOut.mode = pubSt.mode;
            if (pubSt.note) pubOut.note = pubSt.note;
            if (pubSt.reason) pubOut.reason = pubSt.reason;
            if (typeof pubSt.outletEnabled === "boolean") pubOut.outletEnabled = pubSt.outletEnabled;
            pubOut.readOnly = !this.visibilityIsWritableInstance(inst) || this.visibilityGatewayRestricted();
            if (pubSt.state === "pending" && inst && inst.reason) {
              pubOut.titleReason = String(inst.reason);
            }
            return pubOut;
          }
          var tailnetReady = mode === "tailscale"
            ? (typeof this.networkAvailable === "function" && !!this.networkAvailable())
            : true;
          var st = LWA.privateAddressState(row, inst, mode, tailnetReady);
          var out = { state: st.state };
          if (st.url) out.url = st.url;
          if (st.reason) out.reason = st.reason;
          out.readOnly = !inst || !this.visibilityIsWritableInstance(inst);
          if (typeof LWA.httpShareInfo === "function") {
            var shareInfo = LWA.httpShareInfo(inst, mode, row);
            if (shareInfo.authorized || shareInfo.risk) out.share = shareInfo;
          }
          if (st.state === "pending") {
            var bits = [];
            if (LWA.resolveInstanceStatus(row) === "stopped") bits.push("服务已停止");
            if (inst && inst.reason) bits.push(String(inst.reason));
            if (inst && inst.noRouteReason) {
              bits.push(String(inst.noRouteReason));
            } else if (inst && Array.isArray(inst.addressWarnings) && inst.addressWarnings.length) {
              bits.push(inst.addressWarnings.join("；"));
            }
            if (bits.length) out.titleReason = bits.join("；");
          }
          return out;
        },
        visibilityRiskBadges: function (inst, staleNote) {
          var v = this.visibility || {};
          var badges = [];
          if (!inst) return badges;
          var suffix = staleNote ? "（快照可能已过期）" : "";
          if (inst.recoverRequired === true || inst.identityState === "recovery_required") {
            badges.push({
              label: "需恢复",
              tone: "risk",
              title: "网关恢复受阻，请在右上角「网络设置」的风险与恢复区处理" + suffix,
            });
          }
          if (inst.reviewRequired === true || inst.operationStage === "review_required") {
            badges.push({
              label: "待复核",
              tone: "risk",
              title: "公网发布需要人工复核，请在右上角「网络设置」中查看" + suffix,
            });
          }
          var authorizedPublic = inst.authorized && inst.authorized.public;
          var possibly = (inst.possiblyPublic && inst.status !== "effective") ||
            (!v.outletEnabled && authorizedPublic);
          if (possibly) {
            var isRetractedResidual =
              inst.status === "residual_public" ||
              inst.status === "retracted_pending" ||
              inst.status === "retract_failed";
            var riskTitle = authorizedPublic
              ? "公网入口清理或核实尚未完成，请撤回公网或刷新状态"
              : isRetractedResidual
                ? "公网授权已撤销，但旧端口或监听可能仍在运行；请核实旧监听并在右上角「网络设置 → 风险与恢复」中处理"
                : (inst.reason || "当前无法核实公网监听状态，不能确认未公开；请刷新并在右上角「网络设置 → 风险与恢复」中核查");
            badges.push({
              label: "可能仍公开",
              tone: "risk",
              title: riskTitle + suffix,
            });
          }
          return badges;
        },
        visibilityRowBadges: function (row, inst) {
          var v = this.visibility || {};
          var snap = v.snapshot;
          if (!row) return [];
          if (initialVisibilityLoading(v)) {
            return [{ label: "读取中", tone: "muted", title: "正在读取可见范围" }];
          }
          var fresh = snap && !v.stale && !v.apiVersionError && !v.apiContractError && !v.refreshingDrafts;
          if (!fresh) {
            var staleInst = this.visibilityInstanceById(row.id);
            return [{ label: "待核实", tone: "muted", title: "可见范围状态待核实，请在右上角「网络设置」中刷新" }]
              .concat(this.visibilityRiskBadges(staleInst, true));
          }
          if (snap.model === "legacy") {
            return [{ label: "旧版只读", tone: "muted", title: "旧工作区仅支持查看，需迁移后启用逐实例授权" }];
          }
          if (snap.model !== "visibility-v1") {
            var unknownInst = this.visibilityInstanceById(row.id);
            return [{ label: "待核实", tone: "muted", title: "可见范围状态待核实，请在右上角「网络设置」中刷新" }]
              .concat(this.visibilityRiskBadges(unknownInst, true));
          }
          if (!Array.isArray(row.visibilityPrivateScopes)) {
            return [{ label: "待核实", tone: "muted", title: "新模型工作区缺少实例可见范围字段，等待刷新核实" }];
          }
          if (!inst) {
            return [{ label: "待核实", tone: "muted", title: "快照中缺少该实例记录，等待刷新核实" }];
          }
          if (!inst.managed) {
            return this.visibilityRiskBadges(inst, false).concat([
              { label: "只读", tone: "muted", title: "实例未纳入新模型管理，仅可在风险与恢复区查看" },
            ]);
          }
          if (inst.orphan) {
            return this.visibilityRiskBadges(inst, false).concat([
              { label: "只读", tone: "muted", title: "孤儿只读记录，仅可在风险与恢复区查看" },
            ]);
          }
          var riskBadges = this.visibilityRiskBadges(inst, false);
          if (!hasActiveIdentity(inst)) {
            return riskBadges.concat([{
              label: "待核实",
              tone: "muted",
              title: "实例身份未核实，暂时无法确认或更改授权",
            }]);
          }
          var badges = riskBadges;
          var priv = (inst.authorized && Array.isArray(inst.authorized.private)) ? inst.authorized.private : [];
          var source = this.visibilityInstanceSourceText(inst);
          var lanNet = (Array.isArray(inst.lanNetworks) && inst.lanNetworks.length)
            ? inst.lanNetworks.join(", ") : "未覆盖（使用工作区默认）";
          if (priv.indexOf("lan") >= 0) {
            badges.push({ label: "LAN", tone: "lan", title: source + "；网段覆盖：" + lanNet });
          }
          if (priv.indexOf("tailscale") >= 0) {
            badges.push({ label: "Tailscale", tone: "ts", title: source + "；网段覆盖：" + lanNet });
          }
          var pub = inst.authorized && inst.authorized.public;
          if (pub && typeof pub === "object") {
            if (pub.mode === "direct") {
              badges.push({
                label: "公网直连",
                tone: "public",
                title: "已配置公网直接接入；实际监听与外部连通性见公网发布弹窗",
              });
            } else if (pub.mode === "loopback") {
              badges.push({
                label: "回环回源",
                tone: "public",
                title: "仅回环监听，供上层代理或隧道回源，不是公网直达链接",
              });
            } else {
              badges.push({
                label: "公网授权",
                tone: "public",
                title: "已配置公网授权；实际监听与连通性见公网发布弹窗",
              });
            }
          }
          if (!badges.length && !priv.length && !pub && !inst.possiblyPublic) {
            badges.push({ label: "仅本机", tone: "local", title: "仅描述授权范围，不保证服务正在运行" });
          }
          return badges;
        },
        visibilityRowOptions: function (idOrRow, rowArg) {
          var v = this.visibility;
          var row = rowArg || (idOrRow && typeof idOrRow === "object" ? idOrRow : null);
          var id = row ? row.id : idOrRow;
          var inst = this.visibilityInstanceById(id);
          if (!row && id !== undefined && id !== null) {
            var list = this.instances || [];
            for (var i = 0; i < list.length; i++) {
              if (list[i] && list[i].id === id) { row = list[i]; break; }
            }
          }
          var reason = this.visibilityBlockMessage();
          if (!v.snapshot) reason = reason || "可见范围待核实，请在网络设置中刷新状态";
          else if (this.visibilityIsLegacy()) reason = "旧工作区仅支持查看";
          else if (!this.visibilityIsWritableInstance(inst)) {
            reason = "实例不可编辑，请在网络设置中查看风险与恢复信息";
          }
          var address = null;
          if (row) {
            address = {
              lan: this.visibilityAddressFor(row, "lan"),
              tailscale: this.visibilityAddressFor(row, "tailscale"),
              public: this.visibilityAddressFor(row, "public"),
            };
          }
          return {
            privateReason: reason,
            revokeOnly: !reason && !v.outletEnabled && !this.visibilityGatewayRestricted() &&
              !!(inst.possiblyPublic || (inst.authorized && inst.authorized.public)),
            publicReason: reason || (!v.outletEnabled ? "请先在右上角「网络设置」中激活工作区公网出口" :
              this.visibilityGatewayRestricted() ? "当前网关受限" : ""),
            badges: row ? this.visibilityRowBadges(row, inst) : [],
            address: address,
            compact: this.compactTable !== false,
          };
        },
        syncVisibilitySupportOpen: function () {
          var self = this;
          this.$nextTick(function () {
            if (!self.visibilityRiskSummary.hasRisk) return;
            var panel = self.$refs.visibilityPanel;
            var details = panel && panel.querySelector ? panel.querySelector(".visibility-support") : null;
            if (details) details.open = true;
          });
        },
        focusVisibilitySupport: function () {
          var self = this;
          this.$nextTick(function () {
            var panel = self.$refs.visibilityPanel;
            var details = panel && panel.querySelector ? panel.querySelector(".visibility-support") : null;
            if (!details) return;
            details.open = true;
            var summary = details.querySelector ? details.querySelector("summary") : null;
            if (summary) {
              if (typeof summary.scrollIntoView === "function") {
                summary.scrollIntoView({ block: "start" });
              }
              if (typeof summary.focus === "function") summary.focus();
            }
          });
        },
        clearVisibilityDialogDrafts: function (dialog) {
          if (!dialog) return;
          if (dialog.kind === "workspace") {
            this.visibilityCancelManagement();
            this.visibilityCancelDefaults();
            this.visibilityCancelOutlet();
            this.visibility.support.recoverConfirmed = false;
            this.visibility.support.releaseConfirmed = emptyVisMap();
          } else if (dialog.kind === "private") {
            this.visibilityCancelInstancePrivate(dialog.id);
          } else {
            this.visibilityCancelInstancePublic(dialog.id);
            this.visibilityCancelRevoke(dialog.id);
          }
        },
        openVisibilityRisks: function (event) {
          if (this.visibilityWritePending()) return;
          if (this.visibilityDialog) {
            if (this.visibilityDialog.kind !== "workspace") {
              var prev = this.visibilityDialog;
              this.clearVisibilityDialogDrafts(prev);
              this.visibilityDialog = { kind: "workspace", id: null, identity: null };
            }
            this.focusVisibilitySupport();
            return;
          }
          this._focusVisibilitySupport = true;
          this.openVisibilityDialog("workspace", null, event);
        },
        restoreVisibilityFocus: function (opener) {
          this.$nextTick(function () {
            var searchEl = doc && doc.querySelector ? doc.querySelector(".filter-input") : null;
            var target = null;
            if (doc && doc.querySelectorAll && opener && opener.op) {
              if (opener.op === "network-settings") {
                target = doc.querySelector("[data-network-settings]");
              } else if (opener.id) {
                var nodes = doc.querySelectorAll('[data-op="' + opener.op + '"]');
                for (var i = 0; i < nodes.length; i++) {
                  if (nodes[i].getAttribute("data-id") === opener.id) { target = nodes[i]; break; }
                }
              }
            }
            if (target && !target.disabled && typeof target.focus === "function" &&
                target.offsetParent !== null) {
              target.focus();
              return;
            }
            if (searchEl && typeof searchEl.focus === "function") searchEl.focus();
          });
        },
        visibilityWritePending: function () {
          var v = this.visibility;
          if (v.management.submitting || v.defaults.submitting || v.outletSubmitting) return true;
          return [v.instancePrivateSubmitting, v.instancePublicSubmitting,
            v.instanceRevokeSubmitting, v.support.submitting].some(function (flags) {
            return Object.keys(flags).some(function (key) { return flags[key]; });
          });
        },
        openVisibilityDialog: function (kind, id, opener) {
          if (this.visibilityDialog || this.visibilityWritePending()) return;
          if (typeof this.onAddressHeaderLeave === "function") this.onAddressHeaderLeave();
          var inst = null;
          if (kind !== "workspace") {
            var options = this.visibilityRowOptions(id);
            if (options.privateReason || (kind === "public" && options.publicReason) ||
                (kind === "revoke" && !options.revokeOnly)) return;
            inst = this.visibilityInstanceById(id);
          }
          var el = opener && opener.currentTarget ? opener.currentTarget : opener;
          var openerInfo = null;
          if (el && typeof el.getAttribute === "function") {
            var op = el.getAttribute("data-op") || "network-settings";
            openerInfo = {
              op: op,
              id: el.getAttribute("data-id") || (kind !== "workspace" ? id : ""),
            };
          } else if (kind !== "workspace") {
            openerInfo = { op: "network-" + kind, id: id };
          } else {
            openerInfo = { op: "network-settings", id: "" };
          }
          this._visOpener = openerInfo;
          this.visibility.dialogSeq = (this.visibility.dialogSeq || 0) + 1;
          this.visibility.shareManual = { show: false, url: "", label: "" };
          this.visibilityDialog = { kind: kind, id: id, identity: inst && inst.instanceIdentity };
          var self = this;
          this.$nextTick(function () {
            var panel = self.$refs.visibilityPanel;
            if (panel && panel.showModal) panel.showModal();
            if (kind === "workspace") {
              self.syncVisibilitySupportOpen();
              if (self._focusVisibilitySupport) {
                self._focusVisibilitySupport = false;
                self.focusVisibilitySupport();
              }
              self.visibilityLoadDiagnostics();
            }
          });
        },
        onVisibilityDialogClose: function () {
          var dialog = this.visibilityDialog;
          if (!dialog) return;
          if (!this.needToken && this.visibilityWritePending()) {
            // 提交进行中连按两次 Esc 时 Chromium 会绕过 cancel 强制关闭 <dialog>，
            // 必须重新 showModal() 防止弹窗消失但 Vue 仍停留在弹窗态而卡住。
            var el = this.$refs.visibilityPanel;
            if (el && !el.open && typeof el.showModal === "function") {
              try {
                el.showModal();
              } catch (_) {}
            }
            return;
          }
          this.closeVisibilityDialog();
        },
        closeVisibilityDialog: function () {
          var dialog = this.visibilityDialog;
          // 写后刷新会重建全部草稿。确认返回前不允许切换目标，登录弹窗仍可接管。
          if (!dialog || (!this.needToken && this.visibilityWritePending())) return;
          var opener = this._visOpener;
          this._visOpener = null;
          if (this.$refs.visibilityPanel) this.$refs.visibilityPanel.close();
          this.visibility.dialogSeq = (this.visibility.dialogSeq || 0) + 1;
          this.visibilityDialog = null;
          this.visibility.shareManual = { show: false, url: "", label: "" };
          this.clearVisibilityDialogDrafts(dialog);
          this.restoreVisibilityFocus(opener);
        },
        visibilityUseDefaults: function (instanceId) {
          var defaults = this.visibility.snapshot.applicationDefault.private;
          mapSet(this.visibility.instancePrivate, instanceId, defaults.slice());
          // 默认私网范围可能不含当前 HTTP 分享范围：同步收窄草稿，避免提交越权分享。
          var shares = this.visibilityHttpShareList(instanceId).filter(function (scope) {
            return defaults.indexOf(scope) >= 0;
          });
          mapSet(this.visibility.instanceHttpShare, instanceId, shares);
          this.visibility.shareManual = { show: false, url: "", label: "" };
          this.visibilityInstancePrivateChanged(instanceId);
        },
        resetVisibilityPreviews: function () {
          this.visibility.readSeq = emptyVisMap();
          this.visibility.management.preview = null;
          this.visibility.defaults.preview = null;
          this.visibility.outletPreview = null;
          this.visibility.outletConfirmStop = false;
          this.visibility.shareManual = { show: false, url: "", label: "" };
          this.visibility.instancePrivatePreview = emptyVisMap();
          this.visibility.instancePreview = emptyVisMap();
          this.visibility.instanceAppliedLoopback = emptyVisMap();
          this.visibility.preflight = emptyVisMap();
          this.visibility.revokePreview = emptyVisMap();
          this.visibility.support.releaseConfirmed = emptyVisMap();
          this.visibility.support.error = "";
        },
        resetVisibilityDrafts: function () {
          this.resetVisibilityPreviews();
          this.visibility.instancePrivate = emptyVisMap();
          this.visibility.instanceHttpShare = emptyVisMap();
          this.visibility.instanceLanNetworks = emptyVisMap();
          this.visibility.instanceMode = emptyVisMap();
          this.visibility.instanceHost = emptyVisMap();
          this.visibility.instancePort = emptyVisMap();
          this.visibility.instanceAddressFamily = emptyVisMap();
        },
        loadVisibility: function (opts) {
          var self = this;
          if (!this.visibility) return Promise.resolve();
          var poll = !!(opts && opts.poll);
          var retryTransient = !!(opts && opts.retryTransient);
          var freshAfterWrite = !!(opts && opts.freshAfterWrite);
          if (opts && opts.verifyWrite && this.visibility.loading && this._visibilityFullRead &&
              this._visibilityLoadPromise) {
            // 可见范围写入结果不明时，不中断用户发起的完整核实。结束后再补一次读取。
            var observed = this.visibility.loadSeq;
            return Promise.resolve(this._visibilityLoadPromise).then(function () {
              if (self.visibility.loadSeq === observed) {
                return self.loadVisibility({ poll: true, verifyWrite: true });
              }
            });
          }
          if (opts && opts.verifyWrite) freshAfterWrite = true;
          if (poll && this.visibility.loading && !freshAfterWrite) {
            if (retryTransient) this._visibilityRetryTransient = true;
            return this._visibilityLoadPromise || Promise.resolve();
          }
          // 写前发出的查询无论是否成功，都不能作为写后证据。接管正在进行的全量刷新
          // 时保留其阻断和草稿初始化语义，避免使用已经清空的草稿走快速返回分支。
          if (freshAfterWrite && this.visibility.loading && this._visibilityFullRead) poll = false;
          this._visibilityFullRead = !poll;
          var seq = (this.visibility.loadSeq || 0) + 1;
          this.visibility.loadSeq = seq;
          if (this._cancelVisibilityRead) this._cancelVisibilityRead();
          this.visibility.loading = true;
          this._visibilityRetryTransient = retryTransient;
          if (!poll) this.visibility.error = "";
          this.visibility.refreshingDrafts = !poll || !!(opts && opts.verifyWrite) ||
            (freshAfterWrite && !!this.visibility.refreshingDrafts);
          if (!poll) this.resetVisibilityDrafts();
          var retryDelays = [300, 800];
          var controller = typeof AbortController !== "undefined" ? new AbortController() : null;
          var finishWait, cancel, deadline;
          var cancelled = new Promise(function (resolve, reject) {
            cancel = function (expired) {
              if (expired) reject(new Error("读取可见范围超时"));
              else resolve(null);
              if (controller) controller.abort();
              if (finishWait) finishWait();
            };
          });
          this._cancelVisibilityRead = cancel;
          // 单独注入超时钟，避免把退避时钟的推进当成整轮读取超时。
          var schedule = deps.setReadTimeout || (controller && setTimeoutFn);
          if (schedule) deadline = schedule(function () {
            if (self._cancelVisibilityRead === cancel) cancel(true);
          }, VISIBILITY_READ_MS);

          function fetchWithRetry(attempt) {
            var request = apiFetch(self, "/api/visibility", controller ? { signal: controller.signal } : {});
            return request.then(function (data) {
              if (self.visibility.loadSeq !== seq || self._cancelVisibilityRead !== cancel) return null;
              validateVisibilitySnapshot(data);
              if (data.model === "visibility-v1" && data.runtime && data.runtime.status === "unknown") {
                self.visibility.refreshingDrafts = true;
                var err = new Error("暂时无法读取网关运行配置");
                err.runtimeUnavailable = data.runtime.retryable === true;
                err.unverifiedSnapshot = data;
                throw err;
              }
              return data;
            }).catch(function (e) {
              if (self._cancelVisibilityRead !== cancel || self.visibility.loadSeq !== seq ||
                  (controller && controller.signal.aborted)) return null;
              if (!self._visibilityRetryTransient || attempt >= retryDelays.length ||
                  !isTransientVisibilityError(e)) throw e;
              return new Promise(function (resolve) {
                finishWait = function () {
                  clearTimeoutFn(self._visibilityRetryTimer);
                  self._visibilityRetryTimer = null;
                  resolve(null);
                };
                self._visibilityRetryTimer = setTimeoutFn(function () {
                  finishWait = null;
                  self._visibilityRetryTimer = null;
                  resolve(self.visibility.loadSeq === seq ? fetchWithRetry(attempt + 1) : null);
                }, retryDelays[attempt]);
              });
            });
          }
          var requestPromise = Promise.race([fetchWithRetry(0), cancelled])
            .then(function (data) {
              if (self.visibility.loadSeq !== seq) return data;
              self.visibility.loading = false;
              self.visibility.refreshingDrafts = false;
              if (self.visibility.management.lost && !self.visibility.apiVersionError) {
                self.visibility.management.lost = false;
                self.visibility.management.recoveryNotice = "";
                if (self._resumeAfterRecovery && !self._timer && !self.needToken) startPolling(self);
                self._resumeAfterRecovery = false;
              }
              var prevSnap = self.visibility.snapshot;
              var wasStale = !!self.visibility.stale;
              // 后台轮询只更新运行状态，策略或身份变化才作废旧预览并按实例粒度同步草稿。
              if (poll && !wasStale &&
                  sameJson(visibilityPolicyKey(data), visibilityPolicyKey(prevSnap))) {
                self.visibility.snapshot = data;
                self.visibility.outletEnabled = !!(data.outlet && data.outlet.enabled);
                self.refreshDetailAddressMode();
                return data;
              }
              var preserveUntouchedDrafts = !!(poll && prevSnap && prevSnap.model === data.model);
              if (poll) {
                if (preserveUntouchedDrafts) self.resetVisibilityPreviews();
                else self.resetVisibilityDrafts();
              }
              self.visibility.snapshot = data;
              self.visibility.stale = false;
              self.visibility.error = "";
              // 后台轮询只允许清除它自己触发的加载契约错误，不能静默解除
              // 由预览/写入接口不兼容触发的阻断。
              clearContractError(self, poll ? "load" : undefined);
              var revision = data.workspaceRevision;
              if (revision === undefined || revision === null) revision = data.visibilityRevision;
              if (revision === undefined || revision === null) revision = data.revision;
              if (typeof revision === "number") self.visibility.workspaceRevision = revision;
              if (data.managerPort !== undefined && data.managerPort !== null) {
                var mp = Number(data.managerPort);
                if (isFinite(mp) && mp > 0) self.visibility.managerPort = mp;
              }
              if (data.localRecoveryUrl) {
                self.visibility.localRecoveryUrl = String(data.localRecoveryUrl);
                var pm = /^https?:\/\/[^/:]+(?::(\d+))?/.exec(self.visibility.localRecoveryUrl);
                if (pm && pm[1]) self.visibility.managerPort = Number(pm[1]);
              } else {
                self.visibility.localRecoveryUrl =
                  "http://127.0.0.1:" + (self.visibility.managerPort || 17800) + "/";
              }
              if (typeof data.localRecoveryAvailable === "boolean") {
                self.visibility.localRecoveryAvailable = data.localRecoveryAvailable;
              }
              self.visibility.localRecoveryHint = data.localRecoveryHint || "";
              self.visibility.managementTransport = data.managementTransport || null;
              var syncWorkspaceDrafts = !preserveUntouchedDrafts ||
                !sameJson(visibilityWorkspaceDraftKey(data), visibilityWorkspaceDraftKey(prevSnap));
              if (syncWorkspaceDrafts) {
                self.visibility.management.scope =
                  (data.management && data.management.scope) || "local";
                self.visibility.management.networksText =
                  ((data.management && data.management.networks) || []).join(", ");
                if (data.applicationDefault) {
                  self.visibility.defaults["private"] = (data.applicationDefault["private"] || []).slice();
                }
              }
              self.visibility.outletEnabled = !!(data.outlet && data.outlet.enabled);
              self.refreshDetailAddressMode();
              var instances = data.instances;
              var prevInstances = (prevSnap && isPlainObject(prevSnap.instances)) ? prevSnap.instances : null;
              if (preserveUntouchedDrafts && prevInstances) {
                Object.keys(prevInstances).forEach(function (id) {
                  var next = mapGet(instances, id);
                  if (next && sameJson(visibilityInstanceDraftKey(next),
                                       visibilityInstanceDraftKey(prevInstances[id]))) return;
                  // 身份更换、删除和可选字段被撤销时，不能留下旧身份的输入。
                  ["instancePrivate", "instanceHttpShare", "instanceLanNetworks", "instanceMode",
                   "instanceHost", "instancePort", "instanceAddressFamily"].forEach(function (key) {
                    mapDelete(self.visibility[key], id);
                  });
                });
              }
              Object.keys(instances).forEach(function (id) {
                if (!hasOwn(instances, id)) return;
                var inst = instances[id];
                if (!isPlainObject(inst)) return;
                var prevInst = prevInstances && hasOwn(prevInstances, id) ? prevInstances[id] : null;
                if (
                  preserveUntouchedDrafts &&
                  prevInst &&
                  sameJson(visibilityInstanceDraftKey(inst), visibilityInstanceDraftKey(prevInst))
                ) {
                  return;
                }
                if (inst.managed && Array.isArray(inst.lanNetworks)) {
                  mapSet(self.visibility.instanceLanNetworks, id, inst.lanNetworks.join(", "));
                }
                if (
                  inst.managed &&
                  inst.authorized &&
                  Array.isArray(inst.authorized.httpShareScopes)
                ) {
                  mapSet(
                    self.visibility.instanceHttpShare,
                    id,
                    inst.authorized.httpShareScopes.slice()
                  );
                }
                if (
                  preserveUntouchedDrafts &&
                  inst.managed &&
                  inst.authorized &&
                  Array.isArray(inst.authorized["private"])
                ) {
                  mapSet(self.visibility.instancePrivate, id, inst.authorized["private"].slice());
                }
                // 恢复当前已保存的公网方式/监听地址/端口/地址族（含应用后与重开页面）。
                var binding = inst.authorized && inst.authorized.public;
                if (isPlainObject(binding)) {
                  var mode = binding.mode === "loopback" || binding.mode === "direct"
                    ? binding.mode : "";
                  mapSet(self.visibility.instanceMode, id, mode);
                  mapSet(self.visibility.instanceHost, id, binding.listenHost || "");
                  mapSet(
                    self.visibility.instancePort,
                    id,
                    binding.listenPort === undefined || binding.listenPort === null
                      ? "" : binding.listenPort
                  );
                  mapSet(self.visibility.instanceAddressFamily, id, binding.addressFamily || "");
                } else {
                  mapSet(self.visibility.instanceMode, id, "");
                  mapSet(self.visibility.instanceHost, id, "");
                  mapSet(self.visibility.instancePort, id, "");
                  mapSet(self.visibility.instanceAddressFamily, id, "");
                }
              });
              return data;
            })
            .catch(function (e) {
              if (self.visibility.loadSeq !== seq) return;
              self.visibility.loading = false;
              self.visibility.refreshingDrafts = false;
              self.visibility.stale = true;
              // 首次加载也保留诊断资料。不得用未经核实的新身份为旧草稿背书。
              if (!self.visibility.snapshot && e && e.unverifiedSnapshot) {
                self.visibility.snapshot = e.unverifiedSnapshot;
              }
              self.resetVisibilityPreviews();
              if (e && e.contract) {
                markContractError(self, e, "load");
                self.visibility.error = e.message;
              } else {
                self.visibility.error = loadErrorText(e);
              }
              self.refreshDetailAddressMode();
            });
          this._visibilityLoadPromise = requestPromise;
          requestPromise.then(function () {
            if (deadline !== undefined) clearTimeoutFn(deadline);
            if (self._cancelVisibilityRead === cancel) self._cancelVisibilityRead = null;
            if (self._visibilityLoadPromise === requestPromise) {
              self._visibilityLoadPromise = null;
              self._visibilityRetryTransient = false;
            }
          });
          return requestPromise;
        },
        visibilityBlockMessage: function () {
          var v = this.visibility;
          if (!v) return "";
          if (v.apiVersionError) return v.apiVersionError;
          if (v.apiContractError) return v.apiContractError;
          if (v.refreshingDrafts || (v.loading && !v.snapshot)) return "正在读取可见范围";
          if (v.stale) return "可见范围状态已过期或加载失败，请先刷新状态并重新核实后再操作";
          return "";
        },
        visibilityActionsBlocked: function () {
          return !!this.visibilityBlockMessage();
        },
        visibilityIsWritableInstance: function (inst) {
          if (!isPlainObject(inst) || !inst.managed) return false;
          if (inst.orphan) return false;
          if (inst.writable === false) return false;
          // 与列表徽章、地址判定共用同一身份门槛：身份字段缺失/待核实同样不可写。
          return hasActiveIdentity(inst);
        },
        visibilityInstanceEntries: function () {
          var snap = this.visibility && this.visibility.snapshot;
          if (!snap || !isPlainObject(snap.instances)) return [];
          var out = [];
          Object.keys(snap.instances).forEach(function (key) {
            if (!hasOwn(snap.instances, key)) return;
            var inst = snap.instances[key];
            if (isPlainObject(inst)) out.push({ key: key, inst: inst });
          });
          return out;
        },
        visibilityTargetInstances: function () {
          var self = this;
          return this.visibilityInstanceEntries()
            .filter(function (entry) { return self.visibilityIsWritableInstance(entry.inst); })
            .map(function (entry) { return entry.inst; });
        },
        visibilitySupportEntries: function () {
          var self = this;
          return this.visibilityInstanceEntries().filter(function (entry) {
            return !self.visibilityIsWritableInstance(entry.inst);
          });
        },
        visibilityReviewInstances: function () {
          return this.visibilityInstanceEntries().filter(function (entry) {
            var inst = entry.inst;
            return inst.managed && inst.identityState === "active" &&
              (inst.reviewRequired === true || inst.operationStage === "review_required");
          });
        },
        visibilityHasBlockReuse: function () {
          var snap = this.visibility && this.visibility.snapshot;
          if (snap && snap.applyState && snap.applyState.blockReuse) return true;
          return this.visibilityInstanceEntries().some(function (entry) {
            return entry.inst.recoverRequired === true ||
              entry.inst.identityState === "recovery_required";
          });
        },
        visibilityRecoveryText: function () {
          var snap = this.visibility && this.visibility.snapshot;
          var applyState = (snap && snap.applyState) || {};
          if (this.visibilityHasBlockReuse()) {
            return "检测到受阻塞网关状态（blockReuse=" + (applyState.blockReuse ? "true" : "false") +
              (applyState.stage ? "，阶段 " + applyState.stage : "") +
              "）；核实监听与运行配置后需执行受保护恢复。";
          }
          return "当前未检测到受阻塞网关或 recovery_required 身份。";
        },
        visibilityInstanceSourceText: function (inst) {
          var labels = {
            "default": "应用默认值",
            "import": "导入参数",
            "manual": "手动配置",
            "restored": "恢复/克隆",
            "migration": "迁移沿用",
            "unknown": "未知来源（旧记录）",
          };
          var source = inst && inst.privateScopeSource;
          var label = (inst && inst.privateScopeSourceLabel) || labels[source] ||
            source || "未知来源（旧记录）";
          return "私网来源：" + label;
        },
        visibilityReservationKey: function (r) {
          if (!isPlainObject(r)) return "res:unknown";
          return "res:" + [
            r.instanceId || "",
            r.purpose || "",
            r.port === undefined || r.port === null ? "" : String(r.port),
            r.addressFamily || "",
            r.listenHost || "",
            r.alias || "",
          ].join("|");
        },
        visibilityReservationsList: function () {
          var self = this;
          var snap = this.visibility && this.visibility.snapshot;
          var raw = (snap && Array.isArray(snap.reservations)) ? snap.reservations : [];
          var out = [];
          raw.forEach(function (r) {
            if (!isPlainObject(r)) return;
            var item = Object.assign({}, r);
            item.listenHost = r.listenHost || r.listen_host || "";
            item.addressFamily = r.addressFamily || r.address_family ||
              (item.listenHost.indexOf(":") >= 0 ? "ipv6" : "ipv4");
            item.instanceId = r.instanceId || r.instance_id || "";
            item.purpose = r.purpose || "";
            item.state = r.state || "reserved";
            item.alias = r.alias || "";
            item.key = self.visibilityReservationKey(item);
            out.push(item);
          });
          return out;
        },
        visibilityDependencyGroups: function (list) {
          if (!Array.isArray(list)) {
            var snap = this.visibility && this.visibility.snapshot;
            list = (snap && snap.outlet && snap.outlet.dependencies) || [];
          }
          var reasonLabels = {
            public_port_reservation: "公网端口保留",
            identity_public_mode: "身份残留公网方式",
            route_manifest_public: "路由清单残留",
            unfinished_public_operation: "未完成公网操作",
          };
          var groups = [];
          var byKey = emptyVisMap();
          list.forEach(function (dep) {
            if (!isPlainObject(dep)) return;
            var iid = String(dep.instance_id || "未知实例");
            var group = mapGet(byKey, iid);
            if (!group) {
              group = {
                instanceId: iid,
                entries: [],
                activeCount: 0,
                residualCount: 0,
                hasActive: false,
                hasResidual: false,
              };
              mapSet(byKey, iid, group);
              groups.push(group);
            }
            var residual = !!dep.residual;
            var mode = dep.mode || "未知方式";
            var host = dep.listen_host || "";
            var port = dep.listen_port || "";
            var where = host || port ? host + (port ? ":" + port : "") : "未知地址";
            var reasonLabel = reasonLabels[dep.reason] || dep.reason || "待核实";
            var label = mode + " " + where +
              (residual ? "（待核实保留：" + reasonLabel + "）" : "（生效入口）");
            group.entries.push({
              instance_id: dep.instance_id,
              mode: mode,
              listen_host: host,
              listen_port: port,
              residual: residual,
              reason: dep.reason || "",
              label: label,
            });
            if (residual) group.residualCount += 1;
            else group.activeCount += 1;
            group.hasActive = group.activeCount > 0;
            group.hasResidual = group.residualCount > 0;
          });
          return groups;
        },
        visibilityDependencySummary: function (list) {
          var groups = this.visibilityDependencyGroups(list);
          if (!groups.length) return "无";
          return groups.map(function (group) {
            return group.instanceId + "（" +
              group.entries.map(function (entry) { return entry.label; }).join("；") + "）";
          }).join("、");
        },
        visibilityDependencyGroupText: function (group) {
          if (!group || !Array.isArray(group.entries)) return "";
          return group.entries.map(function (entry) { return entry.label; }).join("；");
        },
        visibilityDependencyInstanceCount: function (list) {
          return this.visibilityDependencyGroups(list).filter(function (group) {
            return group.hasActive;
          }).length;
        },
        visibilityOutletDependencies: function () {
          var snap = this.visibility && this.visibility.snapshot;
          return (snap && snap.outlet && Array.isArray(snap.outlet.dependencies))
            ? snap.outlet.dependencies : [];
        },
        visibilityOutletDependencyGroups: function () {
          return this.visibilityDependencyGroups(this.visibilityOutletDependencies());
        },
        visibilityOutletDependencyCount: function () {
          return this.visibilityDependencyInstanceCount(this.visibilityOutletDependencies());
        },
        visibilityOutletResidualCount: function () {
          return this.visibilityDependencyGroups(this.visibilityOutletDependencies())
            .reduce(function (sum, group) { return sum + group.residualCount; }, 0);
        },
        visibilityInvalidateInstanceDerived: function (instanceId) {
          invalidateRead(this.visibility, "private:" + instanceId);
          invalidateRead(this.visibility, "public:" + instanceId);
          invalidateRead(this.visibility, "preflight:" + instanceId);
          invalidateRead(this.visibility, "revoke:" + instanceId);
          mapDelete(this.visibility.instancePrivatePreview, instanceId);
          mapDelete(this.visibility.instancePreview, instanceId);
          mapDelete(this.visibility.preflight, instanceId);
          mapDelete(this.visibility.revokePreview, instanceId);
        },
        visibilityInvalidatePublicPreviews: function (instanceId) {
          if (instanceId !== undefined && instanceId !== null) {
            this.visibilityInvalidateInstanceDerived(instanceId);
            invalidateRead(this.visibility, "outlet");
          } else {
            this.visibility.readSeq = emptyVisMap();
            this.visibility.instancePreview = emptyVisMap();
            this.visibility.preflight = emptyVisMap();
            this.visibility.revokePreview = emptyVisMap();
          }
          this.visibility.outletPreview = null;
          this.visibility.outletConfirmStop = false;
        },
        visibilityInvalidateAllPreviews: function () {
          this.visibility.readSeq = emptyVisMap();
          this.visibility.management.preview = null;
          this.visibility.defaults.preview = null;
          this.visibility.outletPreview = null;
          this.visibility.outletConfirmStop = false;
          this.visibility.instancePrivatePreview = emptyVisMap();
          this.visibility.instancePreview = emptyVisMap();
          this.visibility.preflight = emptyVisMap();
          this.visibility.revokePreview = emptyVisMap();
        },
        visibilityInstances: function () {
          return this.visibilityInstanceEntries().map(function (entry) { return entry.inst; });
        },
        visibilityInstanceById: function (instanceId) {
          var snap = this.visibility && this.visibility.snapshot;
          if (!snap || !isPlainObject(snap.instances)) return null;
          if (!hasOwn(snap.instances, instanceId)) return null;
          var inst = snap.instances[instanceId];
          return isPlainObject(inst) ? inst : null;
        },
        visibilityIsLegacy: function () {
          var snap = this.visibility && this.visibility.snapshot;
          return !!(snap && snap.model === "legacy");
        },
        visibilityGatewayRestricted: function () {
          var snap = this.visibility && this.visibility.snapshot;
          // 网关启动被阻断（blocked）与受限预览（restricted）一样必须禁用全部可见范围写入口。
          return !!(snap && snap.gateway && (snap.gateway.restricted || snap.gateway.blocked));
        },
        visibilityGatewayState: function () {
          var snap = this.visibility && this.visibility.snapshot;
          var gw = snap && snap.gateway;
          if (!gw) return "unknown";
          if (typeof gw.state === "string" && gw.state) return gw.state;
          if (gw.blocked) return "blocked";
          if (gw.restricted) return "restricted_preview";
          var rec = gw.recovery || {};
          if (rec.recoveryNextRetryAt) return "recovering";
          if (gw.running === false) return "not_running";
          if (gw.actualGateway) return "running";
          return "unverified";
        },
        visibilityGatewaySteps: function () {
          var snap = this.visibility && this.visibility.snapshot;
          var gw = snap && snap.gateway;
          var steps = (gw && Array.isArray(gw.steps) && gw.steps) ? gw.steps.slice() : [];
          var rec = gw && gw.recovery;
          if (rec && Array.isArray(rec.recoverySteps)) {
            rec.recoverySteps.forEach(function (step) {
              if (step && steps.indexOf(step) < 0) steps.push(step);
            });
          }
          return steps;
        },
        visibilityGatewayText: function () {
          var snap = this.visibility && this.visibility.snapshot;
          var gw = snap && snap.gateway;
          if (!gw) return "";
          var expected = gw.expectedGateway || "";
          var rec = gw.recovery || {};
          if (gw.blocked) {
            return "网关启动已阻断（期望 " + (expected || "未知") + "）：" +
              (gw.blockedReason || (gw.reasons || []).join("；") || "当前配置无法启动");
          }
          var state = this.visibilityGatewayState();
          if (state === "restricted_preview" || gw.restricted) {
            var parts = (gw.reasons || []).concat(gw.restrictions || []).filter(function (item, idx, arr) {
              return !!item && arr.indexOf(item) === idx;
            });
            var actualGateway = gw.actualGateway;
            if (!actualGateway) {
              return "本机预览可用（受限，未核实进程；期望：" + (expected || "未知") + "）：" +
                (parts.join("；") || "当前网关不支持远程可见范围");
            }
            return "实际网关受限（" + actualGateway + "）：" +
              (parts.join("；") || "当前网关不支持远程可见范围");
          }
          if (state === "recovering") {
            var retry = rec.recoveryNextRetryAt ? ("；下次重试 " + rec.recoveryNextRetryAt) : "";
            var cat = rec.failureCategory ? ("；失败类别 " + rec.failureCategory) : "";
            return "网关恢复中（期望 " + (expected || "未知") + "；已尝试 " +
              (rec.recoveryAttempts || 0) + " 次" + retry + cat + "；实际后端未确认）";
          }
          if (state === "not_running") {
            return "网关未运行（期望 " + (expected || "未知") + "；已核实未运行，实际后端未核实）" +
              (rec.failureCategory ? "；失败类别 " + rec.failureCategory : "") +
              (rec.recoveryStoppedReason ? "；停止原因 " + rec.recoveryStoppedReason : "");
          }
          if (state === "unavailable") {
            return "网关不可用（期望 " + (expected || "未知") + "；实际 " +
              (gw.actualGateway || "未确认") + "；运行配置或恢复失败）" +
              (rec.failureCategory ? "；失败类别 " + rec.failureCategory : "") +
              (rec.recoveryStoppedReason ? "；停止原因 " + rec.recoveryStoppedReason : "");
          }
          var actual = gw.actualGateway || "";
          if (!actual) {
            return "实际网关未核实（期望：" + (expected || "未知") + "；状态待核实）";
          }
          if (expected && actual !== expected) {
            return "实际网关：" + actual + "（期望：" + expected + "）";
          }
          return "实际网关：" + actual + (gw.running === true ? "（运行中）" : "");
        },
        visibilityRecoveryUrl: function () {
          var pv = this.visibility && this.visibility.management && this.visibility.management.preview;
          if (pv && pv.localRecoveryUrl) return pv.localRecoveryUrl;
          if (this.visibility && this.visibility.localRecoveryUrl) {
            return this.visibility.localRecoveryUrl;
          }
          return "http://127.0.0.1:" + ((this.visibility && this.visibility.managerPort) || 17800) + "/";
        },
        visibilityRecoveryAvailable: function () {
          var pv = this.visibility && this.visibility.management && this.visibility.management.preview;
          if (pv && typeof pv.localRecoveryAvailable === "boolean") return pv.localRecoveryAvailable;
          return this.visibility ? this.visibility.localRecoveryAvailable !== false : true;
        },
        visibilityRecoveryHint: function () {
          var pv = this.visibility && this.visibility.management && this.visibility.management.preview;
          if (pv && pv.localRecoveryHint) return pv.localRecoveryHint;
          return (this.visibility && this.visibility.localRecoveryHint) || "";
        },
        visibilityTransportText: function () {
          var preview = this.visibility.management.preview;
          var t = (preview && preview.managementTransport) || this.visibility.managementTransport;
          if (!t) return "";
          if (t.error) return "管理面传输信息不可用：" + t.error;
          var parts = [];
          parts.push((preview && preview.managementTransport ? "目标管理面传输" : "当前管理面传输") + "，HTTPS 要求 " + (t.requiresHttps ? "是" : "否"));
          parts.push("TLS 模式：" + (t.tlsMode || "未知"));
          parts.push("入口端口：" + (t.port || "未知"));
          parts.push("就绪：" + (t.ready ? "是" : "否"));
          if (t.rootFingerprint || t.caFingerprint) {
            parts.push("CA 指纹：" + (t.rootFingerprint || t.caFingerprint));
          }
          if (t.exportCommand) parts.push("导出 CA：" + t.exportCommand);
          if (t.reasons && t.reasons.length) parts.push("未就绪原因：" + t.reasons.join("；"));
          return parts.join("；");
        },
        visibilityInstanceMeta: function (inst) {
          if (!inst) return "";
          var label = inst.statusLabel || inst.status || "";
          if (inst.reason) return label ? label + " · " + inst.reason : String(inst.reason);
          return String(label);
        },
        visibilityPublicBindingText: function (inst) {
          var binding = inst && inst.authorized && inst.authorized.public;
          if (!binding) return "无";
          var mode = binding.mode || "未知";
          var host = binding.listenHost || "";
          var port = binding.listenPort || "";
          var family = binding.addressFamily || "";
          var where = host || port ? host + ":" + port : "";
          var pieces = [mode];
          if (family) pieces.push(family);
          if (where) pieces.push(where);
          return pieces.join(" · ");
        },
        visibilityRuntimeStateText: function (inst) {
          if (!inst) return "";
          var parts = [];
          parts.push("目标状态 " + (inst.statusLabel || inst.status || "未知"));
          var runtime = inst.runtimeConfig;
          if (runtime) {
            parts.push("运行配置 " + (runtime.status || "unknown") +
              (runtime.detail ? "（" + runtime.detail + "）" : ""));
          }
          if (inst.listeners && inst.listeners.status) {
            parts.push("实际监听 " + inst.listeners.status);
          }
          return parts.join("；");
        },
        visibilityEntryList: function (list) {
          if (!list || !list.length) return "无";
          return list.map(function (item) {
            if (!item || typeof item !== "object") return String(item);
            if (item.kind === "public") {
              var host = item.listen_host || item.listenHost || "";
              var port = item.listen_port || item.listenPort || "";
              return "公网 " + (item.mode || "") + " " + host + ":" + port;
            }
            if (item.kind === "lan_network") return "LAN 网段 " + (item.network || item.scope || "");
            if (item.kind === "private") return "私网 " + (item.scope || "");
            if (item.kind === "http_share") {
              var shareLabel = LWA.httpShareScopeLabel(item.scope || "");
              var actionLabel = item.action === "remove" ? "关闭/移除" : "新增";
              var where = item.listen_host && item.listen_port
                ? " " + item.listen_host + ":" + item.listen_port +
                  (item.alias ? "/" + item.alias + "/" : "")
                : "";
              return shareLabel + "（" + actionLabel + "）" + where;
            }
            return String(item.kind || JSON.stringify(item));
          }).join("、");
        },
        visibilityWorkspaceRevision: function () {
          if (!this.visibility) return null;
          var r = this.visibility.workspaceRevision;
          if (r === null || r === undefined) {
            var snap = this.visibility.snapshot;
            if (snap) {
              r = snap.workspaceRevision;
              if (r === undefined || r === null) r = snap.visibilityRevision;
              if (r === undefined || r === null) r = snap.revision;
            }
          }
          return typeof r === "number" && isFinite(r) ? r : null;
        },
        visibilityInstanceRevision: function (instanceId) {
          var inst = this.visibilityInstanceById(instanceId);
          if (!inst) return null;
          var rev = inst.policyRevision;
          return typeof rev === "number" && isFinite(rev) ? rev : null;
        },
        visibilityFocusError: function (key, fallbackSelector) {
          var self = this;
          var run = function () {
            if (!doc) return;
            var target = null;
            var nodes = doc.querySelectorAll ? doc.querySelectorAll("[data-vis-error]") : [];
            for (var i = 0; i < nodes.length; i++) {
              if (nodes[i].getAttribute("data-vis-error") === key) {
                target = nodes[i];
                break;
              }
            }
            if (!target && fallbackSelector && doc.querySelector) {
              target = doc.querySelector(fallbackSelector);
            }
            if (target && typeof target.focus === "function") target.focus();
          };
          if (this && typeof this.$nextTick === "function") this.$nextTick(run);
          else setTimeoutFn(run, 0);
        },
        visibilityPrivateList: function (instanceId) {
          var draft = mapGet(this.visibility.instancePrivate, instanceId);
          if (Array.isArray(draft)) return draft.slice();
          var inst = this.visibilityInstanceById(instanceId) || {};
          return ((inst.authorized && inst.authorized["private"]) || []).slice();
        },
        hasVisibilityPrivate: function (instanceId, scope) {
          return this.visibilityPrivateList(instanceId).indexOf(scope) >= 0;
        },
        visibilityHttpShareSupported: function () {
          var snap = this.visibility && this.visibility.snapshot;
          if (!snap || snap.model !== "visibility-v1") return false;
          if (isPlainObject(snap.httpShare) && snap.httpShare.status !== undefined) return true;
          return this.visibilityInstanceEntries().some(function (entry) {
            return !!(
              entry.inst &&
              entry.inst.authorized &&
              Array.isArray(entry.inst.authorized.httpShareScopes)
            );
          });
        },
        visibilityInternalHttps: function () {
          var snap = this.visibility && this.visibility.snapshot;
          if (!snap) return false;
          if (
            isPlainObject(snap.httpShare) &&
            typeof snap.httpShare.internalHttpsEnabled === "boolean"
          ) {
            return snap.httpShare.internalHttpsEnabled;
          }
          var tr = snap.managementTransport;
          if (tr && tr.tlsMode) return tr.tlsMode === "internal";
          return this.visibilityInstanceEntries().some(function (entry) {
            var urls = (entry.inst && entry.inst.recommendedUrls) || [];
            return urls.some(function (item) {
              return (
                item &&
                typeof item.kind === "string" &&
                item.kind.indexOf("private-") === 0 &&
                /^https:\/\//i.test(String(item.url || ""))
              );
            });
          });
        },
        visibilityHttpShareList: function (instanceId) {
          var draft = mapGet(this.visibility.instanceHttpShare, instanceId);
          if (Array.isArray(draft)) return draft.slice();
          var inst = this.visibilityInstanceById(instanceId) || {};
          var scopes = inst.authorized && inst.authorized.httpShareScopes;
          return Array.isArray(scopes) ? scopes.slice() : [];
        },
        hasVisibilityHttpShare: function (instanceId, scope) {
          return this.visibilityHttpShareList(instanceId).indexOf(scope) >= 0;
        },
        visibilityShareOpenReason: function (inst, scope) {
          var v = this.visibility || {};
          var snap = v.snapshot;
          if (!inst) return "实例状态待核实";
          if (!snap) return "可见范围状态待核实，请先刷新状态";
          if (snap.model === "legacy") return "旧工作区不支持私网 HTTP 分享";
          if (snap.model !== "visibility-v1") return "当前模型不支持私网 HTTP 分享";
          if (v.stale || v.apiVersionError || v.apiContractError) {
            return "可见范围状态待核实，请先刷新状态";
          }
          if (v.refreshingDrafts) return "正在读取可见范围，请稍候";
          if (!this.visibilityHttpShareSupported()) {
            return "当前版本不支持 HTTP 分享，请更新管理页/后端后重试";
          }
          if (!this.visibilityIsWritableInstance(inst)) {
            return "实例身份或归属待核实，不能新开 HTTP 分享";
          }
          if (this.visibilityGatewayRestricted()) {
            return "当前网关受限或启动阻断，不能新开 HTTP 分享；已开启的分享仍可关闭或进入风险恢复";
          }
          if (!this.visibilityInternalHttps()) {
            return "未启用内部 HTTPS，不能新开 HTTP 分享";
          }
          if (
            isPlainObject(snap.httpShare) &&
            Object.prototype.hasOwnProperty.call(snap.httpShare, "sharePort") &&
            !snap.httpShare.sharePort
          ) {
            return "未配置 HTTP 分享入口端口，不能新开 HTTP 分享";
          }
          if (
            isPlainObject(snap.httpShare) &&
            snap.httpShare.available === false &&
            Array.isArray(snap.httpShare.reasons) &&
            snap.httpShare.reasons.length
          ) {
            return snap.httpShare.reasons.join("；");
          }
          if (this.visibilityPrivateList(inst.instanceId).indexOf(scope) < 0) {
            return "请先授权 " + (scope === "tailscale" ? "Tailscale" : "LAN") + " 私网访问";
          }
          var recommended = Array.isArray(inst.recommendedUrls) ? inst.recommendedUrls : [];
          var hasHttpsPrimary = recommended.some(function (item) {
            if (!item || item.kind !== "private-" + scope) return false;
            return (
              /^https:\/\//i.test(String(item.url || "")) ||
              String(item.protocol || "").toLowerCase() === "https"
            );
          });
          if (!hasHttpsPrimary) {
            return "缺少可信网卡地址或 HTTPS 主入口尚未核实，不能新开 HTTP 分享";
          }
          return "";
        },
        visibilityShareScopeEnabled: function (inst, scope) {
          if (!inst) return false;
          if (this.visibilityActionsBlocked()) return false;
          if (this.hasVisibilityHttpShare(inst.instanceId, scope)) return true;
          return !this.visibilityShareOpenReason(inst, scope);
        },
        visibilityShareScopeHint: function (inst, scope) {
          if (!inst) return "";
          if (this.hasVisibilityHttpShare(inst.instanceId, scope)) {
            var info = LWA.httpShareInfo(inst, scope);
            if (info.authorized && !info.verified && info.risk) return info.risk;
            if (this.visibilityGatewayRestricted()) {
              return "网关受限/阻断：已开启的分享仍可取消勾选并确认关闭或进入风险恢复";
            }
            return "";
          }
          return this.visibilityShareOpenReason(inst, scope);
        },
        visibilityShareInfos: function (inst) {
          if (!inst) return [];
          var out = [];
          var self = this;
          ["lan", "tailscale"].forEach(function (scope) {
            var info = LWA.httpShareInfo(inst, scope);
            if (info.authorized || info.risk || self.hasVisibilityHttpShare(inst.instanceId, scope)) {
              out.push(info);
            }
          });
          return out;
        },
        visibilityPrimaryHttpsUrl: function (inst, scope) {
          var recommended = (inst && Array.isArray(inst.recommendedUrls))
            ? inst.recommendedUrls : [];
          for (var i = 0; i < recommended.length; i++) {
            var item = recommended[i];
            if (
              item &&
              item.kind === "private-" + scope &&
              /^https:\/\//i.test(String(item.url || ""))
            ) {
              return String(item.url);
            }
          }
          for (var j = 0; j < recommended.length; j++) {
            var first = recommended[j];
            if (
              first &&
              first.kind === "private-" + scope &&
              /^https?:\/\//i.test(String(first.url || ""))
            ) {
              return String(first.url);
            }
          }
          return "";
        },
        visibilityPrimaryLabel: function (inst, scope) {
          var name = scope === "tailscale" ? "Tailscale" : "局域网";
          return /^http:\/\//i.test(this.visibilityPrimaryHttpsUrl(inst, scope))
            ? name + " HTTP 主入口（明文）" : name + " HTTPS 主入口（默认）";
        },
        visibilityPrimaryCopyLabel: function (inst, scope) {
          return /^http:\/\//i.test(this.visibilityPrimaryHttpsUrl(inst, scope))
            ? "HTTP 主入口（明文）" : "HTTPS 主入口";
        },
        visibilityHasShareResidual: function (inst) {
          return this.visibilityShareInfos(inst).some(function (info) {
            return !info.authorized && !!info.risk;
          });
        },
        visibilityToggleInstancePrivate: function (instanceId, scope, checked) {
          invalidateRead(this.visibility, "private:" + instanceId);
          var list = this.visibilityPrivateList(instanceId).filter(function (item) {
            return item !== scope;
          });
          if (checked) list.push(scope);
          list.sort();
          mapSet(this.visibility.instancePrivate, instanceId, list);
          if (!checked) {
            // 取消私网范围授权时同步撤销该范围 HTTP 分享，重新授权不得恢复旧分享。
            var shares = this.visibilityHttpShareList(instanceId).filter(function (item) {
              return item !== scope;
            });
            mapSet(this.visibility.instanceHttpShare, instanceId, shares);
          }
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          this.visibility.shareManual = { show: false, url: "", label: "" };
        },
        visibilityToggleInstanceHttpShare: function (instanceId, scope, checked) {
          var inst = this.visibilityInstanceById(instanceId);
          if (!inst) return Promise.resolve();
          if (checked) {
            var reason = this.visibilityShareOpenReason(inst, scope);
            if (reason) {
              mapSet(this.visibility.instancePrivateError, instanceId, reason);
              this.visibilityFocusError(
                "instance-private:" + instanceId,
                '[data-instance-section="private"] [data-http-share="' + scope + '"]'
              );
              return Promise.resolve();
            }
          }
          invalidateRead(this.visibility, "private:" + instanceId);
          var list = this.visibilityHttpShareList(instanceId).filter(function (item) {
            return item !== scope;
          });
          if (checked) list.push(scope);
          list.sort();
          mapSet(this.visibility.instanceHttpShare, instanceId, list);
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          this.visibility.shareManual = { show: false, url: "", label: "" };
          // P07.01：勾选/取消 HTTP 分享自动只读预览；确认按钮仍须显式提交。
          if (!this.visibilityActionsBlocked()) {
            return this.visibilityPreviewInstancePrivate(instanceId);
          }
          return Promise.resolve();
        },
        visibilityPrivateDraftIsClosingOnly: function (inst) {
          if (!inst) return false;
          var currentPrivate = (inst.authorized && Array.isArray(inst.authorized.private))
            ? inst.authorized.private.slice().sort() : [];
          var currentShare = (inst.authorized && Array.isArray(inst.authorized.httpShareScopes))
            ? inst.authorized.httpShareScopes.slice().sort() : [];
          var draftPrivate = this.visibilityPrivateList(inst.instanceId).slice().sort();
          var draftShare = this.visibilityHttpShareList(inst.instanceId).slice().sort();
          var changed = !sameStringList(draftPrivate, currentPrivate) ||
            !sameStringList(draftShare, currentShare);
          // 授权未变但仍有未授权残留监听：清理属于关闭类操作。
          if (!changed) return this.visibilityHasShareResidual(inst);
          var adds = draftPrivate.some(function (s) { return currentPrivate.indexOf(s) < 0; }) ||
            draftShare.some(function (s) { return currentShare.indexOf(s) < 0; });
          return !adds;
        },
        visibilityPreviewIsClosingOnly: function (preview) {
          if (!preview) return false;
          if (!preview.changed) return false;
          if (Array.isArray(preview.added) && preview.added.length > 0) return false;
          var removed = Array.isArray(preview.removed) ? preview.removed : [];
          if (removed.some(function (item) {
            return item && (item.kind === "http_share" || item.kind === "private" || item.kind === "lan_network");
          })) return true;
          var current = preview.current_http_share_scopes || [];
          var target = preview.target_http_share_scopes !== undefined
            ? preview.target_http_share_scopes
            : (preview.target_policy && preview.target_policy.httpShareScopes);
          if (Array.isArray(current) && Array.isArray(target)) {
            return target.every(function (scope) { return current.indexOf(scope) >= 0; }) &&
              (target.length < current.length ||
                (preview.effectiveMismatch === true || (preview.repair_actions || []).length > 0));
          }
          return false;
        },
        visibilityPrivatePreviewDisabled: function (inst) {
          if (!inst || this.visibility.instancePrivateSubmitting[inst.instanceId] ||
              this.visibilityActionsBlocked()) return true;
          if (!this.visibilityGatewayRestricted()) return false;
          // 网关受限时仅允许“关闭已有入口”的预览，禁止新开或扩大范围。
          return !this.visibilityPrivateDraftIsClosingOnly(inst);
        },
        visibilityPrivateApplyDisabled: function (inst) {
          if (!inst) return true;
          var preview = mapGet(this.visibility.instancePrivatePreview, inst.instanceId);
          if (!preview || preview.blocked || preview.changed === false) return true;
          if (this.visibility.instancePrivateSubmitting[inst.instanceId] ||
              this.visibilityActionsBlocked()) return true;
          if (this.visibilityGatewayRestricted() && !this.visibilityPreviewIsClosingOnly(preview)) {
            return true;
          }
          return false;
        },
        visibilityDismissManualCopy: function () {
          this.visibility.shareManual = { show: false, url: "", label: "" };
        },
        visibilityMigrationLinks: function () {
          var mig = this.visibility.diagnostics && this.visibility.diagnostics.migration;
          var links = (mig && Array.isArray(mig.links)) ? mig.links : [];
          return links.filter(function (link) {
            return link && (link.oldUrl || link.newUrl || link.status !== "retain");
          });
        },
        visibilityConflictReasonText: function (reasons) {
          var labels = {
            system_in_use: "系统已占用",
            system_unknown: "系统占用未知",
          };
          return (Array.isArray(reasons) ? reasons : []).map(function (reason) {
            return labels[reason] || String(reason || "");
          }).filter(function (text) { return !!text; }).join("、");
        },
        visibilityCapacityText: function () {
          var cap = this.visibility.diagnostics && this.visibility.diagnostics.capacity;
          if (!cap) return "";
          var occ = cap.occupancy || {};
          var systemInUse = (occ.systemInUse || cap.systemInUse || []);
          var systemUnknown = (occ.systemUnknown || cap.systemUnknown || []);
          var parts = [
            "端口池 " + (cap.start || 0) + "-" + (cap.end || 0) + "（总数 " + (cap.total || 0) + "）",
            "已登记 " + (cap.allocated || 0),
            "账面余量 " + (cap.bookedFree !== undefined && cap.bookedFree !== null ? cap.bookedFree : cap.free || 0),
            "可绑定 " + (cap.bindable !== undefined && cap.bindable !== null ? cap.bindable : "待探测"),
          ];
          if (cap.probeEnabled) {
            parts.push("系统已占用 " + systemInUse.length);
            parts.push("系统未知 " + systemUnknown.length);
          } else {
            parts.push("系统端口未探测");
          }
          if (cap.reservedLedgerError) parts.push("保留账本错误：" + cap.reservedLedgerError);
          return parts.join("；");
        },
        visibilityCloseShareDraft: function (instanceId, scope) {
          invalidateRead(this.visibility, "private:" + instanceId);
          var list = this.visibilityHttpShareList(instanceId).filter(function (item) {
            return item !== scope;
          });
          mapSet(this.visibility.instanceHttpShare, instanceId, list);
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          this.visibility.shareManual = { show: false, url: "", label: "" };
          if (!this.visibilityActionsBlocked()) {
            return this.visibilityPreviewInstancePrivate(instanceId);
          }
          return Promise.resolve();
        },
        visibilitySharePreviewRemoved: function (preview) {
          if (!preview || !Array.isArray(preview.removed)) return [];
          return preview.removed.filter(function (item) {
            return item && item.kind === "http_share";
          });
        },
        visibilitySharePreviewAdded: function (preview) {
          if (!preview || !Array.isArray(preview.added)) return [];
          return preview.added.filter(function (item) {
            return item && item.kind === "http_share";
          });
        },
        visibilityPreviewCopyScopes: function (instanceId) {
          var preview = mapGet(this.visibility.instancePrivatePreview, instanceId);
          if (!preview || preview.blocked || preview.changed === false) return [];
          var candidates = [];
          this.visibilitySharePreviewAdded(preview).forEach(function (item) {
            if (item && item.scope && candidates.indexOf(item.scope) < 0) candidates.push(item.scope);
          });
          var reportedAdded = Array.isArray(preview.http_share_added) ? preview.http_share_added : [];
          reportedAdded.forEach(function (scope) {
            if (scope && candidates.indexOf(scope) < 0) candidates.push(scope);
          });
          var draft = this.visibilityHttpShareList(instanceId);
          return candidates.filter(function (scope) { return draft.indexOf(scope) >= 0; });
        },
        visibilityShareRemovedText: function (removed) {
          if (!Array.isArray(removed) || !removed.length) return "";
          return removed.map(function (item) {
            if (!item || item.kind !== "http_share") return "";
            var scope = LWA.httpShareScopeLabel(item.scope || "");
            var where = "";
            if (item.listen_host && item.listen_port) {
              var host = String(item.listen_host);
              if (host.indexOf(":") >= 0 && host.charAt(0) !== "[") host = "[" + host + "]";
              where = " http://" + host + ":" + item.listen_port;
              if (item.alias) where += "/" + item.alias + "/";
            }
            return scope + where;
          }).filter(function (text) { return !!text; }).join("、");
        },
        visibilityInstanceLanNetworksBody: function (instanceId) {
          if (!hasOwn(this.visibility.instanceLanNetworks, instanceId)) return undefined;
          var raw = mapGet(this.visibility.instanceLanNetworks, instanceId);
          if (raw === undefined || raw === null) return undefined;
          var parsed = parseNetworkText(raw);
          var inst = this.visibilityInstanceById(instanceId);
          if (inst && Array.isArray(inst.lanNetworks) && sameStringList(inst.lanNetworks, parsed)) {
            return undefined;
          }
          return parsed;
        },
        visibilityInstancePrivateChanged: function (instanceId) {
          invalidateRead(this.visibility, "private:" + instanceId);
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          mapSet(this.visibility.instancePrivateError, instanceId, "");
        },
        visibilityPrivateBody: function (instanceId) {
          var body = { "private": this.visibilityPrivateList(instanceId) };
          if (this.visibilityHttpShareSupported()) {
            body.httpShareScopes = this.visibilityHttpShareList(instanceId);
          }
          var lan = this.visibilityInstanceLanNetworksBody(instanceId);
          if (lan !== undefined) body.lanNetworks = lan;
          var rev = this.visibilityInstanceRevision(instanceId);
          if (rev !== null) body.expectedRevision = rev;
          return body;
        },
        visibilityCancelInstancePrivate: function (instanceId) {
          invalidateRead(this.visibility, "private:" + instanceId);
          mapDelete(this.visibility.instancePrivate, instanceId);
          mapDelete(this.visibility.instanceHttpShare, instanceId);
          var inst = this.visibilityInstanceById(instanceId);
          if (inst && Array.isArray(inst.lanNetworks)) {
            mapSet(this.visibility.instanceLanNetworks, instanceId, inst.lanNetworks.join(", "));
          } else {
            mapDelete(this.visibility.instanceLanNetworks, instanceId);
          }
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          this.visibility.shareManual = { show: false, url: "", label: "" };
        },
        visibilityParseNetworks: function () {
          return parseNetworkText(this.visibility.management.networksText);
        },
        visibilityManagementTarget: function () {
          var scope = this.visibility.management.scope;
          return { scope: scope, networks: scope === "lan" ? this.visibilityParseNetworks() : [] };
        },
        visibilityManagementChanged: function () {
          invalidateRead(this.visibility, "management");
          this.visibility.management.preview = null;
          this.visibility.management.error = "";
          this.visibility.management.certificates = [];
        },
        visibilityCancelManagement: function () {
          invalidateRead(this.visibility, "management");
          var snap = this.visibility.snapshot || {};
          var mgmt = snap.management || {};
          this.visibility.management.scope = mgmt.scope || "local";
          this.visibility.management.networksText = (mgmt.networks || []).join(", ");
          this.visibility.management.preview = null;
          this.visibility.management.error = "";
          // 失联告警与恢复提示是管理面事实，不随取消编辑/关闭弹窗清除；
          // 仅在管理面重新可访问并加载到有效快照后解除。
        },
        visibilityPreviewManagement: function () {
          var self = this;
          var section = this.visibility.management;
          if (section.submitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            section.error = blockMsg;
            this.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          var target = this.visibilityManagementTarget();
          var targetSnapshot = JSON.stringify(target);
          section.error = "";
          var body = { target: target };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          section.preview = null;
          var isCurrent = beginRead(this.visibility, "management");
          return apiFetch(this, "/api/visibility/management/preview", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-management" },
          }).then(function (data) {
            if (!isCurrent()) return;
            var check = validatePreviewResponse(data, "管理范围预览", { requireTarget: true });
            if (!check.ok) {
              section.preview = null;
              section.error = check.error.message;
              markContractError(self, check.error);
              self.visibilityFocusError("management", '[data-section="management"] select');
              return;
            }
            clearContractError(self);
            var preview = Object.assign({ target: target }, check.preview);
            if (isPlainObject(check.preview.target)) preview.target = check.preview.target;
            preview._requestTargetJson = targetSnapshot;
            section.preview = preview;
          }).catch(function (e) {
            if (!isCurrent()) return;
            section.error = writeErrorText(e, "管理范围预览");
            if (e && e.status === 409) { section.preview = null; self.loadVisibility(); }
            self.visibilityFocusError("management", '[data-section="management"] select');
          });
        },
        visibilityApplyManagement: function () {
          var self = this;
          var section = this.visibility.management;
          var preview = section.preview;
          if (!preview || section.submitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            section.error = blockMsg;
            self.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          if (preview.blocked) {
            section.error = "预览已阻塞，不能确认：" + ((preview.blockedReasons || []).join("；") || "请重新预览");
            self.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          if (preview.changed === false) {
            section.error = "预览显示管理范围没有变化，无需确认应用";
            self.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          var target = this.visibilityManagementTarget();
          var previewTarget = preview.target || target;
          var snapshot = preview._requestTargetJson;
          var targetChanged = snapshot !== undefined
            ? JSON.stringify(target) !== snapshot
            : !sameJson(target, previewTarget);
          if (targetChanged) {
            section.preview = null;
            section.error = "表单已变更，请重新预览后再确认";
            self.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          var digest = preview.confirmationDigest || preview.confirmation_digest || preview.previewDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            section.preview = null;
            section.error = "管理范围预览缺少确认摘要，请重新预览";
            self.visibilityFocusError("management", '[data-section="management"] select');
            return Promise.resolve();
          }
          section.error = "";
          section.submitting = true;
          var operationId = preview._operationId || newOperationId("mgmt");
          preview._operationId = operationId;
          var body = {
            target: target,
            previewDigest: digest,
            confirmed: true,
            operationId: operationId,
          };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          return apiFetch(this, "/api/visibility/management/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "管理范围应用");
            section.submitting = false;
            var changed = !(data && data.changed === false);
            var lost = changed && ((data && data.sessionLost) || preview.losesSessionAccess);
            var recovery = (data && data.localRecoveryUrl) || preview.localRecoveryUrl ||
              self.visibilityRecoveryUrl();
            if (data && data.localRecoveryUrl) self.visibility.localRecoveryUrl = data.localRecoveryUrl;
            if (data && typeof data.localRecoveryAvailable === "boolean") {
              self.visibility.localRecoveryAvailable = data.localRecoveryAvailable;
            }
            var gatewayResult = data && data.gateway;
            var certificates = gatewayResult && Array.isArray(gatewayResult.certificates)
              ? gatewayResult.certificates : [];
            section.certificates = certificates.filter(function (item) {
              return isPlainObject(item);
            });
            self.visibilityInvalidateAllPreviews();
            if (lost) {
              markManagementLost(self, "当前远程会话可能已失联；请在本机访问 " + recovery);
              self.toast("管理范围已更新；当前远程会话可能已失联，请使用本机回环恢复通道 " + recovery, "warn");
            } else if (!changed) {
              section.lost = false;
              section.recoveryNotice = "";
              self.toast("管理范围未变化，未修改配置", "success");
              self.visibilityAfterWrite();
            } else {
              section.lost = false;
              section.recoveryNotice = "";
              self.toast("管理范围已更新；本机回环恢复通道始终保留", "success");
              self.visibilityAfterWrite();
            }
          }).catch(function (e) {
            self.visibilityCheckInterruptedWrite(e);
            section.submitting = false;
            if (e && e.contract) {
              markContractError(self, e);
              section.preview = null;
            }
            section.error = writeErrorText(e, "管理范围应用");
            var rollbackUnconfirmed = !!(e && (
              e.code === "management_rollback_unconfirmed" ||
              (typeof e.message === "string" && e.message.indexOf("回滚未完全确认") >= 0)
            ));
            if (rollbackUnconfirmed) {
              section.preview = null;
              markManagementLost(self,
                "管理范围应用失败且回滚未完全确认，可能仍停留在新范围；请立即通过本机回环恢复通道核实：" +
                self.visibilityRecoveryUrl());
              self.loadVisibility();
            } else if (e && e.status === 409) {
              section.preview = null;
              self.loadVisibility();
            }
            self.visibilityFocusError("management", '[data-section="management"] select');
          });
        },
        visibilityCertificates: function () {
          var section = this.visibility && this.visibility.management;
          var list = section && section.certificates;
          return Array.isArray(list) ? list.filter(function (item) {
            return isPlainObject(item);
          }) : [];
        },
        visibilityCertificateText: function () {
          return this.visibilityCertificates().map(function (item) {
            var label = String(item.host || "") + ":" + String(item.port || "");
            var ok = item.ok === true;
            var trust = isPlainObject(item.trust) ? item.trust : {};
            var cert = isPlainObject(item.certificate) ? item.certificate : {};
            var bits = [label + " " + (ok ? "证书已核实" : "证书未核实")];
            if (trust.checked && trust.ok === false) {
              bits.push("信任校验失败" + (trust.reason ? "：" + trust.reason : ""));
            }
            if (cert.sha256) bits.push("SHA256 " + String(cert.sha256).slice(0, 16));
            if (cert.notAfter) bits.push("到期 " + String(cert.notAfter));
            if (!ok && item.reason) bits.push(String(item.reason));
            return bits.join("，");
          }).join("；");
        },
        visibilityDefaultsChanged: function () {
          invalidateRead(this.visibility, "defaults");
          this.visibility.defaults.preview = null;
          this.visibility.defaults.error = "";
        },
        visibilityCancelDefaults: function () {
          invalidateRead(this.visibility, "defaults");
          var snap = this.visibility.snapshot || {};
          this.visibility.defaults["private"] =
            ((snap.applicationDefault && snap.applicationDefault["private"]) || []).slice();
          this.visibility.defaults.preview = null;
          this.visibility.defaults.error = "";
        },
        visibilityPreviewDefaults: function () {
          var self = this;
          var section = this.visibility.defaults;
          if (section.submitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            section.error = blockMsg;
            this.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          section.error = "";
          var defaultsSnapshot = JSON.stringify(section["private"].slice().sort());
          var body = { "private": section["private"].slice() };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          section.preview = null;
          var isCurrent = beginRead(this.visibility, "defaults");
          return apiFetch(this, "/api/visibility/defaults/preview", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-defaults" },
          }).then(function (data) {
            if (!isCurrent()) return;
            var check = validatePreviewResponse(data, "应用默认值预览", { requireTarget: true });
            if (!check.ok) {
              section.preview = null;
              section.error = check.error.message;
              markContractError(self, check.error);
              self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
              return;
            }
            clearContractError(self);
            section.preview = Object.assign({}, check.preview, {
              _requestPrivateJson: defaultsSnapshot,
            });
          }).catch(function (e) {
            if (!isCurrent()) return;
            section.error = writeErrorText(e, "应用默认值预览");
            if (e && e.status === 409) { section.preview = null; self.loadVisibility(); }
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
          });
        },
        visibilityApplyDefaults: function () {
          var self = this;
          var section = this.visibility.defaults;
          var preview = section.preview;
          if (!preview || section.submitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            section.error = blockMsg;
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          if (preview.blocked) {
            section.error = "预览已阻塞，不能确认：" + ((preview.blockedReasons || []).join("；") || "请重新预览");
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          if (preview.changed === false) {
            section.error = "预览显示应用默认值没有变化，无需确认应用";
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          var targetPrivate = preview.target && preview.target["private"]
            ? preview.target["private"] : null;
          var changedDefaults = preview._requestPrivateJson !== undefined
            ? JSON.stringify(section["private"].slice().sort()) !== preview._requestPrivateJson
            : !!(targetPrivate && !sameStringList(section["private"], targetPrivate));
          if (changedDefaults) {
            section.preview = null;
            section.error = "表单已变更，请重新预览后再确认";
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          var digest = preview.confirmationDigest || preview.confirmation_digest || preview.previewDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            section.preview = null;
            section.error = "应用默认值预览缺少确认摘要，请重新预览";
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
            return Promise.resolve();
          }
          section.error = "";
          section.submitting = true;
          var operationId = preview._operationId || newOperationId("defaults");
          preview._operationId = operationId;
          var body = {
            "private": section["private"].slice(),
            previewDigest: digest,
            operationId: operationId,
          };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          return apiFetch(this, "/api/visibility/defaults/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "应用默认值应用");
            section.submitting = false;
            section.preview = null;
            if (data && data.changed === false) {
              self.toast("应用默认私网范围未变化，未修改配置", "success");
            } else {
              self.toast("应用默认私网范围已保存（仅新实例生效，不追溯）", "success");
            }
            self.visibilityAfterWrite();
          }).catch(function (e) {
            self.visibilityCheckInterruptedWrite(e);
            section.submitting = false;
            if (e && e.contract) {
              markContractError(self, e);
              section.preview = null;
            }
            section.error = writeErrorText(e, "应用默认值应用");
            if (e && e.status === 409) { section.preview = null; self.loadVisibility(); }
            self.visibilityFocusError("defaults", '[data-section="defaults"] input[type="checkbox"]');
          });
        },
        visibilityCancelOutlet: function () {
          invalidateRead(this.visibility, "outlet");
          this.visibility.outletPreview = null;
          this.visibility.outletError = "";
          this.visibility.outletConfirmStop = false;
        },
        visibilityPreviewOutlet: function (enabled) {
          var self = this;
          if (this.visibility.outletSubmitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            this.visibility.outletError = blockMsg;
            this.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          this.visibility.outletError = "";
          this.visibility.outletConfirmStop = false;
          var body = { enabled: !!enabled };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          this.visibility.outletPreview = null;
          var isCurrent = beginRead(this.visibility, "outlet");
          return apiFetch(this, "/api/visibility/outlet/preview", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-outlet", enabled: !!enabled },
          }).then(function (data) {
            if (!isCurrent()) return;
            var check = validatePreviewResponse(data, "出口预览", {
              requireTargetEnabled: true,
              requireDependencies: true,
            });
            if (!check.ok) {
              self.visibility.outletPreview = null;
              self.visibility.outletError = check.error.message;
              markContractError(self, check.error);
              self.visibilityFocusError("outlet", '[data-section="outlet"] button');
              return;
            }
            clearContractError(self);
            var preview = check.preview;
            self.visibility.outletPreview = {
              enabled: !!enabled,
              targetEnabled: !!preview.targetEnabled,
              preview: preview,
            };
          }).catch(function (e) {
            if (!isCurrent()) return;
            self.visibility.outletError = writeErrorText(e, "出口预览");
            if (e && e.status === 409) {
              self.visibility.outletPreview = null;
              self.loadVisibility();
            }
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
          });
        },
        visibilityApplyOutlet: function () {
          var self = this;
          var pending = this.visibility.outletPreview;
          if (!pending || !pending.preview || this.visibility.outletSubmitting) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            this.visibility.outletError = blockMsg;
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          var preview = pending.preview;
          if (preview.blocked) {
            this.visibility.outletError = "预览已阻塞，不能确认：" +
              ((preview.blockedReasons || []).join("；") || "请重新预览");
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          if (preview.changed === false) {
            this.visibility.outletError = "预览显示出口没有变化，无需确认应用";
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          var targetEnabled = preview.targetEnabled !== undefined
            ? !!preview.targetEnabled : !!pending.enabled;
          if (!targetEnabled && !this.visibility.outletConfirmStop) {
            this.visibility.outletError = "停用公网出口需要二次确认：请先勾选停用确认项再提交";
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          var digest = preview.confirmationDigest || preview.confirmation_digest || preview.previewDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            this.visibility.outletPreview = null;
            this.visibility.outletError = "出口预览缺少确认摘要，请重新预览";
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
            return Promise.resolve();
          }
          this.visibility.outletError = "";
          this.visibility.outletSubmitting = true;
          var operationId = preview._operationId || newOperationId("outlet");
          preview._operationId = operationId;
          var body = {
            enabled: !!pending.enabled,
            previewDigest: digest,
            confirmed: true,
            operationId: operationId,
          };
          var rev = this.visibilityWorkspaceRevision();
          if (rev !== null) body.expectedRevision = rev;
          return apiFetch(this, "/api/visibility/outlet/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "出口应用");
            self.visibility.outletSubmitting = false;
            self.visibility.outletPreview = null;
            self.visibility.outletConfirmStop = false;
            self.visibilityInvalidatePublicPreviews();
            if (data && data.possiblyPublic) {
              var failed = data.failed && typeof data.failed === "object" ? data.failed : {};
              var failedDetail = Object.keys(failed).map(function (key) {
                return key + "：" + failed[key];
              }).join("；");
              self.visibility.outletError =
                "出口已停用，但部分实例撤回失败，可能仍公开，请重试或刷新状态核实" +
                (failedDetail ? "：" + failedDetail : "");
              self.toast(self.visibility.outletError, "warn");
            } else if (data && data.enabled) {
              self.toast("公网出口已激活（空出口，未公开任何应用）", "success");
            } else {
              self.toast("公网出口已停用并撤回关联实例", "success");
            }
            self.visibilityAfterWrite();
          }).catch(function (e) {
            self.visibilityCheckInterruptedWrite(e);
            self.visibility.outletSubmitting = false;
            var errBody = e && e.body;
            if (e && e.contract) {
              markContractError(self, e);
              self.visibility.outletPreview = null;
            }
            if (errBody && (errBody.possiblyPublic ||
                (errBody.error && errBody.error.code === "outlet_partial_failure"))) {
              self.visibility.outletPreview = null;
              self.visibility.outletConfirmStop = false;
              self.visibilityInvalidatePublicPreviews();
              var failedMap = errBody.failed && typeof errBody.failed === "object" ? errBody.failed : {};
              var failedText = Object.keys(failedMap).map(function (key) {
                return key + "：" + failedMap[key];
              }).join("；");
              var detail = [errBody.note || (e && e.message) || "部分实例撤回失败", failedText]
                .filter(function (item) { return !!item; }).join("；");
              self.visibility.outletError =
                "出口已停用，但部分实例撤回失败，可能仍公开：" + detail + "（请刷新状态并重试）";
              self.toast(self.visibility.outletError, "warn");
              self.visibilityAfterWrite();
            } else {
              self.visibility.outletError = writeErrorText(e, "出口应用");
              if (e && e.status === 409) {
                self.visibility.outletPreview = null;
                self.loadVisibility();
              }
            }
            self.visibilityFocusError("outlet", '[data-section="outlet"] button');
          });
        },
        visibilityInstanceBody: function (instanceId, includeConfirm) {
          var mode = mapGet(this.visibility.instanceMode, instanceId) || "";
          var body = {};
          if (mode) {
            body.mode = mode;
            body.listenHost = String(mapGet(this.visibility.instanceHost, instanceId) || "").trim();
            body.listenPort = Number(mapGet(this.visibility.instancePort, instanceId) || 0);
            var family = mapGet(this.visibility.instanceAddressFamily, instanceId);
            if (family) body.addressFamily = family;
          }
          if (includeConfirm) body.confirmed = true;
          return body;
        },
        visibilityValidatePublicPayload: function (instanceId) {
          var mode = mapGet(this.visibility.instanceMode, instanceId) || "";
          if (!mode) {
            mapSet(this.visibility.instanceError, instanceId,
              "公网发布必须显式选择直连（direct）或仅回环（loopback）方式");
            this.visibilityFocusError("instance-public:" + instanceId, '[data-instance-section="public"] select');
            return false;
          }
          var host = String(mapGet(this.visibility.instanceHost, instanceId) || "").trim();
          if (!host) {
            mapSet(this.visibility.instanceError, instanceId,
              "请填写公网监听地址（loopback 使用回环地址，direct 使用明确非回环地址）");
            this.visibilityFocusError("instance-public:" + instanceId, '[data-instance-section="public"] input');
            return false;
          }
          var port = Number(mapGet(this.visibility.instancePort, instanceId) || 0);
          if (!isFinite(port) || Math.floor(port) !== port || port < 1 || port > 65535) {
            mapSet(this.visibility.instanceError, instanceId, "公网监听端口必须是 1–65535 的整数");
            this.visibilityFocusError("instance-public:" + instanceId, '[data-instance-section="public"] input[type="number"]');
            return false;
          }
          return true;
        },
        visibilityInvalidateInstancePublic: function (instanceId) {
          invalidateRead(this.visibility, "public:" + instanceId);
          invalidateRead(this.visibility, "preflight:" + instanceId);
          mapSet(this.visibility.instancePreview, instanceId, null);
          mapSet(this.visibility.preflight, instanceId, null);
          mapSet(this.visibility.instanceError, instanceId, "");
        },
        visibilityCancelInstancePublic: function (instanceId) {
          invalidateRead(this.visibility, "public:" + instanceId);
          invalidateRead(this.visibility, "preflight:" + instanceId);
          mapSet(this.visibility.instancePreview, instanceId, null);
          mapSet(this.visibility.preflight, instanceId, null);
          mapSet(this.visibility.instanceError, instanceId, "");
          var inst = this.visibilityInstanceById(instanceId);
          var binding = inst && inst.authorized && inst.authorized.public;
          if (isPlainObject(binding)) {
            var mode = binding.mode === "loopback" || binding.mode === "direct" ? binding.mode : "";
            mapSet(this.visibility.instanceMode, instanceId, mode);
            mapSet(this.visibility.instanceHost, instanceId, binding.listenHost || "");
            mapSet(this.visibility.instancePort, instanceId,
              binding.listenPort === undefined || binding.listenPort === null ? "" : binding.listenPort);
            mapSet(this.visibility.instanceAddressFamily, instanceId, binding.addressFamily || "");
          } else {
            mapSet(this.visibility.instanceMode, instanceId, "");
            mapSet(this.visibility.instanceHost, instanceId, "");
            mapSet(this.visibility.instancePort, instanceId, "");
            mapSet(this.visibility.instanceAddressFamily, instanceId, "");
          }
        },
        visibilityPreviewInstancePrivate: function (instanceId) {
          var self = this;
          if (mapGet(this.visibility.instancePrivateSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instancePrivateError, instanceId, blockMsg);
            this.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
            return Promise.resolve();
          }
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          var body = this.visibilityPrivateBody(instanceId);
          var requestSnapshot = JSON.stringify({
            "private": body["private"],
            httpShareScopes: body.httpShareScopes === undefined ? null : body.httpShareScopes,
            lanNetworks: body.lanNetworks,
          });
          var sessionSeq = this.visibility.dialogSeq || 0;
          var instAtStart = this.visibilityInstanceById(instanceId);
          var identityAtStart = instAtStart && instAtStart.instanceIdentity || null;
          mapSet(this.visibility.instancePrivatePreview, instanceId, null);
          var isCurrent = beginRead(this.visibility, "private:" + instanceId);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/preview", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-private", instanceId: instanceId },
          }).then(function (data) {
            if (!isCurrent()) return;
            if ((self.visibility.dialogSeq || 0) !== sessionSeq) return;
            if (identityAtStart) {
              var currentInst = self.visibilityInstanceById(instanceId);
              if (!currentInst || currentInst.instanceIdentity !== identityAtStart) return;
            }
            var check = validatePreviewResponse(data, "实例私网预览", { requireArrays: true });
            if (!check.ok) {
              mapSet(self.visibility.instancePrivatePreview, instanceId, null);
              mapSet(self.visibility.instancePrivateError, instanceId, check.error.message);
              markContractError(self, check.error);
              self.visibilityFocusError(
                "instance-private:" + instanceId,
                '[data-instance-section="private"] input[type="checkbox"]'
              );
              return;
            }
            clearContractError(self);
            mapSet(self.visibility.instancePrivatePreview, instanceId, Object.assign({}, check.preview, {
              _requestBodyJson: requestSnapshot,
              _sessionSeq: sessionSeq,
              _instanceIdentity: identityAtStart,
            }));
          }).catch(function (e) {
            if (!isCurrent()) return;
            if ((self.visibility.dialogSeq || 0) !== sessionSeq) return;
            mapSet(self.visibility.instancePrivateError, instanceId, writeErrorText(e, "实例私网预览"));
            if (e && e.status === 409) {
              mapSet(self.visibility.instancePrivatePreview, instanceId, null);
              self.loadVisibility();
            }
            self.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
          });
        },
        visibilityApplyInstancePrivate: function (instanceId, copyScope) {
          var self = this;
          var preview = mapGet(this.visibility.instancePrivatePreview, instanceId);
          if (!preview || mapGet(this.visibility.instancePrivateSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instancePrivateError, instanceId, blockMsg);
            self.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
            return Promise.resolve();
          }
          if (preview.blocked) {
            mapSet(this.visibility.instancePrivateError, instanceId,
              "预览已阻塞，不能确认：" +
              ((preview.blocked_reasons || preview.blockedReasons || []).join("；") || "请重新预览"));
            self.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
            return Promise.resolve();
          }
          if (preview.changed === false) {
            mapSet(this.visibility.instancePrivateError, instanceId,
              "预览显示私网范围没有变化，无需确认应用");
            self.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
            return Promise.resolve();
          }
          var body = this.visibilityPrivateBody(instanceId);
          var targetPrivate = preview.target_policy && preview.target_policy["private"];
          var targetHttpShare = preview.target_http_share_scopes !== undefined
            ? preview.target_http_share_scopes
            : (preview.target_policy && preview.target_policy.httpShareScopes);
          var currentPrivateSnapshot = JSON.stringify({
            "private": body["private"],
            httpShareScopes: body.httpShareScopes === undefined ? null : body.httpShareScopes,
            lanNetworks: body.lanNetworks,
          });
          var privateChanged = preview._requestBodyJson !== undefined
            ? currentPrivateSnapshot !== preview._requestBodyJson
            : !!(targetPrivate && !sameStringList(body["private"], targetPrivate)) ||
              !!(Array.isArray(targetHttpShare) && body.httpShareScopes !== undefined &&
                !sameStringList(body.httpShareScopes, targetHttpShare));
          if (privateChanged) {
            mapSet(this.visibility.instancePrivatePreview, instanceId, null);
            mapSet(this.visibility.instancePrivateError, instanceId, "表单已变更，请重新预览后再确认");
            this.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
            return Promise.resolve();
          }
          var digest = preview.confirmation_digest || preview.confirmationDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            mapSet(this.visibility.instancePrivatePreview, instanceId, null);
            mapSet(this.visibility.instancePrivateError, instanceId, "私网预览缺少确认摘要，请重新预览");
            return Promise.resolve();
          }
          var sessionSeq = preview._sessionSeq !== undefined
            ? preview._sessionSeq : (this.visibility.dialogSeq || 0);
          var activeSession = (this.visibility.dialogSeq || 0) === sessionSeq;
          body.previewDigest = digest;
          body.confirmed = true;
          body.operationId = preview._operationId || newOperationId("priv");
          preview._operationId = body.operationId;
          mapSet(this.visibility.instancePrivateError, instanceId, "");
          mapSet(this.visibility.instancePrivateSubmitting, instanceId, true);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "实例私网更新");
            mapSet(self.visibility.instancePrivateSubmitting, instanceId, false);
            mapSet(self.visibility.instancePrivatePreview, instanceId, null);
            if (activeSession && (self.visibility.dialogSeq || 0) === sessionSeq) {
              mapDelete(self.visibility.instancePrivate, instanceId);
              mapDelete(self.visibility.instanceHttpShare, instanceId);
              mapDelete(self.visibility.instanceLanNetworks, instanceId);
              self.visibility.shareManual = { show: false, url: "", label: "" };
            }
            if (data && data.changed === false) {
              self.toast("实例 " + instanceId + " 私网范围未变化，未修改授权", "success");
            } else {
              self.toast("实例 " + instanceId + " 私网范围已更新（含 HTTP 分享）；地址切换未改授权", "success");
            }
            self.visibilityInvalidateInstanceDerived(instanceId);
            if (copyScope) {
              return Promise.resolve(self.visibilityAfterWrite()).then(function () {
                self.visibilityCopyShareUrl(instanceId, copyScope);
              });
            }
            self.visibilityAfterWrite();
          }).catch(function (e) {
            self.visibilityCheckInterruptedWrite(e);
            mapSet(self.visibility.instancePrivateSubmitting, instanceId, false);
            if (e && e.contract) {
              markContractError(self, e);
              mapSet(self.visibility.instancePrivatePreview, instanceId, null);
            }
            mapSet(self.visibility.instancePrivateError, instanceId, writeErrorText(e, "实例私网更新"));
            if (e && e.status === 409) {
              mapSet(self.visibility.instancePrivatePreview, instanceId, null);
              self.loadVisibility();
            }
            self.visibilityFocusError(
              "instance-private:" + instanceId,
              '[data-instance-section="private"] input[type="checkbox"]'
            );
          });
        },
        visibilityPreflight: function (instanceId) {
          var self = this;
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instanceError, instanceId, blockMsg);
            this.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          var mode = mapGet(this.visibility.instanceMode, instanceId) || "";
          if (!mode) {
            mapSet(this.visibility.instanceError, instanceId,
              "公开前自检必须先选择直连（direct）或仅回环（loopback）方式");
            this.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          mapSet(this.visibility.instanceError, instanceId, "");
          mapSet(this.visibility.preflight, instanceId, null);
          var isCurrent = beginRead(this.visibility, "preflight:" + instanceId);
          return apiFetch(this, "/api/visibility/preflight", {
            method: "POST",
            body: JSON.stringify({ instanceId: instanceId, mode: mode, protocol: "http" }),
          }).then(function (data) {
            if (!isCurrent()) return;
            validateOkResponse(data, "公开前自检");
            if (!Array.isArray(data.checks)) {
              throw responseContractError("公开前自检", "缺少 checks 列表");
            }
            mapSet(self.visibility.preflight, instanceId, data);
          }).catch(function (e) {
            if (!isCurrent()) return;
            if (e && e.contract) {
              markContractError(self, e);
              mapSet(self.visibility.preflight, instanceId, null);
            }
            mapSet(self.visibility.instanceError, instanceId, writeErrorText(e, "公开前自检"));
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
          });
        },
        visibilityPreviewInstance: function (instanceId) {
          var self = this;
          if (mapGet(this.visibility.instancePublicSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instanceError, instanceId, blockMsg);
            this.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          mapSet(this.visibility.instanceError, instanceId, "");
          var mode = mapGet(this.visibility.instanceMode, instanceId) || "";
          if (!mode) {
            mapSet(this.visibility.instanceError, instanceId,
              "公网发布必须显式选择直连（direct）或仅回环（loopback）方式");
            this.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          if (!this.visibilityValidatePublicPayload(instanceId)) return Promise.resolve();
          var body = this.visibilityInstanceBody(instanceId, false);
          var publicSnapshot = JSON.stringify({
            mode: body.mode,
            listenHost: body.listenHost,
            listenPort: body.listenPort,
            addressFamily: body.addressFamily,
          });
          var rev = this.visibilityInstanceRevision(instanceId);
          if (rev !== null) body.expectedRevision = rev;
          mapSet(this.visibility.instancePreview, instanceId, null);
          var isCurrent = beginRead(this.visibility, "public:" + instanceId);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/preview", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-public", instanceId: instanceId },
          }).then(function (data) {
            if (!isCurrent()) return;
            var check = validatePreviewResponse(data, "公网发布预览", { requireMode: true });
            if (!check.ok) {
              mapSet(self.visibility.instancePreview, instanceId, null);
              mapSet(self.visibility.instanceError, instanceId, check.error.message);
              markContractError(self, check.error);
              self.visibilityFocusError(
                "instance-public:" + instanceId,
                '[data-instance-section="public"] select'
              );
              return;
            }
            clearContractError(self);
            mapSet(self.visibility.instancePreview, instanceId, Object.assign({}, check.preview, {
              _requestBodyJson: publicSnapshot,
            }));
          }).catch(function (e) {
            if (!isCurrent()) return;
            mapSet(self.visibility.instanceError, instanceId, writeErrorText(e, "公网发布预览"));
            if (e && e.status === 409) {
              mapSet(self.visibility.instancePreview, instanceId, null);
              self.loadVisibility();
            }
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
          });
        },
        visibilityApplyInstance: function (instanceId) {
          var self = this;
          var preview = mapGet(this.visibility.instancePreview, instanceId);
          if (!preview || mapGet(this.visibility.instancePublicSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instanceError, instanceId, blockMsg);
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          if (preview.blocked) {
            mapSet(this.visibility.instanceError, instanceId,
              "预览已阻塞，不能确认：" +
              ((preview.blocked_reasons || preview.blockedReasons || []).join("；") || "请重新预览"));
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          if (preview.changed === false) {
            mapSet(this.visibility.instanceError, instanceId,
              "预览显示公网绑定没有变化，无需确认应用");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          var body = this.visibilityInstanceBody(instanceId, true);
          if (!body.mode) {
            mapSet(this.visibility.instanceError, instanceId, "旧预览缺少接入方式，请重新预览");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          var currentPublicSnapshot = JSON.stringify({
            mode: body.mode,
            listenHost: body.listenHost,
            listenPort: body.listenPort,
            addressFamily: body.addressFamily,
          });
          var publicChanged = preview._requestBodyJson !== undefined
            ? currentPublicSnapshot !== preview._requestBodyJson
            : !!(
              (preview.mode && body.mode !== preview.mode) ||
              (preview.listen_host && body.listenHost !== preview.listen_host) ||
              (preview.listen_port && body.listenPort !== preview.listen_port) ||
              (preview.address_family && body.addressFamily && body.addressFamily !== preview.address_family)
            );
          if (publicChanged) {
            mapSet(this.visibility.instancePreview, instanceId, null);
            mapSet(this.visibility.instanceError, instanceId, "表单已变更，请重新预览后再确认");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          var digest = preview.confirmation_digest || preview.confirmationDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            mapSet(this.visibility.instancePreview, instanceId, null);
            mapSet(this.visibility.instanceError, instanceId, "公网预览缺少确认摘要，请重新预览");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
            return Promise.resolve();
          }
          body.previewDigest = digest;
          body.operationId = preview._operationId || newOperationId("pub");
          preview._operationId = body.operationId;
          var rev = this.visibilityInstanceRevision(instanceId);
          if (rev !== null && body.expectedRevision === undefined) body.expectedRevision = rev;
          mapSet(this.visibility.instanceError, instanceId, "");
          mapSet(this.visibility.instancePublicSubmitting, instanceId, true);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/apply", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "公网发布应用");
            mapSet(self.visibility.instancePublicSubmitting, instanceId, false);
            var guide = (data && data.loopback_guide) || preview.loopback_guide;
            if (guide && guide.origin) {
              mapSet(self.visibility.instanceAppliedLoopback, instanceId, guide.origin);
            }
            mapSet(self.visibility.instancePreview, instanceId, null);
            mapSet(self.visibility.preflight, instanceId, null);
            if (data && data.changed === false) {
              self.toast("实例 " + instanceId + " 公网绑定未变化，未修改授权", "success");
            } else {
              self.toast("实例 " + instanceId + " 可见范围已更新并核实", "success");
            }
            self.visibilityInvalidatePublicPreviews();
            self.visibilityAfterWrite();
          }).catch(function (e) {
            self.visibilityCheckInterruptedWrite(e);
            mapSet(self.visibility.instancePublicSubmitting, instanceId, false);
            if (e && e.contract) {
              markContractError(self, e);
              mapSet(self.visibility.instancePreview, instanceId, null);
            }
            mapSet(self.visibility.instanceError, instanceId, writeErrorText(e, "公网发布应用"));
            if (e && e.status === 409) {
              mapSet(self.visibility.instancePreview, instanceId, null);
              self.loadVisibility();
            }
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] select'
            );
          });
        },
        visibilityLoopbackOrigin: function (instanceId) {
          var applied = mapGet(this.visibility.instanceAppliedLoopback, instanceId);
          if (applied) return applied;
          var preview = mapGet(this.visibility.instancePreview, instanceId);
          if (preview && preview.loopback_guide && preview.loopback_guide.origin) {
            return preview.loopback_guide.origin;
          }
          var inst = this.visibilityInstanceById(instanceId);
          var binding = inst && inst.authorized && inst.authorized.public;
          if (binding && binding.mode === "loopback" && binding.listenHost && binding.listenPort) {
            var host = String(binding.listenHost);
            if (host.indexOf(":") >= 0 && host.charAt(0) !== "[") host = "[" + host + "]";
            return "http://" + host + ":" + binding.listenPort;
          }
          return "";
        },
        visibilityCopyLoopback: function (instanceId) {
          var self = this;
          var origin = this.visibilityLoopbackOrigin(instanceId);
          if (!origin) return;
          var nav = (typeof navigator !== "undefined" && navigator) || null;
          if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
            nav.clipboard.writeText(origin).then(function () {
              self.toast("已复制回环回源地址（不是互联网链接）", "success");
            }).catch(function () {
              self.toast("复制失败，请手动选择：" + origin, "error");
            });
          } else {
            self.toast("回环回源地址：" + origin, "success");
          }
        },
        visibilityCopyRawText: function (text, successMessage, label) {
          var self = this;
          var value = String(text || "");
          if (!value) return;
          var nav = (typeof navigator !== "undefined" && navigator) || null;
          var showManual = function () {
            self.visibility.shareManual = {
              show: true,
              url: value,
              label: label || "链接",
            };
            self.toast("复制失败，请手动选择复制：" + value, "error");
            return false;
          };
          if (nav && nav.clipboard && typeof nav.clipboard.writeText === "function") {
            try {
              return Promise.resolve(nav.clipboard.writeText(value)).then(function () {
                self.visibility.shareManual = { show: false, url: "", label: "" };
                self.toast(successMessage || "已复制", "success");
                return true;
              }).catch(showManual);
            } catch (_) {
              return Promise.resolve(showManual());
            }
          }
          return Promise.resolve(showManual());
        },
        visibilityCopyShareUrl: function (instanceId, scope) {
          var v = this.visibility || {};
          if (!v.snapshot || v.stale || v.apiVersionError || v.apiContractError || v.refreshingDrafts) {
            this.toast("HTTP 分享链接待核实，暂不可复制", "error");
            return;
          }
          var inst = this.visibilityInstanceById(instanceId);
          var info = LWA.httpShareInfo(inst, scope);
          if (!inst || !info.verified || !info.url) {
            mapSet(this.visibility.instancePrivateError, instanceId,
              "HTTP 分享链接尚未核实，暂不可复制");
            this.toast("HTTP 分享链接尚未核实，不可复制", "error");
            return;
          }
          return this.visibilityCopyRawText(
            info.url,
            "已复制 " + info.label + " 分享链接（明文）",
            info.label + " 明文分享"
          );
        },
        visibilityCopyDetailUrl: function (url, label) {
          var value = String(url || "");
          if (!/^https?:\/\//i.test(value)) return;
          return this.visibilityCopyRawText(value, "已复制" + (label || "访问地址"), label || "访问地址");
        },
        visibilityOpenCloseShare: function (instanceId, scope, opener) {
          if (this.visibilityWritePending()) return;
          this.openVisibilityDialog("private", instanceId, opener);
          if (
            this.visibilityDialog &&
            this.visibilityDialog.kind === "private" &&
            this.visibilityDialog.id === instanceId
          ) {
            return this.visibilityCloseShareDraft(instanceId, scope);
          }
          return Promise.resolve();
        },
        visibilityOpenShareRisk: function (instanceId, scope) {
          if (this.visibilityWritePending()) return;
          var self = this;
          var opener = { op: "network-private", id: instanceId };
          if (this.visibilityDialog) {
            var prev = this.visibilityDialog;
            this.clearVisibilityDialogDrafts(prev);
            this.visibilityDialog = null;
          }
          this.$nextTick(function () {
            if (self.visibilityDialog) return;
            self.openVisibilityDialog("private", instanceId, opener);
            if (
              scope &&
              self.visibilityDialog &&
              self.visibilityDialog.kind === "private" &&
              self.visibilityDialog.id === instanceId
            ) {
              self.visibilityCloseShareDraft(instanceId, scope);
            }
          });
        },
        visibilityLoadDiagnostics: function () {
          var self = this;
          var d = this.visibility.diagnostics;
          if (d.loading) return Promise.resolve();
          d.loading = true;
          d.error = "";
          var errors = [];
          var capTask = apiFetch(this, "/api/port-pool?probe=1").then(function (data) {
            d.capacity = (data && data.portPool) || data || null;
          }).catch(function (e) {
            d.capacity = null;
            errors.push("端口容量加载失败：" + ((e && e.message) || "未知错误"));
          });
          var migTask = apiFetch(this, "/api/visibility/port-migration").then(function (data) {
            d.migration = data || null;
          }).catch(function (e) {
            d.migration = null;
            errors.push("迁移预览加载失败：" + ((e && e.message) || "未知错误"));
          });
          return Promise.all([capTask, migTask]).then(function () {
            d.loading = false;
            d.error = errors.join("；");
          });
        },
        visibilityCancelRevoke: function (instanceId) {
          invalidateRead(this.visibility, "revoke:" + instanceId);
          mapSet(this.visibility.revokePreview, instanceId, null);
          mapSet(this.visibility.instanceError, instanceId, "");
        },
        visibilityPreviewRevoke: function (instanceId) {
          var self = this;
          if (mapGet(this.visibility.instanceRevokeSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instanceError, instanceId, blockMsg);
            this.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return Promise.resolve();
          }
          mapSet(this.visibility.instanceError, instanceId, "");
          var body = { preview: true };
          var rev = this.visibilityInstanceRevision(instanceId);
          if (rev !== null) body.expectedRevision = rev;
          mapSet(this.visibility.revokePreview, instanceId, null);
          var isCurrent = beginRead(this.visibility, "revoke:" + instanceId);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/revoke", {
            method: "POST",
            body: JSON.stringify(body),
            _tokenResumeAction: { type: "preview-revoke", instanceId: instanceId },
          }).then(function (data) {
            if (!isCurrent()) return;
            var check = validatePreviewResponse(data, "撤回预览");
            if (!check.ok) {
              mapSet(self.visibility.revokePreview, instanceId, null);
              mapSet(self.visibility.instanceError, instanceId, check.error.message);
              markContractError(self, check.error);
              self.visibilityFocusError(
                "instance-public:" + instanceId,
                '[data-instance-section="public"] button'
              );
              return;
            }
            clearContractError(self);
            mapSet(self.visibility.revokePreview, instanceId, check.preview);
          }).catch(function (e) {
            if (!isCurrent()) return;
            mapSet(self.visibility.instanceError, instanceId, writeErrorText(e, "撤回预览"));
            if (e && e.status === 409) {
              mapSet(self.visibility.revokePreview, instanceId, null);
              self.loadVisibility();
            }
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
          });
        },
        visibilityApplyRevoke: function (instanceId) {
          var self = this;
          var preview = mapGet(this.visibility.revokePreview, instanceId);
          if (!preview || mapGet(this.visibility.instanceRevokeSubmitting, instanceId)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            mapSet(this.visibility.instanceError, instanceId, blockMsg);
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return Promise.resolve();
          }
          if (preview.blocked) {
            mapSet(this.visibility.instanceError, instanceId,
              "预览已阻塞，不能确认：" +
              ((preview.blocked_reasons || preview.blockedReasons || []).join("；") || "请重新预览"));
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return Promise.resolve();
          }
          if (preview.changed === false) {
            mapSet(this.visibility.instanceError, instanceId,
              "该实例当前没有可撤回的公网授权（预览显示无变更）");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return Promise.resolve();
          }
          var digest = preview.confirmation_digest || preview.confirmationDigest;
          if (typeof digest !== "string" || !digest.trim()) {
            mapSet(this.visibility.revokePreview, instanceId, null);
            mapSet(this.visibility.instanceError, instanceId, "撤回预览缺少确认摘要，请重新预览");
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return Promise.resolve();
          }
          mapSet(this.visibility.instanceError, instanceId, "");
          mapSet(this.visibility.instanceRevokeSubmitting, instanceId, true);
          var body = {
            previewDigest: digest,
            confirmed: true,
            operationId: preview._operationId || newOperationId("revoke"),
          };
          preview._operationId = body.operationId;
          var rev = this.visibilityInstanceRevision(instanceId);
          if (rev !== null) body.expectedRevision = rev;
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/revoke", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "撤回公网");
            mapSet(self.visibility.instanceRevokeSubmitting, instanceId, false);
            mapSet(self.visibility.revokePreview, instanceId, null);
            var changed = !(data && data.changed === false);
            var note = data && data.note ? String(data.note) : "";
            if (!changed) {
              self.toast(
                "实例 " + instanceId + " 当前未公开公网，未修改授权" + (note ? "：" + note : ""),
                "info"
              );
            } else {
              self.toast(
                "实例 " + instanceId + " 公网授权已撤回；私网授权保留" +
                  (note ? "（" + note + "）" : ""),
                "success"
              );
            }
            self.visibilityInvalidatePublicPreviews();
            return self.visibilityAfterWrite();
          }).catch(function (e) {
            var serverFailure = !!(e && e.status >= 500);
            var check = serverFailure ? null : self.visibilityCheckInterruptedWrite(e);
            mapSet(self.visibility.instanceRevokeSubmitting, instanceId, false);
            if (e && e.contract) {
              markContractError(self, e);
              mapSet(self.visibility.revokePreview, instanceId, null);
            }
            var message = writeErrorText(e, "撤回公网");
            if (serverFailure) {
              // 服务端已明确返回失败（如网关应用失败）：旧预览可能已失效，
              // 必须清掉让用户重新预览，同时保留服务端真实错误原因。
              mapSet(self.visibility.revokePreview, instanceId, null);
            }
            if (check) {
              message = message + "；请求结果尚未核实，正在刷新确认。若授权未变化，可重试原确认。";
              check.then(function () {
                if (self.visibility.stale || mapGet(self.visibility.instanceError, instanceId) !== message) return;
                var inst = self.visibilityInstanceById(instanceId);
                if (inst && inst.authorized && !inst.authorized.public && !inst.possiblyPublic) {
                  mapDelete(self.visibility.instanceError, instanceId);
                  self.toast("已重新核实，实例 " + instanceId + " 当前无公网授权", "info");
                } else if (!mapGet(self.visibility.revokePreview, instanceId)) {
                  mapSet(self.visibility.instanceError, instanceId, "已刷新状态，请核对当前入口和残留风险。");
                } else {
                  mapSet(self.visibility.instanceError, instanceId, "撤回结果未知，当前授权未变化，可重试同一确认。");
                }
              });
            }
            mapSet(self.visibility.instanceError, instanceId, message);
            if (serverFailure) self.loadVisibility();
            if (e && e.status === 409) {
              mapSet(self.visibility.revokePreview, instanceId, null);
              // 409 冲突/状态已变化：重载快照，旧预览摘要已失效。
              self.loadVisibility();
              if (typeof self.refresh === "function") self.refresh({ skipVisibility: true });
            }
            self.visibilityFocusError(
              "instance-public:" + instanceId,
              '[data-instance-section="public"] button'
            );
            return check;
          });
        },
        visibilityCheckInterruptedWrite: function (error) {
          if (error && (error.contract || (error.status && error.status < 500))) return;
          return this.refresh({ poll: true, verifyWrite: true });
        },
        visibilityAfterWrite: function () {
          return Promise.all([this.loadVisibility(), this.refresh({ skipVisibility: true })]);
        },
        visibilityReloadAll: function () {
          if (typeof this.refresh === "function") return this.refresh();
          if (typeof this.loadVisibility === "function") return this.loadVisibility();
          return Promise.resolve();
        },
        visibilitySupportFail: function (message, focusFallback) {
          this.visibility.support.error = message;
          this.visibilityFocusError("support", focusFallback || '[data-section="support"]');
        },
        visibilityRefreshSupportFailure: function (error, message) {
          if (error && error.contract) return;
          if (error && error.status && error.status !== 409 && error.status < 500) return;
          var self = this;
          var reload = typeof this.visibilityAfterWrite === "function"
            ? this.visibilityAfterWrite()
            : (typeof this.loadVisibility === "function" ? this.loadVisibility() : Promise.resolve());
          return reload.then(function () {
            if (!self.visibility.support.error) self.visibility.support.error = message;
          });
        },
        visibilityToggleReleaseConfirmed: function (key, checked) {
          mapSet(this.visibility.support.releaseConfirmed, key, !!checked);
        },
        visibilitySupportReleaseChecked: function (key) {
          return !!mapGet(this.visibility.support.releaseConfirmed, key);
        },
        visibilitySupportReviewBusy: function (instanceId) {
          return !!mapGet(this.visibility.support.submitting, "review:" + instanceId);
        },
        visibilitySupportRecoverBusy: function () {
          return !!mapGet(this.visibility.support.submitting, "recover");
        },
        visibilitySupportReleaseBusy: function (key) {
          return !!mapGet(this.visibility.support.submitting, "release:" + key);
        },
        visibilityCompleteReview: function (instanceId) {
          var self = this;
          if (!instanceId) return Promise.resolve();
          var support = this.visibility.support;
          var submittingKey = "review:" + instanceId;
          if (mapGet(support.submitting, submittingKey)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            this.visibilitySupportFail(blockMsg);
            return Promise.resolve();
          }
          var operator = String(support.operator || "").trim();
          if (!operator) {
            this.visibilitySupportFail("完成实例复核必须填写复核人（操作人）");
            return Promise.resolve();
          }
          var note = String(support.reason || "").trim();
          support.error = "";
          mapSet(support.submitting, submittingKey, true);
          return apiFetch(this, "/api/visibility/instances/" + encodeURIComponent(instanceId) + "/complete-review", {
            method: "POST",
            body: JSON.stringify({ reviewedBy: operator, note: note }),
          }).then(function (data) {
            validateOkResponse(data, "完成实例复核");
            mapSet(support.submitting, submittingKey, false);
            self.toast("已记录实例 " + instanceId + " 复核；公网发布阻塞已解除", "success");
            return self.visibilityReloadAll();
          }).catch(function (e) {
            mapSet(support.submitting, submittingKey, false);
            if (e && e.contract) markContractError(self, e);
            var message = writeErrorText(e, "完成实例复核");
            self.visibilitySupportFail(message);
            self.visibilityRefreshSupportFailure(e, message);
          });
        },
        visibilityRecoverBlocked: function () {
          var self = this;
          var support = this.visibility.support;
          if (mapGet(support.submitting, "recover")) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            this.visibilitySupportFail(blockMsg);
            return Promise.resolve();
          }
          if (!this.visibilityHasBlockReuse()) {
            this.visibilitySupportFail("当前没有受阻塞网关或 recovery_required 身份，无需执行受保护恢复");
            return Promise.resolve();
          }
          if (!support.recoverConfirmed) {
            this.visibilitySupportFail("受保护恢复前必须先勾选确认已核实旧监听与路由状态");
            return Promise.resolve();
          }
          var operator = String(support.operator || "").trim();
          if (!operator) {
            this.visibilitySupportFail("受保护恢复必须填写确认人（操作人）");
            return Promise.resolve();
          }
          var reason = String(support.reason || "").trim();
          if (!reason) {
            this.visibilitySupportFail("受保护恢复必须填写原因/备注");
            return Promise.resolve();
          }
          support.error = "";
          mapSet(support.submitting, "recover", true);
          return apiFetch(this, "/api/visibility/recover", {
            method: "POST",
            body: JSON.stringify({
              confirmed: true,
              confirmedBy: operator,
              reason: reason,
            }),
          }).then(function (data) {
            validateOkResponse(data, "受保护恢复");
            mapSet(support.submitting, "recover", false);
            support.recoverConfirmed = false;
            self.toast("已完成受阻塞网关的受保护恢复，正在刷新状态", "success");
            return self.visibilityReloadAll();
          }).catch(function (e) {
            mapSet(support.submitting, "recover", false);
            if (e && e.contract) markContractError(self, e);
            var message = writeErrorText(e, "受保护恢复");
            self.visibilitySupportFail(message);
            self.visibilityRefreshSupportFailure(e, message);
          });
        },
        visibilityReleaseReservation: function (row) {
          var self = this;
          if (!isPlainObject(row)) return Promise.resolve();
          var key = row.key || this.visibilityReservationKey(row);
          var support = this.visibility.support;
          var submittingKey = "release:" + key;
          if (mapGet(support.submitting, submittingKey)) return Promise.resolve();
          var blockMsg = this.visibilityBlockMessage();
          if (blockMsg) {
            this.visibilitySupportFail(blockMsg);
            return Promise.resolve();
          }
          var isAliasOnly = !!(row.alias && !Number(row.port || 0));
          if (!mapGet(support.releaseConfirmed, key)) {
            this.visibilitySupportFail(
              isAliasOnly
                ? "释放旧别名保留前必须先勾选确认旧别名不再需要保留"
                : "释放保留资源前必须先勾选确认已核实监听关闭、无活动连接且外部映射已移除"
            );
            return Promise.resolve();
          }
          var operator = String(support.operator || "").trim();
          var reason = String(support.reason || "").trim();
          if (isAliasOnly) {
            // 旧别名不占用监听端口：未填写顶部审计字段时自动补默认值，支持勾选后一键释放。
            if (!operator) operator = "manager-ui";
            if (!reason) reason = "管理页确认释放旧别名保留";
          } else {
            if (!operator) {
              this.visibilitySupportFail("释放保留资源必须填写确认人（操作人）");
              return Promise.resolve();
            }
            if (!reason) {
              this.visibilitySupportFail("释放保留资源必须填写原因/备注");
              return Promise.resolve();
            }
          }
          support.error = "";
          var body = {
            port: Number(row.port || 0),
            addressFamily: row.addressFamily || "ipv4",
            listenHost: row.listenHost || "",
            confirmed: true,
            confirmedBy: operator,
            reason: reason,
            evidence: {
              activeConnections: 0,
              backendClear: true,
              externalMapping: "confirmed_removed",
            },
          };
          if (row.alias) body.alias = row.alias;
          mapSet(support.submitting, submittingKey, true);
          return apiFetch(this, "/api/visibility/reservations/release", {
            method: "POST",
            body: JSON.stringify(body),
          }).then(function (data) {
            validateOkResponse(data, "释放保留资源");
            mapSet(support.submitting, submittingKey, false);
            mapSet(support.releaseConfirmed, key, false);
            self.toast("保留资源已释放并记录确认人", "success");
            return self.visibilityReloadAll();
          }).catch(function (e) {
            mapSet(support.submitting, submittingKey, false);
            if (e && e.contract) markContractError(self, e);
            var message = writeErrorText(e, "释放保留资源");
            self.visibilitySupportFail(message);
            self.visibilityRefreshSupportFailure(e, message);
          });
        },
        // ---- IMP-069：地址模式仅消费缓存；选择不触发系统探测 ----
        networkAvailable: function () {
          return this.networkContext.available && this.networkContext.selectedIp && nowFn() < this.networkExpiresAt;
        },
        // 宿主明确未安装、未连接或没有可用地址时返回固定提示；
        // 初次加载、过期、请求失败、探测超时或状态未知返回空串（不宣称断网）。
        tailnetUnavailableText: function (ctx) {
          ctx = ctx || this.networkContext || {};
          if (ctx.available) return "";
          // 当前缓存已过有效期：旧离线结论同样失效，按待核实处理。
          if (ctx === this.networkContext && this.networkExpiresAt &&
              nowFn() >= this.networkExpiresAt) return "";
          var reason = String(ctx.reason || "");
          var state = String(ctx.state || "");
          if (
            reason === "not_installed" || state === "not_installed" ||
            reason === "not_connected" || reason === "no_address"
          ) {
            return "当前主机没有可用的 Tailscale 地址";
          }
          return "";
        },
        showNetworkToast: function (event, msg, opts) {
          opts = opts || {};
          var el = (opts && opts.anchor) || (event && event.currentTarget);
          if (!el && doc && doc.querySelector) el = doc.querySelector(".address-modes");
          var rect = el && el.getBoundingClientRect ? el.getBoundingClientRect() : {left: 180, top: 160, width: 0};
          var mouse = !opts.anchor && event && event.detail > 0;
          var x = mouse ? event.clientX : rect.left + rect.width / 2;
          var y = mouse ? event.clientY : rect.top;
          var viewport = doc && doc.documentElement;
          var width = (viewport && viewport.clientWidth) || 800;
          var height = (viewport && viewport.clientHeight) || 600;
          var half = Math.min(160, (width - 24) / 2);
          this.networkToast = {
            show: true, msg: msg || "当前主机没有可用的 Tailscale 地址",
            x: Math.max(half + 12, Math.min(x, width - half - 12)),
            y: Math.max(80, Math.min(y - 12, height - 12))
          };
          this._networkToastSticky = !!opts.sticky;
          if (this._networkToastTimer) {
            clearTimeoutFn(this._networkToastTimer);
            this._networkToastTimer = null;
          }
          if (!opts.sticky) {
            var self = this;
            this._networkToastTimer = setTimeoutFn(function () { self.networkToast.show = false; }, 3000);
          }
        },
        onAddressHeaderEnter: function (event) {
          if (this._addressHintTimer) clearTimeoutFn(this._addressHintTimer);
          var anchor = event && event.currentTarget;
          var self = this;
          this._addressHintTimer = setTimeoutFn(function () {
            self._addressHintTimer = null;
            if (self.visibilityDialog || self.needToken) return;
            self.showNetworkToast(
              null,
              "只切换本列地址显示，不修改实例访问权限；修改权限请点「网络范围」列按钮",
              { sticky: true, anchor: anchor }
            );
          }, 3000);
        },
        onAddressHeaderLeave: function () {
          if (this._addressHintTimer) {
            clearTimeoutFn(this._addressHintTimer);
            this._addressHintTimer = null;
          }
          if (this._networkToastSticky) {
            this._networkToastSticky = false;
            this.networkToast.show = false;
          }
        },
        selectAddressMode: function (mode, event) {
          if (this._addressHintTimer) {
            clearTimeoutFn(this._addressHintTimer);
            this._addressHintTimer = null;
          }
          if (this._networkToastSticky) {
            this._networkToastSticky = false;
            this.networkToast.show = false;
          }
          var target = mode === "tailscale" ? "tailscale" : (mode === "public" ? "public" : "lan");
          if (this.addressMode === target) return;
          if (target === "lan" || target === "public") {
            this.addressMode = target;
            this._networkToastSticky = false;
            this.networkToast.show = false;
            this.refreshDetailAddressMode();
            return;
          }
          if (!this.networkAvailable()) {
            // 原生 radio 已在浏览器侧切换；状态不变时 Vue 不会重写 checked，
            // 这里手动恢复为当前实际选中值。
            if (event && event.target && event.target.name === "address-mode") {
              var radio = event.target;
              radio.checked = false;
              var radioDoc = radio.ownerDocument;
              var active = radioDoc && radioDoc.querySelector
                ? radioDoc.querySelector(
                    'input[name="address-mode"][value="' + this.addressMode + '"]'
                  )
                : null;
              if (active) active.checked = true;
            }
            var offlineText = this.tailnetUnavailableText();
            this.showNetworkToast(event, offlineText || "Tailscale 状态待核实");
            return;
          }
          this.addressMode = "tailscale";
          this._networkToastSticky = false;
          this.networkToast.show = false;
          this.refreshDetailAddressMode();
        },
        refreshDetailAddressMode: function () {
          if (!this._detailData) return;
          var inst = this._detailData.instance || {};
          var listed = null;
          var list = this.instances || [];
          for (var i = 0; i < list.length; i++) {
            if (list[i] && list[i].id === inst.id) { listed = list[i]; break; }
          }
          var row = withPendingOperation(this, listed || inst);
          // 列表与详情任一落后都可能保留失效入口：两份都带私网字段且不一致时，
          // 暂时隐藏旧链接，等待详情重新加载到一致数据。
          var conflict = false;
          if (listed && Array.isArray(listed.visibilityPrivateScopes) &&
              Array.isArray(inst.visibilityPrivateScopes)) {
            var listedShare = listed.visibilityHttpShare || {};
            var detailShare = inst.visibilityHttpShare || {};
            var listedKey = JSON.stringify([
              listed.visibilityPrivateScopes.slice().sort(),
              (listed.visibilityPrivateUrls || {}).lan || "",
              (listed.visibilityPrivateUrls || {}).tailscale || "",
              listedShare.status || "",
              (listedShare.entries || []).map(function (e) {
                return [e.scope, e.verified, e.url];
              }),
            ]);
            var detailKey = JSON.stringify([
              inst.visibilityPrivateScopes.slice().sort(),
              (inst.visibilityPrivateUrls || {}).lan || "",
              (inst.visibilityPrivateUrls || {}).tailscale || "",
              detailShare.status || "",
              (detailShare.entries || []).map(function (e) {
                return [e.scope, e.verified, e.url];
              }),
            ]);
            conflict = listedKey !== detailKey;
          }
          var addressState;
          // 新模型必须有当前列表行佐证。详情与快照可能同时残留已删除实例的地址。
          if (conflict || (!listed && !this.visibilityIsLegacy())) {
            addressState = { state: "unknown", loading: false };
          } else {
            addressState = row && row.id ? this.visibilityAddressFor(row, this.addressMode) : null;
          }
          var detailVisInst = null;
          if (
            !conflict &&
            listed &&
            row &&
            row.id &&
            this.visibility &&
            this.visibility.snapshot &&
            !this.visibility.stale &&
            !this.visibility.apiVersionError &&
            !this.visibility.apiContractError &&
            !this.visibility.refreshingDrafts &&
            this.visibility.snapshot.model === "visibility-v1"
          ) {
            detailVisInst = this.visibilityInstanceById(row.id) || null;
          }
          var detail = this._detailData;
          if (listed && this._detailListAtRead && this._detailListAtRead !== list) {
            // 详情之后又收到新列表时，同步操作进度，仍保留详情专有字段。
            detail = Object.assign({}, detail, {
              instance: Object.assign({}, inst, {
                status: listed.status, lastOperation: listed.lastOperation,
                verificationOverall: listed.verificationOverall,
              }),
            });
          }
          this.drawer.body = renderDetailHtml(
            detail,
            this.addressMode,
            (this.networkContext || {}).selectedIp,
            addressState,
            row,
            detailVisInst
          );
        },
        acceptNetworkContext: function (data, elapsedMs) {
          if (this._networkExpiryTimer) {
            clearTimeoutFn(this._networkExpiryTimer);
            this._networkExpiryTimer = null;
          }
          var rawTtl = Math.min(60, Number(data && data.validForSeconds) || 0) * 1000;
          var ttl = Math.max(0, rawTtl - (elapsedMs || 0));
          var expired = ttl <= 0;
          var available = !!(!expired && data && data.available && data.selectedIp);
          // 缓存过期后旧响应（尤其是离线结果）不得继续当作有效状态：
          // 统一归一为待核实的 stale 上下文，清掉旧地址并避免错误提示/自动切回局域网。
          this.networkContext = expired
            ? { available: false, state: "stale", reason: "", selectedIp: null }
            : Object.assign({}, data, {available: available});
          this.networkExpiresAt = nowFn() + ttl;
          if (!available && this.addressMode === "tailscale") {
            var offlineText = expired ? "" : this.tailnetUnavailableText(this.networkContext);
            if (offlineText && this.networkContext.state !== "stale") {
              // 宿主明确未安装/未连接/无地址：回到局域网。
              this.addressMode = "lan";
              this.showNetworkToast(undefined, offlineText);
            } else {
              // 过期/未知：保持选择并暂停显示旧链接，等待新快照再判定。
              this.showNetworkToast(undefined, "Tailscale 状态待核实");
            }
          }
          var self = this;
          // 可用与明确离线都是缓存结论，到期都要转为待核实，不能继续沿用旧结论。
          if (!expired && ttl > 0) this._networkExpiryTimer = setTimeoutFn(function () {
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
            // 最新请求失败按待核实处理：即使上一轮缓存未满 TTL，也不继续展示旧链接。
            if (self._networkReq === request) {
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
          var token = getToken();
          if (isLocalhostAccess() && !token) {
            // 本机读免 token 可直接进入；本机写请求首次收到 403 时再弹出 token 输入框。
            this.bootstrap();
            return;
          }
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
        captureTokenResumeContext: function (action) {
          var dialog = this.visibilityDialog;
          if (!dialog || !dialog.kind) return;
          var prev = this._pendingTokenResume;
          var effectiveAction = action || (
            prev && prev.dialog && prev.dialog.kind === dialog.kind && prev.dialog.id === (dialog.id || null)
              ? prev.action
              : null
          );
          var drafts = {};
          var v = this.visibility || {};
          if (dialog.kind === "private" && dialog.id) {
            drafts.instancePrivate = this.visibilityPrivateList(dialog.id).slice();
            drafts.instanceHttpShare = this.visibilityHttpShareList(dialog.id).slice();
            var lanDraft = mapGet(v.instanceLanNetworks, dialog.id);
            if (typeof lanDraft === "string") {
              drafts.instanceLanNetworks = lanDraft;
            }
          } else if (dialog.kind === "public" && dialog.id) {
            drafts.instanceMode = mapGet(v.instanceMode, dialog.id) || "";
            drafts.instanceHost = mapGet(v.instanceHost, dialog.id) || "";
            drafts.instancePort = mapGet(v.instancePort, dialog.id) || "";
            drafts.instanceAddressFamily = mapGet(v.instanceAddressFamily, dialog.id) || "";
          } else if (dialog.kind === "workspace") {
            drafts.management = {
              scope: (v.management && v.management.scope) || "local",
              networksText: (v.management && v.management.networksText) || "",
            };
            drafts.defaultsPrivate = (v.defaults && Array.isArray(v.defaults["private"]))
              ? v.defaults["private"].slice()
              : [];
            drafts.outletConfirmStop = !!v.outletConfirmStop;
          }
          this._pendingTokenResume = {
            dialog: { kind: dialog.kind, id: dialog.id || null },
            drafts: drafts,
            action: effectiveAction,
          };
        },
        restoreAfterTokenSubmit: function (resume) {
          if (!resume || !resume.dialog) return;
          if (!this.visibility || !this.visibility.snapshot || this.visibilityIsLegacy()) return;
          var kind = resume.dialog.kind;
          var id = resume.dialog.id;
          if (id && !this.visibilityInstanceById(id)) return;
          this.openVisibilityDialog(kind, id);
          if (!this.visibilityDialog) return;
          var drafts = resume.drafts || {};
          var v = this.visibility;
          if (kind === "private" && id) {
            if (Array.isArray(drafts.instancePrivate)) {
              mapSet(v.instancePrivate, id, drafts.instancePrivate.slice());
            }
            if (Array.isArray(drafts.instanceHttpShare)) {
              mapSet(v.instanceHttpShare, id, drafts.instanceHttpShare.slice());
            }
            if (typeof drafts.instanceLanNetworks === "string") {
              mapSet(v.instanceLanNetworks, id, drafts.instanceLanNetworks);
            }
          } else if (kind === "public" && id) {
            if (typeof drafts.instanceMode === "string") mapSet(v.instanceMode, id, drafts.instanceMode);
            if (typeof drafts.instanceHost === "string") mapSet(v.instanceHost, id, drafts.instanceHost);
            if (typeof drafts.instancePort === "string") mapSet(v.instancePort, id, drafts.instancePort);
            if (typeof drafts.instanceAddressFamily === "string") {
              mapSet(v.instanceAddressFamily, id, drafts.instanceAddressFamily);
            }
          } else if (kind === "workspace") {
            if (drafts.management && v.management) {
              v.management.scope = drafts.management.scope;
              v.management.networksText = drafts.management.networksText;
            }
            if (Array.isArray(drafts.defaultsPrivate) && v.defaults) {
              v.defaults["private"] = drafts.defaultsPrivate.slice();
            }
            if (typeof drafts.outletConfirmStop === "boolean") {
              v.outletConfirmStop = drafts.outletConfirmStop;
            }
          }
          var action = resume.action;
          if (action && !this.visibilityActionsBlocked()) {
            if (action.type === "preview-private" && action.instanceId) {
              return this.visibilityPreviewInstancePrivate(action.instanceId);
            }
            if (action.type === "preview-public" && action.instanceId) {
              return this.visibilityPreviewInstance(action.instanceId);
            }
            if (action.type === "preview-revoke" && action.instanceId) {
              return this.visibilityPreviewRevoke(action.instanceId);
            }
            if (action.type === "preview-management") {
              return this.visibilityPreviewManagement();
            }
            if (action.type === "preview-defaults") {
              return this.visibilityPreviewDefaults();
            }
            if (action.type === "preview-outlet") {
              return this.visibilityPreviewOutlet(!!action.enabled);
            }
          } else if (!action) {
            this.toast("token 验证通过，请预览并确认操作", "info");
          }
        },
        submitToken: function () {
          var val = this.tokenInput.trim();
          if (!val) return;
          if (storage) storage.setItem(TOKEN_KEY, val);
          // BUG-289：先证明 token 能用再关弹窗；否则失败时只剩一个空壳页面。
          var self = this;
          return apiFetch(this, "/api/instances")
            .then(function () {
              var resume = self._pendingTokenResume || null;
              self._pendingTokenResume = null;
              self.needToken = false;
              self.tokenVisible = false;
              self.tokenInput = "";
              self.bootstrap();
              if (resume) {
                var waitVis = self._visibilityLoadPromise || Promise.resolve();
                return Promise.resolve(waitVis).then(function () {
                  return self.restoreAfterTokenSubmit(resume);
                });
              }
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
        closeTokenDialog: function () {
          this.needToken = false;
          this.tokenVisible = false;
          this.tokenInput = "";
          this._pendingTokenResume = null;
        },

        // ---- 启动 ----
        bootstrap: function () {
          var self = this;
          // 幂等：401 后 requireToken→submitToken 会再次进 bootstrap；先清旧定时器，
          // 避免多个轮询叠加（每次刷新重复请求、负载翻倍）。
          if (this._timer) { clearIntervalFn(this._timer); this._timer = null; }
          apiFetch(this, "/api/health").then(function (data) {
            data = data || {};
            self.version = data.version || "";
            // W11.06：前后端 API 协议版本协商；不兼容时显式提示并禁用远程写操作。
            if (self.visibility) setApiVersionError(self, data.apiVersion, "health");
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
          startPolling(this);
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
        refresh: function (opts) {
          var self = this;
          // 管理面远程会话已确认失联（losesSessionAccess）后停止后台轮询，
          // 避免每 15 秒持续发出必然 403 的请求覆盖恢复提示。
          if (opts && opts.poll && this.visibility && this.visibility.management &&
              this.visibility.management.lost) {
            return Promise.resolve();
          }
          this.loadNetworkContext();
          var tasks = [];
          // W11.06：顶栏刷新与轮询同步拉取可见范围快照；写入后刷新列表时传
          // {skipVisibility:true} 避免重复请求（调用方已显式 loadVisibility）。
          if (!(opts && opts.skipVisibility) && typeof this.loadVisibility === "function") {
            tasks.push(this.loadVisibility(opts));
          }
          // 评审-组9#4：三个并行请求跨轮次乱序时旧响应可覆盖新数据；
          // 与详情/浏览量一致加递增令牌，只应用最新一轮的响应。
          var myReq = (this._refreshReq = (this._refreshReq || 0) + 1);
          tasks.push(apiFetch(this, "/api/stats").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.stats = data;
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); }));
          tasks.push(apiFetch(this, "/api/pageviews").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.pageviewMap = (data && data.instances) || {};
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); }));
          tasks.push(apiFetch(this, "/api/instances").then(function (data) {
            if (self._refreshReq !== myReq) return;
            self.instances = data.instances || [];
            self.loadError = "";
            if (self.currentDetailId) {
              self.refreshDetailAddressMode();
              self.openDetail(self.currentDetailId);
            }
          }).catch(function (e) { if (self._refreshReq === myReq) self.noteLoadError(e); }));
          return Promise.all(tasks);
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
            if (op === "copy-url") {
              e.preventDefault();
              var targetUrl = btn.getAttribute("data-url") || "";
              if (targetUrl) {
                Promise.resolve(
                  this.visibilityCopyDetailUrl(
                    targetUrl,
                    btn.getAttribute("data-copy-label") || "访问地址"
                  )
                ).then(function (copied) {
                  if (!copied || !btn || !btn.classList) return;
                  btn.classList.add("copied");
                  if (btn._copiedTimer) clearTimeoutFn(btn._copiedTimer);
                  btn._copiedTimer = setTimeoutFn(function () {
                    if (btn && btn.classList) btn.classList.remove("copied");
                    btn._copiedTimer = null;
                  }, 1600);
                });
              }
              return;
            }
            if (op === "network-private" || op === "network-public" || op === "network-revoke") {
              this.openVisibilityDialog(op.slice("network-".length), id, btn);
              return;
            }
            if (op === "network-copy-http") {
              e.preventDefault();
              this.visibilityCopyShareUrl(id, btn.getAttribute("data-scope") || "lan");
              return;
            }
            if (op === "network-close-http") {
              e.preventDefault();
              this.visibilityOpenCloseShare(id, btn.getAttribute("data-scope") || "lan", btn);
              return;
            }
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
          if (op !== "cancel-build" && this.pendingOperations && this.pendingOperations[id]) return;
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
          return operationRequest(this, id, op, opUrl, { method: "POST" })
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
            })
            .catch(function (e) {
              opErrorToast(self, opLabel(op), e);
              if (!isRevisionConflict(e)) self.refresh(LIFECYCLE_REFRESH_OPTS);
            });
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
                self.refresh(LIFECYCLE_REFRESH_OPTS);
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
          this.refresh(LIFECYCLE_REFRESH_OPTS);
        },

        // IMP-047：从关联文件夹源更新
        doUpdateFromDir: function (id) {
          if (this.pendingOperations && this.pendingOperations[id]) return;
          var self = this;
          this.toast("正在从文件夹源更新…");
          // S2-09 / BUG-751：携带列表快照里的 revision（JSON body）
          var dirInst = (this.instances || []).find(function (x) { return x.id === id; });
          if (dirInst && dirInst.sourceDirAvailable === false) {
            this.toast("源目录失联，请在实例详情查看重新关联方法", "error");
            return;
          }
          return operationRequest(this, id, "update-from-dir", "/api/instances/" + encodeURIComponent(id) + "/update-from-dir", {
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
            })
            .catch(function (e) {
              opErrorToast(self, "从文件夹源更新", e);
              if (!isRevisionConflict(e)) self.refresh(LIFECYCLE_REFRESH_OPTS);
            });
        },

        // IMP-065：从 GitHub 远端更新 git 源实例（先 ls-remote 探测，
        // 无变更零重建；失败经 errorKind 人话表提示）
        doUpdateFromGit: function (id) {
          if (this.pendingOperations && this.pendingOperations[id]) return;
          var self = this;
          this.toast("正在探测 GitHub 远端…");
          // S2-09 / BUG-751：携带列表快照里的 revision（JSON body）
          var gitInst = (this.instances || []).find(function (x) { return x.id === id; });
          return operationRequest(this, id, "update-from-git", "/api/instances/" + encodeURIComponent(id) + "/update-from-git", {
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
            })
            .catch(function (e) {
              if (isRevisionConflict(e)) {
                self.toast("实例已被其他操作更新，请刷新后重试", "error");
                self.refresh(LIFECYCLE_REFRESH_OPTS);
                return;
              }
              self.toast("从 GitHub 更新失败：" + LWA.describeGitError(e), "error");
              self.refresh(LIFECYCLE_REFRESH_OPTS);
            });
        },

        // ---- IMP-035：双阶段安全删除 ----
        openRemoveDialog: function (id) {
          var inst = (this.instances || []).find(function (x) { return x.id === id; });
          // BUG-264：记住触发点，关闭后恢复焦点
          this._removeFocusBefore = (doc && doc.activeElement) || null;
          var removeInst = withPendingOperation(this, inst);
          this.removeDialog = {
            open: true,
            step: 1,
            instanceId: id,
            instanceName: (inst && (inst.name || inst.id)) || id,
            status: (removeInst && LWA.resolveInstanceStatus(removeInst)) || "",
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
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
            self.refresh(LIFECYCLE_REFRESH_OPTS);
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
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
              self._detailListAtRead = self.instances;
              self._detailData = data; // S3-01：版本面板回滚按钮需要 requiresConfirm
              self.drawer.title = inst.name || inst.id || "实例详情";
              self.refreshDetailAddressMode();
              self.drawer.open = true;
            })
            .catch(function (e) {
              if (self._detailReq !== myReq) return;
              self.toast("加载详情失败：" + e.message, "error");
            });
        },
        closeDetail: function () {
          this.currentDetailId = null;
          this._detailListAtRead = null;
          this._detailData = null;
          this.drawer.open = false;
        },

        // S3-01：详情抽屉里的「回滚」按钮（v-html 注入，走事件委托）
        onDrawerClick: function (e) {
          var copyBtn = e.target.closest ? e.target.closest("[data-copy-url]") : null;
          if (copyBtn) {
            e.preventDefault();
            this.visibilityCopyDetailUrl(
              copyBtn.getAttribute("data-copy-url"),
              copyBtn.getAttribute("data-copy-label") || "访问地址"
            );
            return;
          }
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
              self.refresh(LIFECYCLE_REFRESH_OPTS);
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
          var currentInst = (this.instances || []).filter(function (x) { return x.id === savedId; })[0];
          if (
            (this.pendingOperations && this.pendingOperations[savedId]) ||
            (currentInst && LWA.activeOperation && LWA.activeOperation(currentInst))
          ) {
            this.pathAlias.error = "该实例当前有操作正在进行，请待其完成后再修改路径别名";
            return;
          }
          this.pathAlias.error = "";
          return operationRequest(
            this,
            savedId,
            "path-alias",
            "/api/instances/" + encodeURIComponent(savedId) + "/path-alias",
            {
              method: "PATCH",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ alias: alias, skipCompatCheck: !!this.pathAlias.skipCompatCheck }),
            }
          )
            .then(function (data) {
              self.pathAlias.open = false;
              if (data.rebuildRecommended) {
                if (!data.instance || data.instance.status !== "running" || data.instance.desiredState !== "running") {
                  self.toast("路径别名已保存，已保留实例运行状态。下次使用前请手动重建前端产物", "warn");
                  self.refresh(LIFECYCLE_REFRESH_OPTS);
                  if (self.currentDetailId === savedId) self.openDetail(savedId);
                  return;
                }
                var isDocker = !!(data.instance && data.instance.runtime === "docker-compose");
                if (isDocker && self.dockerOpsBlocked) {
                  self.toast(
                    "路径别名已保存，但 Docker 不可用无法自动重建；恢复后请点击「重建」以免白屏",
                    "warn"
                  );
                  self.refresh(LIFECYCLE_REFRESH_OPTS);
                  if (self.currentDetailId === savedId) self.openDetail(savedId);
                  return;
                }
                if (self.pendingOperations && self.pendingOperations[savedId]) {
                  self.toast(
                    "路径别名已保存，但该实例已有其他操作进行中，未能自动重建；请待其完成后点击「重建」以免白屏",
                    "warn"
                  );
                  self.refresh(LIFECYCLE_REFRESH_OPTS);
                  if (self.currentDetailId === savedId) self.openDetail(savedId);
                  return;
                }
                self.toast("路径别名已保存，正在按新别名自动重建前端产物…");
                self.refresh(LIFECYCLE_REFRESH_OPTS);
                var rev = data.instance && data.instance.revision;
                var rebuildUrl = opUrlWithRevision(savedId, "rebuild", rev);
                // 运行状态前置条件：stop/start 不递增 revision，后端取得实例锁后
                // 须复核 desiredState=running，避免被其它标签页/CLI 停止后又被重建拉起。
                rebuildUrl += (rebuildUrl.indexOf("?") >= 0 ? "&" : "?") +
                  "expectedDesiredState=" + encodeURIComponent("running");
                return operationRequest(self, savedId, "rebuild", rebuildUrl, { method: "POST" })
                  .then(function () {
                    self.toast("路径别名已更新并重建完成", "success");
                    self.refresh(LIFECYCLE_REFRESH_OPTS);
                    if (self.currentDetailId === savedId) self.openDetail(savedId);
                  })
                  .catch(function (e) {
                    if (e && e.code === "state_conflict") {
                      self.toast(
                        "路径别名已保存，但实例运行状态已变化，已取消自动重建；下次使用前请手动重建",
                        "warn"
                      );
                    } else {
                      opErrorToast(self, "自动重建", e);
                    }
                    self.refresh(LIFECYCLE_REFRESH_OPTS);
                  });
              }
              if (data.aliasEntryEnabled === false && data.alias) {
                self.toast("别名已保存（builtin 模式仅端口可达）", "success");
              } else {
                self.toast("路径别名已更新", "success");
              }
              self.refresh(LIFECYCLE_REFRESH_OPTS);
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
          if (this.needToken) this.closeTokenDialog();
          else if (this.removeDialog.open) this.closeRemoveDialog();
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

        // ---- 实例表容器宽度响应布局（以容器可用宽度为准，默认分界 900px）----
        measureTable: function () {
          var wrap = this.$refs && this.$refs.tableWrap;
          if (!wrap) return;
          var width = 0;
          if (typeof wrap.getBoundingClientRect === "function") {
            width = wrap.getBoundingClientRect().width || 0;
          }
          if (!width && typeof wrap.clientWidth === "number") width = wrap.clientWidth;
          if (width > 0) this.tableWidth = Math.round(width);
        },
        setupTableObserver: function () {
          var self = this;
          this.measureTable();
          var wrap = this.$refs && this.$refs.tableWrap;
          var RO = deps.ResizeObserver || (typeof ResizeObserver !== "undefined" ? ResizeObserver : null);
          if (wrap && RO) {
            this._tableObserver = new RO(function () { self.measureTable(); });
            this._tableObserver.observe(wrap);
          } else if (typeof window !== "undefined" && window.addEventListener) {
            this._onWindowResize = function () { self.measureTable(); };
            window.addEventListener("resize", this._onWindowResize);
          }
        },
        esc: LWA.esc,
        statusLabel: LWA.statusLabel,
        resolveInstanceStatus: LWA.resolveInstanceStatus,
      },
      template: ROOT_TEMPLATE,
      mounted: function () {
        // W11.06：仅在本机访问或持有 token 时由 bootstrap→refresh 拉取可见范围；
        // 远程未登录先弹 token 框，避免挂载即触发必然 401 误报。
        this.requireToken();
        this.setupTableObserver();
        if (doc) {
          doc.addEventListener("visibilitychange", this.onNetworkVisibility);
          doc.addEventListener("keydown", this.onKeydown);
          doc.addEventListener("click", closeIpListsOnOutsideClick);
        }
      },
      unmounted: function () {
        this._resumeAfterRecovery = false;
        if (this._timer) clearIntervalFn(this._timer);
        if (this._operationTimer) clearIntervalFn(this._operationTimer);
        this._operationTimer = null;
        if (this._networkExpiryTimer) clearTimeoutFn(this._networkExpiryTimer);
        if (this._networkToastTimer) clearTimeoutFn(this._networkToastTimer);
        if (this._addressHintTimer) clearTimeoutFn(this._addressHintTimer);
        if (this.visibility) this.visibility.loadSeq++;
        if (this._cancelVisibilityRead) this._cancelVisibilityRead();
        if (this._tableObserver) {
          this._tableObserver.disconnect();
          this._tableObserver = null;
        }
        if (this._onWindowResize && typeof window !== "undefined" && window.removeEventListener) {
          window.removeEventListener("resize", this._onWindowResize);
          this._onWindowResize = null;
        }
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
    `    <button class="btn network-settings" :class="{ 'has-risk': networkSettingsRisk }" type="button" data-network-settings aria-haspopup="dialog" :title="networkSettingsSummary" @click="openVisibilityDialog('workspace', null, $event)">`,
    '      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M3 6h4m6 0h8M3 18h8m6 0h4"/><circle cx="10" cy="6" r="3"/><circle cx="14" cy="18" r="3"/></svg>',
    '      <span class="network-settings-label">{{ networkSettingsLabel }}</span>',
    '      <span class="risk-dot" v-if="networkSettingsRisk" aria-hidden="true"></span>',
    '      <span class="sr-only" v-if="networkSettingsRisk">（存在风险）</span>',
    '    </button>',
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
    '<template v-if="!visibilityDialog">',
    '  <div class="capability-banner" v-if="visibility.snapshot && visibility.snapshot.gateway && (visibility.snapshot.gateway.restricted || visibility.snapshot.gateway.blocked || (visibilityGatewayState() !== \'running\' && visibilityGatewayState() !== \'unknown\'))" role="status" data-overall="degraded" data-gateway-banner :data-gateway-state="visibilityGatewayState()">{{ visibilityGatewayText() }}</div>',
    '  <div class="capability-banner" v-if="visibilityIsLegacy()" role="status" data-legacy-banner>当前是旧工作区（未启用可见范围新模型），不提供可编辑配置。请先运行 <code>lwa workspace visibility-migrate-preview</code> 预览迁移，再执行 <code>lwa workspace visibility-migrate-apply</code> 切换。</div>',
    `  <div class="capability-banner" role="alert" v-if="visibility.stale || visibility.apiVersionError || visibility.apiContractError">{{ visibilityBlockMessage() }} <button type="button" class="btn btn-sm" @click="openVisibilityDialog('workspace')">查看网络设置</button></div>`,
    `  <div class="capability-banner" role="alert" v-if="visibilityRiskSummary.hasRisk">`,
    '    <strong v-if="visibilityRiskSummary.publicInstances.length" class="visibility-public-risk">可能仍公开：{{ visibilityRiskSummary.publicIds.join("、") }}</strong>',
    '    <span v-if="visibilityRiskSummary.reviewCount">待复核实例 {{ visibilityRiskSummary.reviewCount }} 个</span>',
    '    <span v-if="visibilityRiskSummary.blockReuse">网关需要恢复</span>',
    '    <strong v-if="visibilityRiskSummary.shareRiskCount" class="visibility-public-risk">HTTP 分享风险：{{ visibilityRiskSummary.shareRiskIds.join("、") }}</strong>',
    `    <button type="button" class="btn btn-sm" data-open-risks @click="openVisibilityRisks($event)">查看风险与恢复</button>`,
    '  </div>',
    '</template>',
    '<dialog class="visibility-panel" ref="visibilityPanel" data-visibility-panel v-if="visibilityDialog" aria-labelledby="network-title" @cancel.prevent="closeVisibilityDialog" @close="onVisibilityDialogClose">',
    '  <div class="panel-head">',
    `    <h2 id="network-title">{{ visibilityDialogTitle }}</h2>`,
    '    <span v-if="visibilityWritePending()" role="status">正在提交，请稍候…</span>',
    '    <button class="btn btn-sm btn-ghost" type="button" :disabled="visibilityWritePending()" @click="refresh">{{ visibility.loading ? "加载中…" : "刷新状态" }}</button>',
    '    <button class="btn btn-sm" type="button" aria-label="关闭网络设置" autofocus :disabled="visibilityWritePending()" @click="closeVisibilityDialog">关闭</button>',
    '  </div>',
    '  <div class="visibility-body">',
    '  <p v-if="visibility.loading && !visibility.snapshot" role="status">正在读取网络设置…</p>',
    '  <p class="remove-dialog-error" role="alert" aria-live="polite" tabindex="-1" data-vis-error="visibility" v-if="visibility.error">{{ visibility.error }}</p>',
    '  <p class="remove-dialog-error" role="alert" aria-live="polite" tabindex="-1" data-vis-error="api-version" v-if="visibility.apiVersionError">{{ visibility.apiVersionError }}</p>',
    '  <p class="remove-dialog-error" role="alert" aria-live="polite" tabindex="-1" data-vis-error="api-contract" v-if="visibility.apiContractError">{{ visibility.apiContractError }}</p>',
    '  <p class="capability-banner" role="alert" data-vis-stale v-if="visibility.stale">可见范围状态已过期或加载失败：请先点击“刷新状态”重新核实；当前预览与写操作已禁用。</p>',
    '  <div class="visibility-manual-copy" v-if="visibility.shareManual.show" data-manual-copy role="alert">',
    '    <label>{{ visibility.shareManual.label || "链接" }} 复制失败，请手动选择复制：<input type="text" readonly :value="visibility.shareManual.url" @focus="$event.target.select()" aria-label="手动复制地址" /></label>',
    '    <button class="btn btn-sm btn-ghost" type="button" @click="visibilityDismissManualCopy">关闭提示</button>',
    '  </div>',
    '  <div class="capability-banner" v-if="visibility.snapshot && visibility.snapshot.gateway && (visibility.snapshot.gateway.restricted || visibility.snapshot.gateway.blocked)" role="status" data-overall="degraded" data-gateway-banner :data-gateway-state="visibilityGatewayState()">{{ visibilityGatewayText() }}</div>',
    '  <p class="detail-hint" v-if="visibility.snapshot && !visibilityGatewayRestricted()" data-gateway-status :data-gateway-state="visibilityGatewayState()">{{ visibilityGatewayText() }}</p>',
    '  <ul class="detail-hint" v-if="visibilityGatewaySteps().length" aria-label="网关补装或切换指引"><li v-for="s in visibilityGatewaySteps()" :key="s">{{ s }}</li></ul>',
    '  <div class="capability-banner" v-if="visibilityIsLegacy()" role="status" data-legacy-banner>当前是旧工作区（未启用可见范围新模型），不提供可编辑配置。请先运行 <code>lwa workspace visibility-migrate-preview</code> 预览迁移，再执行 <code>lwa workspace visibility-migrate-apply</code> 切换。</div>',
    `  <template v-if="visibilityDialog.kind === 'workspace' && visibility.snapshot && !visibilityIsLegacy()">`,
    '  <p class="detail-hint">管理面与应用默认值不提供 public 选项。激活公网出口后，请在实例行单独授权发布。</p>',
    '  <fieldset class="visibility-fieldset" data-section="management"><legend>1. 工作区管理面</legend>',
    '    <label>范围 <select v-model="visibility.management.scope" @change="visibilityManagementChanged" :disabled="visibilityGatewayRestricted() && visibility.management.scope === \'local\'" aria-label="管理范围" :aria-invalid="!!visibility.management.error" aria-describedby="vis-management-error"><option value="local">local（仅本机）</option><option value="lan" :disabled="visibilityGatewayRestricted()">lan（指定网段）</option><option value="tailscale" :disabled="visibilityGatewayRestricted()">tailscale</option></select></label>',
    '    <label v-if="visibility.management.scope === \'lan\'">LAN 网段 <input type="text" v-model="visibility.management.networksText" @input="visibilityManagementChanged" :disabled="visibilityGatewayRestricted()" placeholder="192.168.1.0/24, 10.0.0.5/32" aria-label="LAN 网段" :aria-invalid="!!visibility.management.error" aria-describedby="vis-management-error" /></label>',
    '    <button class="btn btn-sm" type="button" :disabled="visibility.management.submitting || (visibilityGatewayRestricted() && visibility.management.scope !== \'local\') || visibilityActionsBlocked()" @click="visibilityPreviewManagement">预览影响</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.management.preview || !!(visibility.management.preview && (visibility.management.preview.blocked || visibility.management.preview.changed === false)) || visibility.management.submitting || visibilityActionsBlocked()" @click="visibilityApplyManagement">确认应用管理范围</button>',
    '    <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.management.preview" @click="visibilityCancelManagement">取消预览</button>',
    '    <div class="visibility-preview" v-if="visibility.management.preview">',
    '      <p>当前会话失联风险：{{ visibility.management.preview.losesSessionAccess ? "是" : "否" }}；需要确认：{{ visibility.management.preview.requiresConfirmation ? "是" : "否" }}；已变更：{{ visibility.management.preview.changed === false ? "否" : "是" }}；确认摘要：<code class="visibility-digest">{{ visibility.management.preview.confirmationDigest }}</code></p>',
    '      <p v-if="visibility.management.preview.blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.management.preview.blockedReasons || []).join("；") || "当前变更被阻止" }}</p>',
    '      <p v-if="visibility.management.preview.addedEntries && visibility.management.preview.addedEntries.length">新增入口：{{ visibilityEntryList(visibility.management.preview.addedEntries) }}</p>',
    '      <p v-if="visibility.management.preview.removedEntries && visibility.management.preview.removedEntries.length">移除入口：{{ visibilityEntryList(visibility.management.preview.removedEntries) }}</p>',
    '      <p v-if="visibility.management.preview.losesSessionAccess" class="visibility-public-risk" role="alert">应用后当前远程会话可能失联；本机回环恢复通道仍不受影响。</p>',
    '      <p>本机恢复通道：<code>{{ visibilityRecoveryUrl() }}</code>（{{ visibilityRecoveryAvailable() ? "可用" : "不可用" }}）；{{ visibilityRecoveryHint() }}</p>',
    '    </div>',
    '    <p class="detail-hint" v-if="visibilityCertificates().length" data-management-certificates>{{ visibilityCertificateText() }}</p>',
    '    <div class="visibility-preview" v-if="visibilityCertificates().length" data-management-certificate-list>',
    '      <p v-for="(cert, idx) in visibilityCertificates()" :key="(cert.host || \'\') + \':\' + (cert.port || idx) + \':\' + idx" :data-certificate-ok="cert.ok === true ? \'true\' : \'false\'">',
    '        管理入口证书 {{ cert.host }}:{{ cert.port }}：{{ cert.ok === true ? "已核实" : "未核实" }}；信任：{{ cert.trust && cert.trust.checked ? (cert.trust.ok === true ? "通过" : "失败") : "未检查" }}；有效期：{{ cert.validity && cert.validity.valid ? "有效" : "无效/未知" }}；到期：{{ (cert.certificate && cert.certificate.notAfter) || "-" }}',
    '      </p>',
    '    </div>',
    '    <p class="visibility-public-risk" v-if="visibility.management.lost && visibility.management.recoveryNotice" role="alert">{{ visibility.management.recoveryNotice }}</p>',
    '    <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" id="vis-management-error" data-vis-error="management" v-if="visibility.management.error">{{ visibility.management.error }}</p>',
    '    <p class="detail-hint" data-recovery-hint>本机恢复通道：<code>{{ visibilityRecoveryUrl() }}</code>（{{ visibilityRecoveryAvailable() ? "可用" : "不可用" }}，远程管理需要令牌和受信任的内部 HTTPS 证书）</p>',
    '    <p class="detail-hint" v-if="visibilityTransportText()" data-transport-hint>{{ visibilityTransportText() }}</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="defaults"><legend>2. 工作区应用默认值（仅私有、仅新实例、不追溯）</legend>',
    '    <label><input type="checkbox" value="lan" v-model="visibility.defaults.private" @change="visibilityDefaultsChanged" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-invalid="!!visibility.defaults.error" aria-describedby="vis-defaults-error" /> LAN</label>',
    '    <label><input type="checkbox" value="tailscale" v-model="visibility.defaults.private" @change="visibilityDefaultsChanged" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-invalid="!!visibility.defaults.error" aria-describedby="vis-defaults-error" /> Tailscale</label>',
    '    <button class="btn btn-sm" type="button" :disabled="visibility.defaults.submitting || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreviewDefaults">预览默认值</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.defaults.preview || !!(visibility.defaults.preview && (visibility.defaults.preview.blocked || visibility.defaults.preview.changed === false)) || visibility.defaults.submitting || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityApplyDefaults">确认应用默认值</button>',
    '    <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.defaults.preview" @click="visibilityCancelDefaults">取消预览</button>',
    '    <div class="visibility-preview" v-if="visibility.defaults.preview" data-defaults-preview>',
    '      <p>当前默认：{{ ((visibility.defaults.preview.current && visibility.defaults.preview.current["private"]) || []).join(", ") || "无" }} → 目标默认：{{ ((visibility.defaults.preview.target && visibility.defaults.preview.target["private"]) || []).join(", ") || "无" }}</p>',
    '      <p>已变更：{{ visibility.defaults.preview.changed ? "是" : "否" }}；追溯已有实例：{{ visibility.defaults.preview.retroactive ? "是（异常）" : "否（仅新实例）" }}；确认摘要：<code class="visibility-digest">{{ visibility.defaults.preview.confirmationDigest }}</code></p>',
    '      <p v-if="visibility.defaults.preview.note">{{ visibility.defaults.preview.note }}</p>',
    '      <p v-if="visibility.defaults.preview.blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.defaults.preview.blockedReasons || []).join("；") || "当前变更被阻止" }}</p>',
    '    </div>',
    '    <p class="detail-hint">inbox 投递与后续新导入采用该默认值；已有实例不改。界面与 API 均拒绝 public 默认值。</p>',
    '    <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" id="vis-defaults-error" data-vis-error="defaults" v-if="visibility.defaults.error">{{ visibility.defaults.error }}</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="outlet"><legend>3. 工作区公网出口</legend>',
    '    <p>状态：<strong>{{ visibility.outletEnabled ? "已激活" : "未激活" }}</strong>；依赖实例：{{ visibilityOutletDependencyCount() }} 个<span v-if="visibilityOutletResidualCount()">（另有 {{ visibilityOutletResidualCount() }} 条待核实保留记录，不计入实例数）</span>；实际公网监听：{{ visibility.snapshot && visibility.snapshot.outlet && visibility.snapshot.outlet.publicListening ? "已核实监听" : "未核实/未监听" }}（{{ (visibility.snapshot && visibility.snapshot.outlet && visibility.snapshot.outlet.publicListeningStatus) || "unknown" }}）</p>',
    '    <p class="detail-hint" v-if="visibility.snapshot && visibility.snapshot.outlet && visibility.snapshot.outlet.enabled && visibility.snapshot.outlet.empty && !visibility.snapshot.outlet.publicListening">当前为空出口：未公开任何应用。</p>',
    '    <div class="visibility-preview" v-if="visibility.snapshot && visibility.snapshot.outlet && visibility.snapshot.outlet.capability" data-outlet-capability>',
    '      <p>自身网关能力：{{ visibility.snapshot.outlet.capability.ready ? "就绪" : "受限/未就绪" }}；后端：{{ visibility.snapshot.outlet.capability.backend || "未知" }}；Caddy 可用：{{ visibility.snapshot.outlet.capability.caddyAvailable ? "是" : "否" }}</p>',
    '      <p v-if="visibility.snapshot.outlet.capability.reasons && visibility.snapshot.outlet.capability.reasons.length">能力受限原因：{{ visibility.snapshot.outlet.capability.reasons.join("；") }}</p>',
    '      <p v-if="visibility.snapshot.outlet.capability.restrictions && visibility.snapshot.outlet.capability.restrictions.length">能力限制：{{ visibility.snapshot.outlet.capability.restrictions.join("；") }}</p>',
    '      <p v-if="visibility.snapshot.outlet.capability.steps && visibility.snapshot.outlet.capability.steps.length">补装/切换指引：{{ visibility.snapshot.outlet.capability.steps.join("；") }}</p>',
    '    </div>',
    '    <div class="visibility-preview" v-if="visibilityOutletDependencyGroups().length" data-outlet-dependencies>',
    '      <p>依赖实例及各自方式（按实例聚合，区分生效入口与待核实保留）：</p>',
    '      <ul><li v-for="g in visibilityOutletDependencyGroups()" :key="g.instanceId" :data-outlet-instance="g.instanceId"><strong>{{ g.instanceId }}</strong>：{{ visibilityDependencyGroupText(g) }}</li></ul>',
    '    </div>',
    '    <button class="btn btn-sm" type="button" :disabled="visibility.outletSubmitting || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreviewOutlet(!visibility.outletEnabled)">预览{{ visibility.outletEnabled ? "停用" : "激活" }}出口</button>',
    '    <button class="btn btn-sm btn-warn" type="button" v-if="!visibility.outletEnabled && visibilityOutletDependencies().length" data-outlet-retry-stop :disabled="visibility.outletSubmitting || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreviewOutlet(false)">重试停用并清理残留依赖</button>',
    '    <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.outletPreview || !!(visibility.outletPreview && visibility.outletPreview.preview && (visibility.outletPreview.preview.blocked || visibility.outletPreview.preview.changed === false)) || (!!visibility.outletPreview && visibility.outletPreview.targetEnabled === false && !visibility.outletConfirmStop) || visibility.outletSubmitting || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityApplyOutlet">确认{{ (visibility.outletPreview ? visibility.outletPreview.targetEnabled : !visibility.outletEnabled) ? "激活" : "停用" }}出口</button>',
    '    <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.outletPreview" @click="visibilityCancelOutlet">取消预览</button>',
    '    <div class="visibility-preview" v-if="visibility.outletPreview">',
    '      <p>目标：{{ visibility.outletPreview.targetEnabled ? "激活" : "停用" }}；当前：{{ visibility.outletPreview.preview.currentEnabled ? "激活" : "未激活" }}；需撤回：{{ visibility.outletPreview.preview.needsRevocation ? "是" : "否" }}；需确认：{{ visibility.outletPreview.preview.requiresConfirmation ? "是" : "否" }}；确认摘要：<code class="visibility-digest">{{ visibility.outletPreview.preview.confirmationDigest }}</code></p>',
    '      <p>将影响（按实例聚合）：{{ visibilityDependencySummary(visibility.outletPreview.preview.dependencies) }}；{{ visibility.outletPreview.preview.reenableRule }}</p>',
    '      <p v-if="visibility.outletPreview.preview.blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.outletPreview.preview.blockedReasons || []).join("；") || "当前变更被阻止" }}</p>',
    '      <label v-if="visibility.outletPreview.targetEnabled === false"><input type="checkbox" v-model="visibility.outletConfirmStop" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" aria-describedby="vis-outlet-error" /> 二次确认：我确认停用公网出口并撤回关联实例的公网授权</label>',
    '    </div>',
    '    <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" id="vis-outlet-error" data-vis-error="outlet" v-if="visibility.outletError">{{ visibility.outletError }}</p>',
    '    <p class="detail-hint">只检查自身网关能力；不检测、不登记任何上层代理/域名/凭据。空出口不公开应用，重新启用不复活旧授权。</p>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="diagnostics"><legend>4. 端口池容量、迁移对照与风险恢复</legend>',
    `    <button class="btn btn-sm" type="button" :disabled="visibility.diagnostics.loading" @click="visibilityLoadDiagnostics">{{ visibility.diagnostics.loading ? "加载中…" : "刷新容量与迁移预览" }}</button>`,
    `    <button class="btn btn-sm" type="button" data-open-risks-from-diagnostics @click="openVisibilityRisks($event)">前往风险与恢复</button>`,
    `    <p class="path-alias-error" role="alert" v-if="visibility.diagnostics.error" data-diagnostics-error>{{ visibility.diagnostics.error }}</p>`,
    `    <p class="visibility-public-risk" role="alert" v-if="visibility.snapshot && visibility.snapshot.migrationRecovery && visibility.snapshot.migrationRecovery.message" data-migration-recovery>{{ visibility.snapshot.migrationRecovery.message }}<span v-if="visibility.snapshot.migrationRecovery.hint">；{{ visibility.snapshot.migrationRecovery.hint }}</span></p>`,
    `    <div class="visibility-preview" v-if="visibility.diagnostics.capacity" data-port-capacity>`,
    `      <p>{{ visibilityCapacityText() }}</p>`,
    `      <ul v-if="(visibility.diagnostics.capacity.conflicts || []).length" data-port-conflicts><li v-for="c in visibility.diagnostics.capacity.conflicts" :key="'conflict-' + c.port">端口 {{ c.port }}：{{ visibilityConflictReasonText(c.reasons) }}<span v-if="c.instanceId">（实例 {{ c.instanceId }}）</span></li></ul>`,
    `    </div>`,
    `    <div class="visibility-preview" v-if="visibility.diagnostics.migration" data-port-migration>`,
    `      <p>迁移预览（只读）· 模型 {{ visibility.diagnostics.migration.model || "未知" }} · 摘要 <code>{{ visibility.diagnostics.migration.digest || "无" }}</code></p>`,
    `      <p v-if="visibility.diagnostics.migration.capacity">目标池 {{ visibility.diagnostics.migration.capacity.targetPoolStart }}-{{ visibility.diagnostics.migration.capacity.targetPoolEnd }}：总数 {{ visibility.diagnostics.migration.capacity.total }}，规划占用 {{ visibility.diagnostics.migration.capacity.occupiedAfterPlan }}，需换号 {{ visibility.diagnostics.migration.capacity.renumberNeeded }}，剩余 {{ visibility.diagnostics.migration.capacity.remainingFree }}（{{ visibility.diagnostics.migration.capacity.sufficient ? "容量足够" : "容量不足" }}）</p>`,
    `      <p v-if="(visibility.diagnostics.migration.blockers || []).length" class="visibility-public-risk" data-migration-blockers>冲突/阻断：{{ visibility.diagnostics.migration.blockers.join("；") }}</p>`,
    `      <ul v-if="visibilityMigrationLinks().length" data-migration-links><li v-for="(link, idx) in visibilityMigrationLinks()" :key="'mig-link-' + idx">{{ link.scope }}/{{ link.protocol }}：{{ link.oldUrl || "无" }} → {{ link.newUrl || "关闭/需重新确认" }} [{{ link.status }}]<span v-if="link.note">（{{ link.note }}）</span></li></ul>`,
    `      <ul v-if="(visibility.diagnostics.migration.warnings || []).length" data-migration-warnings><li v-for="(w, idx) in visibility.diagnostics.migration.warnings" :key="'mig-warn-' + idx">提示：{{ w }}</li></ul>`,
    `    </div>`,
    '  </fieldset>',
    '  <details class="visibility-support" ref="visibilitySupport">',
    '    <summary>风险、复核与恢复 · 待释放资源 {{ visibilityReservationsList().length }}</summary>',
    `  <fieldset class="visibility-fieldset" data-section="support"><legend>风险与恢复</legend>`,
    `    <p class="detail-hint">只读/不可写实例（未受管、孤儿、已删除等）不会出现在发布或私网编辑区，仅在此展示；写操作按不可变实例身份隔离，不会作用于同名重建的新实例。</p>`,
    `    <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" id="vis-support-error" data-vis-error="support" v-if="visibility.support.error">{{ visibility.support.error }} <button class="btn btn-sm btn-ghost" type="button" @click="visibilityReloadAll">刷新状态</button></p>`,
    `    <div class="visibility-support-row" v-if="visibilitySupportEntries().length" data-support-readonly>`,
    `      <p><strong>只读/不可写实例（{{ visibilitySupportEntries().length }}）</strong></p>`,
    `      <ul><li v-for="entry in visibilitySupportEntries()" :key="'support-' + entry.key" :data-support-instance="entry.key"><strong>{{ entry.inst.instanceId || entry.key }}</strong> <span class="cell-muted">{{ entry.inst.statusLabel || entry.inst.status || "状态未知" }}</span>；身份状态：{{ entry.inst.identityState || "未受管" }}<span v-if="entry.inst.orphan">（孤儿只读记录）</span>；{{ entry.inst.reason || "" }}<span v-if="entry.inst.possiblyPublic" class="visibility-public-risk">（可能仍公开）</span></li></ul>`,
    `    </div>`,
    `    <div class="visibility-support-row" v-if="visibilityWritablePublicRisks.length" data-support-public-risks>`,
    `      <p><strong>公网残留/未核实风险实例（{{ visibilityWritablePublicRisks.length }}）</strong></p>`,
    `      <ul><li v-for="inst in visibilityWritablePublicRisks" :key="'pubrisk-' + inst.instanceId" :data-support-public-risk="inst.instanceId"><strong>{{ inst.instanceId }}</strong> <span class="cell-muted">{{ inst.statusLabel || inst.status || "状态未知" }}</span>；{{ (inst.authorized && inst.authorized.public) ? "仍持有公网绑定（可在实例行撤回公网或停用出口）" : "公网授权已撤销，旧监听清理尚未核实（无需重复撤回配置，请核实旧监听关闭并结合下方受保护恢复/保留释放处理）" }}<span v-if="inst.reason">；{{ inst.reason }}</span><span class="visibility-public-risk">（可能仍公开）</span></li></ul>`,
    `    </div>`,
    `    <div class="visibility-support-row" v-if="visibilityHttpShareRisks.length" data-support-http-risks>`,
    `      <p><strong>HTTP 分享待核实/残留风险（{{ visibilityHttpShareRisks.length }}）</strong></p>`,
    `      <ul><li v-for="item in visibilityHttpShareRisks" :key="'share-risk-' + item.key" :data-support-http-risk="item.key"><strong>{{ item.instanceId }}</strong> · {{ item.label }} · 状态 {{ item.status }}<span v-if="item.risk">；{{ item.risk }}</span>；未核实链接不可复制 <button class="btn btn-sm" type="button" :data-open-share-risk="item.key" :disabled="visibilityActionsBlocked()" @click="visibilityOpenShareRisk(item.instanceId, item.scope)">{{ item.scope ? '打开私网设置处理' : '打开私网设置核对' }}</button></li></ul>`,
    `    </div>`,
    `    <div class="visibility-support-row" data-support-operator-row>`,
    `      <label>操作人/复核人 <input type="text" v-model="visibility.support.operator" data-support-operator :disabled="visibilityActionsBlocked()" aria-label="操作人或复核人" :aria-invalid="!!visibility.support.error" aria-describedby="vis-support-error" placeholder="必填：执行复核/恢复/释放的操作人" /></label>`,
    `      <label>原因/备注 <input type="text" v-model="visibility.support.reason" data-support-reason :disabled="visibilityActionsBlocked()" aria-label="原因或备注" :aria-invalid="!!visibility.support.error" aria-describedby="vis-support-error" placeholder="必填：恢复/释放原因或复核备注" /></label>`,
    `    </div>`,
    `    <div class="visibility-support-row" data-support-review>`,
    `      <p><strong>待复核实例（{{ visibilityReviewInstances().length }}）</strong></p>`,
    `      <p class="detail-hint" v-if="!visibilityReviewInstances().length">没有处于 review_required 的实例。</p>`,
    `      <div v-for="entry in visibilityReviewInstances()" :key="'review-' + entry.key" :data-review-instance="entry.inst.instanceId">`,
    `        <span><strong>{{ entry.inst.instanceId }}</strong> · 阶段 {{ entry.inst.operationStage }} · {{ visibilityInstanceMeta(entry.inst) }}</span> `,
    `        <button class="btn btn-sm btn-primary" type="button" :disabled="visibilityActionsBlocked() || visibilitySupportReviewBusy(entry.inst.instanceId)" @click="visibilityCompleteReview(entry.inst.instanceId)">{{ visibilitySupportReviewBusy(entry.inst.instanceId) ? "提交中…" : "完成复核并解除公网阻塞" }}</button>`,
    `      </div>`,
    `    </div>`,
    `    <div class="visibility-support-row" data-support-recover>`,
    `      <p><strong>受阻塞网关与恢复</strong>：{{ visibilityRecoveryText() }}</p>`,
    `      <label><input type="checkbox" v-model="visibility.support.recoverConfirmed" data-support-recover-confirm :disabled="visibilityActionsBlocked() || !visibilityHasBlockReuse()" aria-describedby="vis-support-error" /> 我已核实旧监听与运行路由状态，确认执行受保护恢复（不会自动恢复旧公网授权）</label> `,
    `      <button class="btn btn-sm btn-warn" type="button" :disabled="visibilityActionsBlocked() || !visibilityHasBlockReuse() || !visibility.support.recoverConfirmed || visibilitySupportRecoverBusy()" @click="visibilityRecoverBlocked">{{ visibilitySupportRecoverBusy() ? "恢复中…" : "受保护恢复受阻塞网关" }}</button>`,
    `    </div>`,
    `    <div class="visibility-support-row" data-support-reservations>`,
    `      <p><strong>待释放资源保留（{{ visibilityReservationsList().length }}）</strong></p>`,
    `      <p class="detail-hint" v-if="!visibilityReservationsList().length">当前没有活动资源保留记录。</p>`,
    `      <div v-for="row in visibilityReservationsList()" :key="row.key" :data-reservation-key="row.key" :data-reservation-port="row.port || ''">`,
    `        <span><strong>{{ row.instanceId || "未知实例" }}</strong> · <template v-if="row.alias && !row.port">旧别名保留 · 别名 {{ row.alias }}（不占用监听端口）</template><template v-else>{{ row.purpose || "未注明用途" }}<template v-if="row.kind && row.kind !== row.purpose"> · {{ row.kind }}</template> · {{ row.listenHost || "0.0.0.0" }}:{{ row.port || "未占用端口" }}<span v-if="row.alias"> · 别名 {{ row.alias }}</span> · {{ row.addressFamily }}</template> · 状态 {{ row.state }}</span> `,
    `        <label><input type="checkbox" :checked="visibilitySupportReleaseChecked(row.key)" @change="visibilityToggleReleaseConfirmed(row.key, $event.target.checked)" :disabled="visibilityActionsBlocked()" aria-describedby="vis-support-error" /> {{ (row.alias && !row.port) ? "已确认旧别名不再需要保留（释放后允许重新分配）" : "已核实监听已关闭、无活动连接且外部映射已移除" }}</label> `,
    `        <button class="btn btn-sm btn-danger" type="button" :disabled="visibilityActionsBlocked() || !visibilitySupportReleaseChecked(row.key) || visibilitySupportReleaseBusy(row.key)" @click="visibilityReleaseReservation(row)">{{ visibilitySupportReleaseBusy(row.key) ? "释放中…" : ((row.alias && !row.port) ? "释放旧别名" : "释放保留资源") }}</button>`,
    `      </div>`,
    `    </div>`,
    `  </fieldset>`,
    '  </details>',
    '  </template>',
    '  <template v-else-if="visibilityEditorTargets.length">',
    '  <template v-for="inst in visibilityEditorTargets" :key="inst.instanceIdentity || inst.instanceId">',
    '  <fieldset class="visibility-fieldset" data-section="instance-private" v-if="visibilityDialog.kind === \'private\'"><legend>允许访问的私网</legend>',
    '    <p class="detail-hint">可多选。取消全部勾选后仅保留本机访问和已有的公网授权。HTTPS 主入口继续有效，HTTP 分享仅用于非敏感演示。</p>',
    '    <div class="visibility-instance-row" :data-instance-id="inst.instanceId" data-instance-section="private">',
    '      <div><span class="cell-muted" data-private-source>{{ visibilityInstanceSourceText(inst) }}</span>；已授权私网：{{ ((inst.authorized && inst.authorized["private"]) || []).join(", ") || "无" }}；可用别名：{{ (inst.availableAliases || []).join(", ") || "无" }}</div>',
    '      <div class="detail-hint" v-if="inst.noRouteReason && !(inst.addressWarnings || []).length">无路由原因：{{ inst.noRouteReason }}</div>',
    '      <div class="visibility-defaults-row" data-private-defaults-row>',
    '        <button type="button" class="btn btn-sm" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityUseDefaults(inst.instanceId)">使用工作区默认值</button>',
    '        <span class="cell-muted">默认：{{ visibility.snapshot.applicationDefault.private.join(", ") || "仅本机" }}</span>',
    '      </div>',
    '      <div class="visibility-scope-rows" data-private-scope-rows>',
    '        <div class="visibility-scope-row" data-private-scope-row="lan">',
    '          <label class="visibility-scope-primary"><input type="checkbox" :checked="hasVisibilityPrivate(inst.instanceId, \'lan\')" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-invalid="!!visibility.instancePrivateError[inst.instanceId]" :aria-describedby="\'vis-private-error-\' + inst.instanceId" @change="visibilityToggleInstancePrivate(inst.instanceId, \'lan\', $event.target.checked)" /> LAN</label>',
    `          <label v-if="hasVisibilityPrivate(inst.instanceId, 'lan') || hasVisibilityHttpShare(inst.instanceId, 'lan')" class="visibility-http-share-label"><input type="checkbox" :data-http-share="'lan'" :checked="hasVisibilityHttpShare(inst.instanceId, 'lan')" :disabled="!visibilityShareScopeEnabled(inst, 'lan')" @change="visibilityToggleInstanceHttpShare(inst.instanceId, 'lan', $event.target.checked)" /> 局域网额外开启 HTTP 分享</label>`,
    `          <p class="detail-hint visibility-scope-hint" v-if="(hasVisibilityPrivate(inst.instanceId, 'lan') || hasVisibilityHttpShare(inst.instanceId, 'lan')) && visibilityShareScopeHint(inst, 'lan')" data-http-share-hint="lan">LAN HTTP：{{ visibilityShareScopeHint(inst, 'lan') }}</p>`,
    '        </div>',
    '        <div class="visibility-scope-row" data-private-scope-row="tailscale">',
    '          <label class="visibility-scope-primary"><input type="checkbox" :checked="hasVisibilityPrivate(inst.instanceId, \'tailscale\')" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-invalid="!!visibility.instancePrivateError[inst.instanceId]" :aria-describedby="\'vis-private-error-\' + inst.instanceId" @change="visibilityToggleInstancePrivate(inst.instanceId, \'tailscale\', $event.target.checked)" /> Tailscale</label>',
    `          <label v-if="hasVisibilityPrivate(inst.instanceId, 'tailscale') || hasVisibilityHttpShare(inst.instanceId, 'tailscale')" class="visibility-http-share-label"><input type="checkbox" :data-http-share="'tailscale'" :checked="hasVisibilityHttpShare(inst.instanceId, 'tailscale')" :disabled="!visibilityShareScopeEnabled(inst, 'tailscale')" @change="visibilityToggleInstanceHttpShare(inst.instanceId, 'tailscale', $event.target.checked)" /> Tailscale 额外开启 HTTP 分享</label>`,
    `          <p class="detail-hint visibility-scope-hint" v-if="(hasVisibilityPrivate(inst.instanceId, 'tailscale') || hasVisibilityHttpShare(inst.instanceId, 'tailscale')) && visibilityShareScopeHint(inst, 'tailscale')" data-http-share-hint="tailscale">Tailscale HTTP：{{ visibilityShareScopeHint(inst, 'tailscale') }}</p>`,
    '        </div>',
    '      </div>',
    `      <p class="detail-hint" v-if="!visibilityHttpShareSupported()" data-http-share-unsupported>当前版本不支持 HTTP 分享；已开启的分享仍可关闭或进入风险恢复。</p>`,
    '      <label class="visibility-networks">实例 LAN 网段 <input type="text" v-model="visibility.instanceLanNetworks[inst.instanceId]" @input="visibilityInstancePrivateChanged(inst.instanceId)" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" placeholder="留空表示不使用 LAN 网段（显式清空）；逗号分隔 CIDR" :aria-label="\'实例 \' + inst.instanceId + \' 实例 LAN 网段\'" :aria-invalid="!!visibility.instancePrivateError[inst.instanceId]" :aria-describedby="\'vis-private-error-\' + inst.instanceId" /></label>',
    '      <div class="visibility-share-links" data-share-links>',
    `        <p v-if="hasVisibilityPrivate(inst.instanceId, 'lan')" data-primary-https="lan"><strong>{{ visibilityPrimaryLabel(inst, 'lan') }}</strong>：<template v-if="visibilityPrimaryHttpsUrl(inst, 'lan')"><a :href="visibilityPrimaryHttpsUrl(inst, 'lan')" target="_blank" rel="noopener">{{ visibilityPrimaryHttpsUrl(inst, 'lan') }}</a> <button class="btn btn-sm" type="button" @click="visibilityCopyDetailUrl(visibilityPrimaryHttpsUrl(inst, 'lan'), visibilityPrimaryCopyLabel(inst, 'lan'))">复制</button></template><span v-else class="cell-muted">HTTPS 入口待核实</span></p>`,
    `        <p v-if="hasVisibilityPrivate(inst.instanceId, 'tailscale')" data-primary-https="tailscale"><strong>{{ visibilityPrimaryLabel(inst, 'tailscale') }}</strong>：<template v-if="visibilityPrimaryHttpsUrl(inst, 'tailscale')"><a :href="visibilityPrimaryHttpsUrl(inst, 'tailscale')" target="_blank" rel="noopener">{{ visibilityPrimaryHttpsUrl(inst, 'tailscale') }}</a> <button class="btn btn-sm" type="button" @click="visibilityCopyDetailUrl(visibilityPrimaryHttpsUrl(inst, 'tailscale'), visibilityPrimaryCopyLabel(inst, 'tailscale'))">复制</button></template><span v-else class="cell-muted">HTTPS 入口待核实</span></p>`,
    `        <div v-for="info in visibilityShareInfos(inst)" :key="'share-info-' + info.scope" class="visibility-share-info" :data-http-share-info="info.scope">`,
    `          <span class="network-badge network-badge-http">{{ info.label }}</span>`,
    `          <template v-if="info.verified && info.url"><a :href="info.url" target="_blank" rel="noopener">{{ info.url }}</a> <button class="btn btn-sm" type="button" data-copy-http :data-scope="info.scope" :disabled="visibilityActionsBlocked()" @click="visibilityCopyShareUrl(inst.instanceId, info.scope)">复制</button></template>`,
    `          <template v-else-if="info.inactive && info.authorized && !info.risk"><span class="cell-muted">已授权，实例已停止（启动后恢复）</span></template>`,
    `          <template v-else-if="info.authorized"><span class="cell-muted">已授权，入口待核实（不可复制）<template v-if="info.risk">：{{ info.risk }}</template></span></template>`,
    `          <template v-else-if="info.risk"><span class="visibility-public-risk">未授权的残留风险（不可复制）：{{ info.risk }}</span> <button class="btn btn-sm btn-warn" type="button" data-clean-http :data-scope="info.scope" :disabled="visibilityPrivatePreviewDisabled(inst)" @click="visibilityPreviewInstancePrivate(inst.instanceId)">预览清理残留</button></template>`,
    `          <template v-else><span class="cell-muted">尚未开启，确认应用后生效</span></template>`,
    `          <button v-if="info.authorized" class="btn btn-sm btn-warn" type="button" data-close-http :data-scope="info.scope" :disabled="visibilityActionsBlocked() || visibility.instancePrivateSubmitting[inst.instanceId]" @click="visibilityCloseShareDraft(inst.instanceId, info.scope)">关闭分享</button>`,
    `        </div>`,
    '      </div>',
    '      <button class="btn btn-sm" type="button" :disabled="visibilityPrivatePreviewDisabled(inst)" @click="visibilityPreviewInstancePrivate(inst.instanceId)">预览私网变更</button>',
    '      <button class="btn btn-sm btn-primary" type="button" :disabled="visibilityPrivateApplyDisabled(inst)" @click="visibilityApplyInstancePrivate(inst.instanceId)">确认应用私网变更</button>',
    `      <button class="btn btn-sm btn-primary" type="button" v-for="scope in visibilityPreviewCopyScopes(inst.instanceId)" :key="'apply-copy-' + scope" data-http-share-apply-copy :data-scope="scope" :disabled="visibilityPrivateApplyDisabled(inst)" @click="visibilityApplyInstancePrivate(inst.instanceId, scope)">确认开启并复制 {{ scope === "tailscale" ? "Tailscale" : "LAN" }} HTTP 链接</button>`,
    '      <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.instancePrivatePreview[inst.instanceId]" @click="visibilityCancelInstancePrivate(inst.instanceId)">取消预览</button>',
    '      <div class="visibility-preview" v-if="visibility.instancePrivatePreview[inst.instanceId]">',
    '        <p v-if="visibility.instancePrivatePreview[inst.instanceId].blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.instancePrivatePreview[inst.instanceId].blocked_reasons || visibility.instancePrivatePreview[inst.instanceId].blockedReasons || []).join("；") || "当前变更被阻止" }}</p>',
    '        <p>确认摘要：<code class="visibility-digest">{{ visibility.instancePrivatePreview[inst.instanceId].confirmation_digest || visibility.instancePrivatePreview[inst.instanceId].confirmationDigest }}</code>；变更：新增 {{ (visibility.instancePrivatePreview[inst.instanceId].added || []).length }} / 撤销 {{ (visibility.instancePrivatePreview[inst.instanceId].removed || []).length }}；已变更：{{ visibility.instancePrivatePreview[inst.instanceId].changed === false ? "否（无需应用）" : "是" }}；需要确认：{{ visibility.instancePrivatePreview[inst.instanceId].requires_confirmation ? "是" : "否" }}</p>',
    '        <p v-if="(visibility.instancePrivatePreview[inst.instanceId].added || []).length">新增入口：{{ visibilityEntryList(visibility.instancePrivatePreview[inst.instanceId].added) }}</p>',
    '        <p v-if="(visibility.instancePrivatePreview[inst.instanceId].removed || []).length">撤销入口：{{ visibilityEntryList(visibility.instancePrivatePreview[inst.instanceId].removed) }}</p>',
    `        <p v-if="visibilitySharePreviewRemoved(visibility.instancePrivatePreview[inst.instanceId]).length" class="visibility-public-risk" data-share-close-warning>关闭后下列旧 HTTP 链接将失效：{{ visibilityShareRemovedText(visibility.instancePrivatePreview[inst.instanceId].removed) }}；HTTPS 主入口保留。</p>`,
    `        <p v-if="visibility.instancePrivatePreview[inst.instanceId].effectiveMismatch || (visibility.instancePrivatePreview[inst.instanceId].repair_actions || []).length">核实修复：{{ (visibility.instancePrivatePreview[inst.instanceId].effectiveMismatchReasons || []).join("；") || "存在未核实的运行路由差异" }}<span v-if="(visibility.instancePrivatePreview[inst.instanceId].repair_actions || []).length">；{{ visibility.instancePrivatePreview[inst.instanceId].repair_actions.join("；") }}</span></p>`,
    '        <p v-if="visibility.instancePrivatePreview[inst.instanceId].current_public_binding">当前公网授权保持不变（不随私网变更撤回）：{{ visibilityEntryList([{kind: "public", mode: visibility.instancePrivatePreview[inst.instanceId].current_public_binding.mode, listen_host: visibility.instancePrivatePreview[inst.instanceId].current_public_binding.listen_host, listen_port: visibility.instancePrivatePreview[inst.instanceId].current_public_binding.listen_port}]) }}</p>',
    '        <p>LAN 网段：当前 {{ (visibility.instancePrivatePreview[inst.instanceId].current_lan_networks || []).join(", ") || "无" }} → 目标 {{ (visibility.instancePrivatePreview[inst.instanceId].target_lan_networks || []).join(", ") || "无" }}</p>',
    '      </div>',
    '      <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" :id="\'vis-private-error-\' + inst.instanceId" :data-vis-error="\'instance-private:\' + inst.instanceId" v-if="visibility.instancePrivateError[inst.instanceId]">{{ visibility.instancePrivateError[inst.instanceId] }}</p>',
    '      <ul class="visibility-recommended" v-if="(inst.recommendedUrls || []).length" aria-label="可用访问地址"><li v-for="u in inst.recommendedUrls" :key="u.kind + u.url">{{ u.kind }}：{{ u.url }}<span v-if="u.note">（{{ u.note }}）</span></li></ul>',
    '      <p class="detail-hint" v-for="w in (inst.addressWarnings || [])" :key="w">地址提示：{{ w }}</p>',
    '    </div>',
    '  </fieldset>',
    '  <fieldset class="visibility-fieldset" data-section="instance-public" v-else><legend>公网接入与授权</legend>',
    `    <p v-if="visibilityDialog.kind === 'revoke'" class="detail-hint">只能撤回原有公网绑定。撤回不会改变私网授权。</p>`,
    '    <p v-else class="detail-hint">先选择接入方式，再自检、预览并确认。撤回公网会保留私网授权。</p>',
    '    <div class="visibility-instance-row" :data-instance-id="inst.instanceId" data-instance-section="public">',
    '      <div class="cell-muted" v-if="inst.reason">{{ inst.reason }}</div>',
    '      <div class="detail-hint" data-public-authorized>已授权公网绑定（配置目标）：{{ visibilityPublicBindingText(inst) }}；{{ visibilityRuntimeStateText(inst) }}</div>',
    `      <template v-if="visibilityDialog.kind === 'public' && visibility.outletEnabled">`,
    '      <label>接入方式 <select v-model="visibility.instanceMode[inst.instanceId]" @change="visibilityInvalidateInstancePublic(inst.instanceId)" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-label="\'实例 \' + inst.instanceId + \' 公网接入方式\'" :aria-invalid="!!visibility.instanceError[inst.instanceId]" :aria-describedby="\'vis-public-error-\' + inst.instanceId"><option value="">请选择接入方式</option><option value="loopback">loopback（仅回环，供自带代理/隧道回源）</option><option value="direct">direct（直接对外监听）</option></select></label>',
    '      <template v-if="visibility.instanceMode[inst.instanceId]">',
    '        <input type="text" v-model="visibility.instanceHost[inst.instanceId]" @input="visibilityInvalidateInstancePublic(inst.instanceId)" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :placeholder="visibility.instanceMode[inst.instanceId] === \'loopback\' ? \'回环地址，如 127.0.0.1\' : \'明确非回环地址，如 203.0.113.10（禁止通配）\'" :aria-label="\'实例 \' + inst.instanceId + \' 公网监听地址\'" :aria-invalid="!!visibility.instanceError[inst.instanceId]" :aria-describedby="\'vis-public-error-\' + inst.instanceId" />',
    '        <input type="number" min="1" max="65535" step="1" v-model.number="visibility.instancePort[inst.instanceId]" @input="visibilityInvalidateInstancePublic(inst.instanceId)" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" placeholder="网关专用端口" :aria-label="\'实例 \' + inst.instanceId + \' 公网监听端口\'" :aria-invalid="!!visibility.instanceError[inst.instanceId]" :aria-describedby="\'vis-public-error-\' + inst.instanceId" />',
    '        <label>地址族 <select v-model="visibility.instanceAddressFamily[inst.instanceId]" @change="visibilityInvalidateInstancePublic(inst.instanceId)" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" :aria-label="\'实例 \' + inst.instanceId + \' 公网监听地址族\'"><option value="">自动（按地址判断）</option><option value="ipv4">IPv4</option><option value="ipv6">IPv6</option></select></label>',
    '        <span class="detail-hint" v-if="visibility.instanceMode[inst.instanceId] === \'direct\'">实际协议：http；对外监听由地址与端口决定，不隐式增加 IPv6/全网卡，不宣称公网必达或可信证书</span>',
    '        <span class="detail-hint" v-else>仅在指定回环地址监听；不是互联网链接，代理缺失不会转为直接对外</span>',
    '      </template>',
    '      <div class="visibility-actions">',
    '      <button class="btn btn-sm" type="button" :disabled="visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreflight(inst.instanceId)">公开前自检</button>',
    '      <button class="btn btn-sm" type="button" :disabled="visibility.instancePublicSubmitting[inst.instanceId] || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreviewInstance(inst.instanceId)">预览公网发布/切换</button>',
    '      <button class="btn btn-sm btn-primary" type="button" :disabled="!visibility.instancePreview[inst.instanceId] || !!(visibility.instancePreview[inst.instanceId] && (visibility.instancePreview[inst.instanceId].blocked || visibility.instancePreview[inst.instanceId].changed === false)) || visibility.instancePublicSubmitting[inst.instanceId] || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityApplyInstance(inst.instanceId)">确认应用公网发布</button>',
    '      <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.instancePreview[inst.instanceId]" @click="visibilityCancelInstancePublic(inst.instanceId)">取消预览</button>',
    '      </div>',
    '      <div class="visibility-preview" v-if="visibility.preflight[inst.instanceId]">',
    '        <p>公开前自检（全部通过：{{ visibility.preflight[inst.instanceId].allPassed ? "是" : "否，未知项不会默认通过" }}）</p>',
    '        <ul><li v-for="chk in visibility.preflight[inst.instanceId].checks" :key="chk.name">{{ chk.name }}：{{ chk.status }} — {{ chk.message }}</li></ul>',
    '      </div>',
    '      <div class="visibility-preview" v-if="visibility.instancePreview[inst.instanceId]">',
    '        <p v-if="visibility.instancePreview[inst.instanceId].blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.instancePreview[inst.instanceId].blocked_reasons || visibility.instancePreview[inst.instanceId].blockedReasons || []).join("；") || "当前变更被阻止" }}</p>',
    '        <p>确认摘要：<code class="visibility-digest">{{ visibility.instancePreview[inst.instanceId].confirmation_digest || visibility.instancePreview[inst.instanceId].confirmationDigest }}</code>；已变更：{{ visibility.instancePreview[inst.instanceId].changed === false ? "否（无需应用）" : "是" }}；需要确认：{{ visibility.instancePreview[inst.instanceId].requires_confirmation ? "是" : "否" }}；目标方式：{{ visibility.instancePreview[inst.instanceId].mode }}</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].mode === \'direct\'">实际协议：{{ visibility.instancePreview[inst.instanceId].protocol }}；对外监听：{{ visibility.instancePreview[inst.instanceId].listen_host }}:{{ visibility.instancePreview[inst.instanceId].listen_port }}（{{ visibility.instancePreview[inst.instanceId].address_family }}）</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].warnings && visibility.instancePreview[inst.instanceId].warnings.length">提示：{{ visibility.instancePreview[inst.instanceId].warnings.join("；") }}</p>',
    '        <p v-if="visibility.instancePreview[inst.instanceId].loopback_guide">回源地址（仅回环，不是互联网链接）：<code>{{ visibility.instancePreview[inst.instanceId].loopback_guide.origin }}</code> <button class="btn btn-sm" type="button" @click="visibilityCopyLoopback(inst.instanceId)">复制回源地址</button></p>',
    '        <ul v-if="visibility.instancePreview[inst.instanceId].security_checks"><li v-for="chk in visibility.instancePreview[inst.instanceId].security_checks" :key="chk.name">{{ chk.name }}：{{ chk.status }} — {{ chk.message }}</li></ul>',
    '      </div>',
    '      </template>',
    '      <div class="visibility-actions" v-if="(inst.authorized && inst.authorized.public) || inst.possiblyPublic || visibility.revokePreview[inst.instanceId]">',
    '      <button class="btn btn-sm btn-warn" type="button" :disabled="visibility.instanceRevokeSubmitting[inst.instanceId] || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityPreviewRevoke(inst.instanceId)">{{ (inst.authorized && inst.authorized.public) || inst.possiblyPublic ? "重试/重新预览撤回公网" : "预览单独撤回公网" }}</button>',
    '      <button class="btn btn-sm btn-danger" type="button" :disabled="!visibility.revokePreview[inst.instanceId] || !!(visibility.revokePreview[inst.instanceId] && (visibility.revokePreview[inst.instanceId].blocked || visibility.revokePreview[inst.instanceId].changed === false)) || visibility.instanceRevokeSubmitting[inst.instanceId] || visibilityGatewayRestricted() || visibilityActionsBlocked()" @click="visibilityApplyRevoke(inst.instanceId)">确认只撤回公网</button>',
    '      <button class="btn btn-sm btn-ghost" type="button" v-if="visibility.revokePreview[inst.instanceId]" @click="visibilityCancelRevoke(inst.instanceId)">取消预览</button>',
    '      </div>',
      '      <div class="visibility-preview" v-if="visibility.revokePreview[inst.instanceId]" data-revoke-preview>',
    '        <p>撤回预览：当前公网绑定：{{ visibilityPublicBindingText(inst) }}；已变更：{{ visibility.revokePreview[inst.instanceId].changed === false ? (inst.possiblyPublic ? "否（公网授权已撤销，无需重复撤回配置；旧监听清理尚未核实，请核实监听并在风险与恢复区处理）" : "否（当前未公开公网，无需撤回）") : "是" }}；确认摘要：<code class="visibility-digest">{{ visibility.revokePreview[inst.instanceId].confirmation_digest || visibility.revokePreview[inst.instanceId].confirmationDigest }}</code></p>',
    '        <p v-if="visibility.revokePreview[inst.instanceId].blocked" class="visibility-public-risk">阻塞原因：{{ (visibility.revokePreview[inst.instanceId].blocked_reasons || visibility.revokePreview[inst.instanceId].blockedReasons || []).join("；") || "当前撤回被阻止" }}</p>',
    '        <p v-if="(visibility.revokePreview[inst.instanceId].removed || []).length">将撤销入口：{{ visibilityEntryList(visibility.revokePreview[inst.instanceId].removed) }}</p>',
    '        <p>撤回公网后保留既有私网授权；旧端口/别名进入保留用于清理核实。</p>',
    '      </div>',
    '      <p class="detail-hint" v-if="visibilityLoopbackOrigin(inst.instanceId)" data-loopback-guide>回源地址（仅回环，不是互联网链接）：<code>{{ visibilityLoopbackOrigin(inst.instanceId) }}</code> <button class="btn btn-sm" type="button" @click="visibilityCopyLoopback(inst.instanceId)">复制回源地址</button></p>',
    '      <p class="path-alias-error" role="alert" aria-live="polite" tabindex="-1" :id="\'vis-public-error-\' + inst.instanceId" :data-vis-error="\'instance-public:\' + inst.instanceId" v-if="visibility.instanceError[inst.instanceId]">{{ visibility.instanceError[inst.instanceId] }} <button class="btn btn-sm btn-ghost" type="button" @click="visibilityReloadAll">刷新状态并重试</button></p>',
    '      <p class="visibility-public-risk" v-if="inst.possiblyPublic && inst.status !== \'effective\'" role="alert">可能仍公开：{{ inst.reason || ((inst.authorized && inst.authorized.public) ? "公网入口清理尚未核实，请重试撤回或刷新状态" : "公网授权已撤销但旧监听清理尚未核实，请核实旧监听并在「风险与恢复」中处理") }} <button v-if="!(inst.authorized && inst.authorized.public)" class="btn btn-sm" type="button" data-open-risks-from-instance @click="openVisibilityRisks($event)">前往风险与恢复</button></p>',
    '    </div>',
    '  </fieldset>',
    '  </template>',
    '  </template>',
    `  <p role="alert" v-else-if="visibilityDialog.kind !== 'workspace'">实例或工作区公网出口已变更，请关闭后从实例列表重新进入。</p>`,
    '  </div>',
    '  <div class="toast" role="status" v-if="toastState.show" :class="toastState.kind ? \'toast-\' + toastState.kind : \'\'">{{ toastState.msg }}</div>',
    '</dialog>',
    '<section class="panel">',
    '  <div class="panel-head">',
    "    <h2>实例</h2>",
    '    <div class="filter">',
    '      <input type="search" class="filter-input" placeholder="搜索名称 / ID / 技术栈…" autocomplete="off" aria-label="搜索实例" v-model="filters.search" />',
    '      <select class="filter-select" title="按状态筛选" aria-label="按状态筛选" v-model="filters.status">',
    '        <option value="">全部状态</option>',
    '        <option value="running">运行中</option><option value="degraded">降级运行</option>',
    '        <option value="stopped">已停止</option><option value="pending">待识别</option>',
    '        <option value="queued">排队中</option><option value="starting">启动中</option>',
    '        <option value="stopping">停止中</option><option value="restarting">重启中</option>',
    '        <option value="building">构建中</option><option value="rebuilding">重建中</option>',
    '        <option value="updating">更新中</option><option value="verifying">验证中</option>',
    '        <option value="cancelling">取消中</option><option value="cancelled">已取消</option>',
    '        <option value="failed">失败</option>',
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
    '  <div class="address-picker address-picker-narrow" v-if="compactTable" @mouseenter="onAddressHeaderEnter($event)" @mouseleave="onAddressHeaderLeave">',
    '    <span class="address-picker-title">访问地址</span>',
    '    <span class="address-modes" role="radiogroup" aria-label="显示哪种访问地址">',
    `      <label><input type="radio" name="address-mode" value="lan" :checked="addressMode === 'lan'" @change="selectAddressMode('lan', $event)"><span class="address-mode-option address-mode-lan">局域网</span></label>`,
    `      <label><input type="radio" name="address-mode" value="tailscale" :checked="addressMode === 'tailscale'" @change="selectAddressMode('tailscale', $event)"><span class="address-mode-option address-mode-ts">Tailscale</span></label>`,
    `      <label><input type="radio" name="address-mode" value="public" :checked="addressMode === 'public'" @change="selectAddressMode('public', $event)"><span class="address-mode-option address-mode-pub">公网</span></label>`,
    '    </span>',
    '  </div>',
    '  <div class="table-wrap" ref="tableWrap">',
    '    <table class="instances">',
    '      <thead>',
    '        <tr v-if="compactTable">',
    '          <th>名称</th><th>状态</th><th>形态</th><th>族</th><th>运行层</th><th>技术栈</th><th>访问地址</th><th>浏览量</th><th>更新时间</th><th class="col-ops">操作</th>',
    '        </tr>',
    '        <tr v-else>',
    '          <th>名称</th><th>状态</th><th>形态</th><th>族</th><th>运行层</th><th>技术栈</th><th>网络范围</th>',
    '          <th class="th-address" @mouseenter="onAddressHeaderEnter($event)" @mouseleave="onAddressHeaderLeave"><div class="address-picker"><span class="th-address-label">访问地址</span>',
    '            <span class="address-modes" role="radiogroup" aria-label="显示哪种访问地址">',
    `              <label><input type="radio" name="address-mode" value="lan" :checked="addressMode === 'lan'" @change="selectAddressMode('lan', $event)"><span class="address-mode-option address-mode-lan">局域网</span></label>`,
    `              <label><input type="radio" name="address-mode" value="tailscale" :checked="addressMode === 'tailscale'" @change="selectAddressMode('tailscale', $event)"><span class="address-mode-option address-mode-ts">Tailscale</span></label>`,
    `              <label><input type="radio" name="address-mode" value="public" :checked="addressMode === 'public'" @change="selectAddressMode('public', $event)"><span class="address-mode-option address-mode-pub">公网</span></label>`,
    '            </span>',
    '          </div></th>',
    '          <th>浏览量</th><th>更新时间</th><th class="col-ops">操作</th>',
    '        </tr>',
    '      </thead>',
    '      <tbody v-html="tbodyHtml" @click="onTableClick"></tbody>',
    '    </table>',
    '  </div>',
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
    '<div class="modal token-modal" :hidden="!needToken" role="dialog" aria-modal="true" aria-labelledby="token-dialog-title">',
    '  <div class="token-box">',
    '    <div class="modal-header token-header">',
    '      <h2 id="token-dialog-title">需要 API token</h2>',
    '      <button class="btn btn-ghost token-close-btn" type="button" title="关闭" aria-label="关闭 token 输入" @click="closeTokenDialog">✕</button>',
    '    </div>',
    '    <p>请输入管理页 token（可用 <code>lwa manager token</code> 查看，或见 <code>lwa manager on</code> / <code>lwa manager start</code> 输出；本机 127.0.0.1 仅读取免 token，修改/控制操作需要 token）：</p>',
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
    '    <p class="path-alias-hint">设置后可通过网关统一入口（如 <code>https://&lt;LAN-IP&gt;:17843/&lt;slug&gt;/</code>，或已开启的私网 HTTP 分享入口）访问（Caddy 模式）。</p>',
    '    <label class="path-alias-field"><span>别名 slug</span>',
    '      <input type="text" placeholder="my-app-demo" autocomplete="off" spellcheck="false" v-model="pathAlias.value" @keydown.enter="savePathAlias" /></label>',
    '    <label class="path-alias-field path-alias-checkbox">',
    '      <input type="checkbox" v-model="pathAlias.skipCompatCheck" />',
    '      <span>跳过兼容检查（跳过入口静态资源守卫与活验证；用于确认已按 <code>/{slug}/</code> 构建，或已开启别名跟随、保存后自动触发「重建」的场景）</span></label>',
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
    '            <td>{{ statusLabel(resolveInstanceStatus(i)) }}</td>',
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
    '<div class="visibility-manual-copy visibility-manual-copy-floating" v-if="visibility.shareManual.show && !visibilityDialog" data-manual-copy-global role="alert">',
    '  <label>{{ visibility.shareManual.label || "链接" }} 复制失败，请手动选择复制：<input type="text" readonly :value="visibility.shareManual.url" @focus="$event.target.select()" aria-label="手动复制地址" /></label>',
    '  <button class="btn btn-sm btn-ghost" type="button" @click="visibilityDismissManualCopy">关闭提示</button>',
    '</div>',
    '<div class="toast" role="status" aria-live="polite" aria-atomic="true" :hidden="!toastState.show || !!visibilityDialog" :class="toastState.kind ? \'toast toast-\' + toastState.kind : \'toast\'">{{ toastState.msg }}</div>',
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
