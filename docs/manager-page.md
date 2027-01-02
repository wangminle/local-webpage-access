# 管理页说明

默认用 `lwa manager on` 后台启动管理页（`lwa init` 在 `managerEnabled=true` 时也会自动拉起）。
需要前台调试时可用 `lwa manager start`。
管理页由 FastAPI 后端（`src/local_webpage_access/manager_api.py`）与单页前端
（`src/local_webpage_access/manager_static/`：Vue 3 + `boot.js` / `helpers.js` / vendored Vue）组成。

## 启动

```bash
lwa manager on          # 推荐：后台启动（默认流程）
lwa manager status      # 查看是否在跑
lwa manager logs        # 查看管理页运行时日志（logs/manager.log）
lwa manager off         # 停止
# 前台调试（Ctrl+C 退出）：
# lwa manager start
```

* 新工作区模板默认仅回环监听 `127.0.0.1:17800`（`local-web.yml` 写入 `managerHost: 127.0.0.1`）；旧模型/旧工作区才可能保留 `0.0.0.0:17800` 的通配明文监听。新模型远程管理需显式设置管理面范围（`lan` / `tailscale`）、启用内部 HTTPS，并通过允许的来源/网段访问，同时携带当前 token。
* **旧工作区只读提示**：未启用可见范围新模型的旧工作区，管理页顶部会显示旧工作区提示条（`data-legacy-banner`）："当前是旧工作区（未启用可见范围新模型），不提供可编辑配置。请先运行 `lwa workspace visibility-migrate-preview` 预览迁移，再执行 `lwa workspace visibility-migrate-apply` 切换。"
* **本机读免 token、写必须带 token**：浏览器打开 http://127.0.0.1:17800/ 即可查看（IMP-003）；本机 `GET`/`HEAD`/`OPTIONS` 免 token，但**任何写操作**（POST/PATCH/…）都必须携带有效管理 token（`Authorization: Bearer <token>` 或 `X-LWA-Token`）。服务端不再信任可伪造的 `Origin` / `Sec-Fetch-Site` 自报头，缺少 token 的回环写请求返回 403 `csrf_forbidden`；管理页首次写操作会提示输入 token（也可用 `http://127.0.0.1:17800/?token=<token>` 打开一次）。
* 从局域网 IP 访问时（无论旧模型明文端口还是新模型经内部 HTTPS 网关）仍须先通过管理面来源/网段限制并携带 token；管理静态页面与基础健康响应可在允许来源内免 token 加载，但业务读写 API 必须 token（详见安全边界）。token 写入工作区 `run/manager-token.json`（权限 `0600`）；
  `lwa manager on` / `lwa manager start` 首次启动会生成并**仅在终端打印**（不会写入
  `logs/lwa.log` / `logs/manager.log`），例如：

  ```
  token：ab12cd34-...
  本机：http://127.0.0.1:17800/
  ```

* 也可事后查阅 `run/manager-token.json`。重置：删除该文件后重启管理页。
* 页眉使用 `manager_static/logo.svg`；浏览器标签栏图标为 `favicon.png`。

## 局域网 / Tailscale / 公网地址视图

实例表头「访问地址」同时显示 **局域网 ⎮ Tailscale ⎮ 公网** 三个单选项（窄屏时移到表格上方）。不再在表头下方占用常驻说明行；鼠标在「访问地址」表头区域悬停 3 秒以上会自动弹出 Toast 提示「只切换本列地址显示，不修改实例访问权限；修改权限请点『网络范围』列按钮」，移开即消失。默认显示局域网；点击已选项不会翻转，键盘 Tab 进入后用方向键切换。切换只更改前端显示，不发起探测、刷新、预览、写入或发布请求；搜索、筛选、滚动位置和已打开详情保持不变，私网设置弹窗仍列出该实例全部已核实入口，详情抽屉随视图同步更新。

新工作区按实例显示对应入口的完整地址。LAN 和 Tailscale 的端口可能不同，公网协议与端口亦独立显示，未核实的入口不显示链接；切换显示不会修改授权或监听。

每个实例的地址按三步判断：

1. 切换到 Tailscale 时，宿主 Tailscale 缓存（`/api/network-context`）须可用且未过期。
2. 实例授权快照（`/api/visibility` 的 `authorized.private` / `authorized.public`）包含当前范围；列表授权数组为空（例如服务停止）不等于未授权。
3. 私网入口须与同一快照 `recommendedUrls` 中对应范围的入口一致。公网直连须已启用出口并有已核实的直连地址。

各状态显示如下：

- **可能仍公开**　若公网授权已撤销但旧监听尚未确认清理，隐藏旧地址并提示「可能仍公开」；授权已撤销时无需重复撤回配置。可写实例可在公网弹窗点击「前往风险与恢复」，核实旧监听后使用受保护恢复或保留释放指引。只读或网关受限时，请直接进入「网络设置」查看「风险与恢复」。仍持有公网绑定的实例按当前出口状态使用「公网发布」内的撤回流程或独立「撤回公网」。
- 明确未授权：灰字「未授权局域网」「未授权 Tailscale」或「未授权公网」，提示可在本行「私网设置」或「公网发布」中开启。
- 公网回环回源（`loopback`）：显示不可点击的「回环回源」及本机回源地址说明（仅供自有代理/隧道使用，绝不渲染为公网可直达链接）。
- 已授权但宿主缓存失效、出口已停用、服务停止或入口尚未核实：显示「地址待核实」「出口已停用，待核实」或「已授权，地址待核实」，不展示上一轮地址，详情中给出后端原因。
- 已核实：按浅灰标签 + 冒号 + 紧凑地址逐行排布，每条已核实链接右侧自带图标复制按钮（复制成功切换绿色 `✓` 约 1.6 秒后还原；剪贴板不可用时弹出可手动复制框）：
  - 局域网视图依次显示 `本机`（链接文字仅显示端口号，有容器端口映射时在端口号后用浅灰括号附注 `（映射 8000→18004）`，点击复制仅复制纯 `http://127.0.0.1:<port>/` 而不含括号注释）、`LAN-HTTPS` / `LAN-HTTP`（有路径别名时仅显示 `/<alias>/`，无别名专口显示端口号，实际跳转完整 URL）、以及按需出现的 `LAN-HTTP` 分享行（仅在开启或存在残留 HTTP 分享时显示，不加冗余「明文」或「端口 xxx」字样）；
  - Tailscale 视图隐藏本机、LAN、WSL 宿主候选和其他范围的别名，依次显示 `TS-HTTPS` / `TS-HTTP` 及按需出现的 `TS-HTTP` 分享行；
  - 公网视图显示 `公网-HTTP` / `公网-HTTPS`（直连显示主机与端口）或 `公网`（回环回源 / 未授权说明）。
  - 仅当当前入口路径匹配配置的别名时，在最后一行显示「推荐」与别名守卫结果，不生成 `//` 伪别名。
- 列表与详情使用同一列表行的私网字段和同一份可见范围快照核实入口；两侧私网字段暂时不一致时隐藏链接「权限待核实」，等待刷新完成，不保留详情中的旧地址。
- 首次请求进行中显示「读取中」。加载失败、快照失效、版本不兼容或身份无法确认时，徽章显示「待核实」，地址显示「权限待核实」，可在「网络设置」中刷新状态，不推断「仅本机」，也不回退旧模型主机名替换。
- 仅当快照明确为 `legacy` 的旧工作区沿用主机名替换，保留原协议、端口、路径和 IPv6 格式。

宽屏（实例表容器宽度 ≥ 900px）时表格沿用「基础与技术方案 → 网络范围 → 访问地址 → 统计与操作」顺序，移除「期望」「资源」与独立「端口」列（端口与映射详情保留在实例详情抽屉，容器端口映射同步以浅灰括号并入访问地址本机行），依次为「名称、状态、形态、族、运行层、技术栈、网络范围、访问地址、浏览量、更新时间、操作」，共 11 列；「网络范围」列保持原有宽度并显示授权徽章与「私网设置」「公网发布」按钮，移除独立「端口」列腾出的宽度平分给「访问地址」（最小宽 `340px`，长别名与复制图标同行展示不孤立折行）与「操作」（最小宽 `420px`），更新时间的时区后缀 `(UTC+8)` 折到第二行。桌面视口（宽 ≥ 721px 且高 ≥ 540px）下，顶栏、统计区、「实例」工具栏与表头固定冻结，实例表体在表头与窗口底边之间独立双向滚动，横向滚动条提前常驻于视口底部；当较矮视口叠加多条横幅时，表体仍保留最小可用高度（`200px`）并允许外层页面纵向滚动触达末行操作按钮。窄屏时徽章和这组按钮收回到实例名称下方，地址选择器移到表格上方，共 10 列；长名称仍两行截断并保留完整提示。每行只渲染一套操作按钮和一组地址选择器。关闭弹窗后焦点回到原实例的对应操作，行已消失时回到实例搜索框。

「网络范围」徽章包括 LAN（绿色）、Tailscale（蓝色）、公网直连、回环回源和「仅本机」；待复核、可能仍公开、需恢复以红色风险文字优先显示，可与已有授权并列。徽章只从有效授权快照推导，不因服务停止造成列表数组为空而误判；无法确认权限时不显示「仅本机」。旧版只读、只读、待核实分别对应对旧工作区、只读记录和待核实状态。

管理服务每次启动即在后台检查 Tailscale，之后每30秒检查一次；页面沿用15秒刷新读取缓存。宿主明确未安装、未连接或没有可用地址时，无法从局域网切换到 Tailscale，并在点击位置上方显示3秒提示「当前主机没有可用的 Tailscale 地址」。初次加载、缓存过期（含离线结论文本与过期响应）、请求失败（含缓存未满有效期时的刷新请求失败）、探测超时或状态未知（含 `command_failed`）时提示「Tailscale 状态待核实」，不宣称已经断网；失败时单选组保持实际选中值并暂停显示旧地址链接，提示通过 `aria-live` 播报。已在 Tailscale 视图时，缓存过期会保持选中并暂停显示旧链接，恢复后继续；明确离线的**未过期**新缓存才会回到局域网并提示，此后需手动再次选择，恢复后不抢占用户手动切回局域网的选择。切换选择不跨页面保存。

此选择仅更改管理页链接，不安装、启动或管理 Tailscale，也不修改监听、防火墙和网关配置。
应在 **LWA 进程所在环境** 安装并连接 Tailscale；仅在 Windows 宿主机安装时，
不能据此认定 WSL/容器内的 LWA 已组网。macOS 支持常规 CLI 和 `/Applications/Tailscale.app` 安装。
组网可用不代表每个应用都已从另一节点验证可达；原有别名 `passed` 徽标不代表 Tailscale 远程验收。
HTTPS 链接仍需客户端信任工作区根证书。组网在线、证书可用及应用授权须分别核实。

点击「启动」「停止」「重启」「重建」或「从源更新」后，状态列会切换为对应的单一过渡状态（如「启动中」「停止中」「重启中」「重建中」「更新中」），不再与「运行中」叠成双徽标；旧服务是否仍在运行可在状态悬停提示中查看。管理页每 1.5 秒刷新一次实例列表，暂时禁用该行的冲突操作，其他实例仍可操作。请求结束后恢复常规刷新。成功重建或重启后，上一次失败提示会消失。

构建排队和探针验证期间，状态列分别显示「排队中」和「验证中」。长时间构建时，页面仍每 15 秒核实网络授权。其他实例启停不会清空当前实例尚未提交的网络设置，前提是其身份和策略没有变化。路由变化后需要重新预览才能提交。

若网络状态暂时无法核实，页面会隐藏未核实的地址并暂停相关写入。临时断连会自动重试，持续失败时请检查「网络设置」。已停止的实例只有在入口撤回且后端确认未监听后，才会显示 HTTP 分享已暂停。

如果文件夹源显示「源目录失联」，管理页会禁用「从源更新」。可先恢复原目录，或核对新目录内容后执行 `lwa import --from-dir <新目录> --update <实例ID>` 重新关联并更新。此命令会更新部署内容。仅需重新部署当前快照时可用「重建」。

开启构建基址跟随别名后，管理页保存新别名或清空别名时，只有实例正在运行且期望状态也为运行才会自动重建。已停止的实例保留原状态，下次使用前请手动重建。

实例详情的基本信息保留最近一次采样的 CPU 与内存实际用量（主表已移除「资源」列）。实例详情顶部会显示 IMP-066 开发服务器 fallback 警告：Flask/Django 无法唯一推断 WSGI 入口而仍用 `flask run` / `manage.py runserver` 时，页面与 `lwa doctor` 使用同一启动命令判定，提示声明 Gunicorn 或调整源码布局；该警告不阻断内部快速部署。

## 鉴权

* 业务 `/api/*` 路由（`/api/health` 与静态资源外壳除外）要求有效管理 token；静态页面外壳与基础健康信息在允许的管理来源内可免 token 加载，但实例列表、日志、配置及可见范围读写 API 均须 token，缺失/错误返回 401。
* 另支持 `X-LWA-Token` 头，以及查询参数 `?token=`（管理页打开新标签等场景；见下方泄漏面说明）。
* **本机读例外（IMP-003）与写鉴权**：从 `127.0.0.1` / `localhost` / `::1` 访问时，**读请求**（GET/HEAD/OPTIONS）免 token；**写请求**（POST/PATCH/DELETE/…）无论是否携带 `Origin` 或 `Sec-Fetch-Site`，都必须有有效管理 token，否则 **403 `csrf_forbidden`**（Agent 凭据不能调用管理写接口）。本机显式携带错误 token 的读请求也返回 401；管理页在收到该 403 时弹出 token 输入框。loopback 判定还要求 **Host 头主机名为 `127.0.0.1` / `localhost` / `::1`**（BUG-576 DNS rebinding 加固）。**WSL NAT 例外（BUG-980）**：Windows portproxy → `127.0.0.1` 的回环转发会丢失真实来源，WSL NAT（或网络模式探测失败）时连本机读请求也须带 token；WSL mirrored 与其他平台读请求保持免 token。
* `/api/health` **无需 token 即可探活**；但完整 CapabilityReport（`capabilities` / `action` 等）仅对本机客户端或**携带有效 token** 的局域网请求返回（BUG-236）。未鉴权 LAN 仅见 `profile` / `overall`；`workspaceRoot` 仍仅本机可见（BUG-169；WSL NAT 下回环不可信，改为凭有效 token 解锁，BUG-980）。
* 缺失或错误 token 返回 `401`，统一错误格式 `{"error": {"code": "unauthorized", "message": "...", "traceId": "..."}}`；响应头同时携带 `X-LWA-Trace-ID`。内部异常只返回公开说明，不泄露凭据、内部异常原文或工作区路径，排障时以 `traceId` 关联脱敏日志。
* **HTTPS 模式（V0.9.0；V0.11.3 端口收敛）**：`gatewayTls: internal` 时本页经 `https://<LAN-IP>:<managerTlsPort>/` 访问（独立 HTTPS origin，manager 收敛仅回环监听），实例访问地址按 TLS 入口显示 `https://…:8443/<别名>/`（新装模板使用 `17843`/`17943`，旧工作区迁移前保留既有端口；lanUrl 直连地址保持明文语义）；客户端需先 `lwa ca export` 导出并信任根证书——见 [https.md](https.md)。V0.9.1 起 LAN IP 变化后，在线 Caddy 会随地址刷新重载 8443/9443 绑定（新装对应 17843/17943），不必再手工 `gateway on` 才能恢复别名入口。
* **Agent 端点（V0.8.18）**：`/api/agent/v1/*` 不继承回环免 token，也不接受 `?token=`——仅回环 + Header 凭据双条件，缺失任一即 401/403；见 [Agent 指南](agent-guide.md) §9。
* token 为一次性生成的随机串，仅在本工作区有效；重置方式：删除 `run/` 下的 token 文件后重启管理页。
* 管理页登录框默认隐藏输入，可用眼睛图标切换可见/隐藏；标题栏右上角提供关闭按钮（`✕`，支持 `Esc`），关闭时清空待恢复上下文并放弃本次受阻操作。当本机写操作（`403 csrf_forbidden`）或凭证过期（`401`）触发登录框时，输入正确 token 后会自动回到被中断的可见范围弹窗、保留勾选与表单草稿，并对安全只读预览自动续跑；写操作仅恢复弹窗与草稿并提示重新预览确认，绝不静默提交；输入错误 token 会清除无效缓存并保留待恢复上下文，重试正确 token 后仍可继续。

### Token 自动轮换（IMP-046）

管理页启动后，后台线程以 **168 小时（7×24）** 为周期自动轮换 API token（可通过 `local-web.yml` 的 `managerTokenRotateHours` 配置，单位小时，默认 168）。

* **本机 loopback 读请求不受影响**——`127.0.0.1` / `localhost` / `::1` 的 GET/HEAD/OPTIONS 继续免 token（IMP-003）；写请求仍须携带当前 token。
* **局域网访问**：轮换后旧 token 立即失效，使用旧 token 的请求收到 `401`。局域网用户需获取新 token。
* **获取新 token**：
  * 在管理页所在机器上运行 `lwa manager token`（打印明文 token + 颁发时间 + 下次轮换时间）。
  * 或在本机浏览器打开管理页（loopback 免 token），在页面内查看。
  * `--json` 选项输出 JSON 格式，便于 Agent 解析：`lwa manager token --json`。
* **轮换不重置周期**：manager 重启不会重新计时——若 token 未到期，重启后继续使用原 token 和原计时。仅当 token 文件丢失或 `createdAt` 缺失时才重新颁发。
* 轮换后 `_verify_token` 每次请求从磁盘读取，故新 token 立即生效，**无需重启管理页**。
* **不做多 token 宽限期**：旧 token 一旦轮换即刻失效，不支持新旧 token 并存。

### `?token=` 查询参数泄漏面（有意保留）

产品策略：**保留** `?token=`，方便从已登录页用带 token 的链接打开新标签；同时须知：

* token 会进入浏览器历史、可能的 Referer，以及反向代理 / 访问日志。
* 回环**写请求**必须携带 token（缺 token 返回 403 `csrf_forbidden`），服务端不信任可伪造的 `Origin` / `Sec-Fetch-Site`；`?token=` 仍是额外泄漏面，日常优先用 Header。
* 推荐日常请求只用 `Authorization: Bearer` / `X-LWA-Token`；用完 `?token=` 后尽快从地址栏去掉（管理页会在读入后尝试 `history.replaceState` 清除）。

## API 端点

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（无需 token；能力细节见上文鉴权说明） |
| GET | `/api/capability` | 鉴权能力报告（`?refresh=true` 同步重探，IMP-033） |
| GET | `/api/network-context` | 本机Tailscale状态缓存（遵循上文鉴权规则，`Cache-Control: no-store`）；返回可用性、自身IP、检查时间与剩余有效期，不返回peer信息、不触发即时探测。后台30秒更新，60秒过期，IMP-069 |
| GET | `/api/build-proxy` | 读取构建代理当前配置，返回 `enabled` 和 `url` |
| PUT | `/api/build-proxy` | 校验并保存构建代理配置；body为 `enabled`（布尔值）及 `url`，对后续构建生效 |
| GET | `/api/build-proxy/detect` | 检测宿主系统代理，返回候选 `url`（无候选时为空字符串）；不自动启用或保存配置 |
| GET | `/api/stats` | 顶部统计：实例计数、类型分布、数据库实例数、端口池、主机资源 |
| POST | `/api/access/refresh` | 用当前 LAN IP 重算并落盘各实例 `lanUrl`/`routeUrl`（IMP-038/040） |
| POST | `/api/gateway/switch` | 网关后端原子切换（body `{"backend":"caddy"|"builtin"}`，IMP-037） |
| GET | `/api/instances` | 实例列表（先观测回写状态再取快照；含 `redundant` 布尔字段，IMP-019） |
| GET | `/api/instances/{id}` | 实例详情：状态快照 + manifest + 构建/事件/资源记录。**V0.9.4（S3-01）**：响应新增 `versions` 字段（容器实例的版本留档负载；非容器为 `null`）——`retention`（保留数）、`versions[]`（`id/startedAt/finishedAt/status/imageRef/imageId/sourceHash/imagePresent/inUse`）、`diskUsageBytes`、`requiresConfirm`（preStart 含迁移命令时回滚需显式确认）、`scopeNote`（D8 范围说明）。**V0.10.5（IMP-066）**：响应新增 `devServerWarning` 字段——容器实例仍以 `flask run` / `manage.py runserver` 启动时为与 `lwa doctor` 同源判定的提示文案（详情抽屉顶部展示），其余情况为 `null` |
| POST | `/api/instances/{id}/lan-observation` | 记录独立客户端的LAN观测；body含 `vantage`、`protocol`、`evidence`、`statusCode`及 `url`，按当前入口与网络指纹判定有效性；不代替实际远端探测，不自动配置系统网络 |
| GET | `/api/instances/{id}/versions` | **S3-01 / V0.9.4**：版本留档列表（同详情 `versions` 负载；非容器实例 409 `not_container`） |
| GET | `/api/instances/{id}/timeline?limit=` | **S3-04 / V0.9.4**：操作时间线（事件 / 构建 / 最近操作 `lastOperation` 合并，倒序，每条含 `source` 发起方；`limit` 1–200，默认 50）；CLI：`lwa logs <id> --timeline` |
| GET | `/api/instances/{id}/logs?category=&tail=` | 日志内容（build/run/gateway/import/scan） |
| GET | `/api/instances/{id}/resources` | 实例级资源占用 |
| POST | `/api/instances/{id}/start` | 启动实例（`?fallback_policy=confirm\|auto-equivalent\|disabled`，非法值 400，C.R03；top-1 失败且有等价候选时默认返回 `pendingConfirmation` 结构，前端弹窗确认降级后调用 confirm-fallback）；容器在 Docker 能力降级时返回 `409 capability_denied`（BUG-237）。**V0.9.3（S2-09）**：可选 `?expectedRevision=<int>` 乐观并发，过期返回 **409 `revision_conflict`** |
| POST | `/api/instances/{id}/confirm-fallback` | Gate-C 降级确认（C.R03）：降级弹窗确认后调用，以 `auto-equivalent` 策略重试启动；幂等--实例已在 fallback 后运行则直接返回当前状态；同样支持 `?expectedRevision=`（S2-09） |
| POST | `/api/instances/{id}/stop` | 停止实例（同上，含 `?expectedRevision=`，S2-09） |
| POST | `/api/instances/{id}/restart` | 重启实例（同上，含 `?expectedRevision=`，S2-09） |
| POST | `/api/instances/{id}/rebuild` | 重建实例（经构建队列限流；同上，含 `?expectedRevision=`，S2-09）。V0.8.5 起响应带 `sourceStaleWarnings`（关联 folder/git 源已漂移的提示，前端暂未展示）。旧产物拷贝 `buildHooks` 会删除模板保护的 `static/` 时返回 **409 `destructive_build_hooks`**；确认后加 `?force=true` |
| POST | `/api/instances/{id}/cancel-build` | 取消排队中或进行中的构建（IMP-039）；返回 `outcome`：`cancelled` / `cancel_failed` / `noop` / `already_done`；`cancel_failed` 为 **409**；不删缓存/镜像/用户数据；`cancelling` 期间其它生命周期操作返回 409 |
| POST | `/api/instances/{id}/rollback` | **S3-01 / V0.9.4**：有限回滚到指定（默认上一可用）留档版本；body `{"toBuildId": null, "expectedRevision": null, "confirm": false}`（`confirm` 必须是 JSON 布尔值，字符串 `"false"` 返回 400）；D8：只回滚镜像与生成配置，**不回滚 `data/`**；preStart 含迁移命令且未 `confirm=true` 时 409 `rollback_needs_yes`；`expectedRevision` 过期 409 `revision_conflict`；回滚后验证失败自动尝试恢复原版本，恢复结果经实证验证（未通过时实例标 `failed`、错误如实报「未能恢复原版本」） |
| POST | `/api/instances/{id}/recover` | 一键恢复 `gateway_down`/`config_invalid`；容器路径同样受能力门禁；CLI：`lwa recover <id>`；支持 `?expectedRevision=`（S2-09，仅锁外预检） |
| POST | `/api/instances/{id}/update` | 用 inbox 内新 zip 原地更新实例（IMP-009）；body 可选 `expectedRevision`（S2-09，非整数 400，过期 **409 `revision_conflict`**） |
| POST | `/api/instances/{id}/update-from-dir` | 从关联文件夹源同步更新实例（IMP-047；仅 sourceKind=folder；支持 body `expectedRevision`，S2-09） |
| POST | `/api/import-from-dir` | 从本机文件夹导入新实例（IMP-047） |
| POST | `/api/import-from-git` | 从 GitHub 仓库一键导入新实例（IMP-065；不限 loopback，LAN + token 可用；body：`url`/`ref`/`subdir`/`name`/`pathAlias`） |
| POST | `/api/instances/{id}/update-from-git` | 从 GitHub 远端更新 git 源实例（IMP-065；`ls-remote` 无变更探测，OID 未变返回 `skipped=true`；按完整 commit SHA 钉版的实例不探测远端、始终 `skipped=true`，换版本须用 CLI `--ref` + `--allow-source-change`；仅 sourceKind=git） |
| GET | `/api/instances/{id}/verification` | 读取实例验证探针覆盖层（继承探针 + 用户覆盖 + 合并后的有效探针，CHK-252） |
| PATCH | `/api/instances/{id}/verification` | 更新实例 `verificationOverrides`（写入即持久化，重扫/rebuild 不覆盖；CLI：`lwa probe show\|set\|reset\|auto`） |
| POST | `/api/pick-directory` | 在 **LWA 宿主机**打开原生目录选择器（IMP-051）；**仅 loopback** 客户端可用，成功返回 `{path}`；局域网即使有 token 也 403 `loopback_required` |
| POST | `/api/instances/{id}/remove?purge=&force=` | 移除单个实例（IMP-019 / IMP-035）；默认仅清 registry（`purge=false`）；`purge=true` 删 `apps/<id>/`；`purge=true` 或 `force=true` 时请求体须带 `{"confirmId":"<实例ID>"}`，否则 400 `confirmation_required`；非空 `data/` 且未 `force` 时返回 **409 `data_nonempty`**；成功体回显 `instanceId/action/purge/force` |
| PATCH | `/api/instances/{id}/path-alias` | 设置或清除路径别名（IMP-006 / IMP-014 / IMP-022） |
| PATCH | `/api/instances/{id}/settings` | **S3-05 / V0.9.4**：实例配置部分更新（buildEnv、buildBaseFromAlias、redundancyAcknowledged、systemDeps、buildHooks、hostBuild/preSync、extraVolumes）；未知字段 400；响应含 `extraVolumes`（容器实例，改后 `lwa restart` 生效） |
| GET | `/api/instances/{id}/pageviews?limit=` | 单实例浏览量详情：按天分布 + 最近命中 + `uniqueIpList`（IMP-024/026；page 级过滤见 IMP-025）；CLI：`lwa pageviews <id>` |
| GET | `/api/pageviews` | 全部实例浏览量汇总（惰性摄入日志后返回，IMP-024；Caddy 无别名直连端口见 IMP-028）；CLI：`lwa pageviews` |
| GET | `/api/redundant` | 冗余实例列表（同 `sourceZipHash` 分组中非最早者，IMP-019；每项附 `configLossReasons`，issue #31） |
| POST | `/api/redundant/remove?purge=&force=&allowConfigLoss=&confirm=` | 批量移除冗余实例，保留每组最早者（IMP-019；携带独立配置者默认跳过并记入响应 `skipped`，issue #31）；`purge=true` 或 `force=true` 时须显式传 `confirm=true`，否则 409 `confirmation_required` |
| GET | `/api/pending` | pending 与 failed 实例队列 |
| GET | `/api/port-pool` | 端口池占用摘要 |
| GET/POST | `/api/agent/v1/*` | **Agent 专用通道（M1，V0.8.18）**：能力快照 / 实例分页与详情 / 访问地址 / 脱敏日志 / 部署计划与应用 / 异步操作与生命周期。鉴权比管理页更严——**仅本机回环且必须携带 token**（仅 `Authorization: Bearer` / `X-LWA-Token`，无 `?token=` 通道）；写操作要求幂等键并支持 `expectedRevision` 乐观锁。端点清单与语义详见 [Agent 指南](agent-guide.md) §9 |

### 错误格式

所有错误统一为：

```json
{"error": {"code": "not_found", "message": "实例 xxx 不存在"}}
```

常见 code：`unauthorized`、`csrf_forbidden`（回环写请求缺少有效管理 token）、`not_found`、`bad_request`、`conflict`、`data_nonempty`（IMP-035：purge 遇非空 data/）、`confirmation_required`（purge/force 删除缺确认：单实例缺 `confirmId` 返回 400，批量缺 `confirm=true` 返回 409）、`destructive_build_hooks`（issue #141：旧产物拷贝钩子）、`lifecycle_error`、`capability_denied`、`recognition_error`、`internal`。

### 能力降级（IMP-033）

`GET /api/health`（本机或已鉴权）可含：

```json
{
  "ok": true,
  "profile": "full",
  "overall": "unready",
  "capabilities": {
    "managerDockerAccess": "permission_denied",
    "daemonDockerAccess": "unknown",
    "caddyRuntime": "owner_mismatch",
    "caddyWorkspaceAccess": "ready",
    "gatewayAccess": "ready",
    "sessionRefreshRequired": false
  },
  "action": "执行：lwa doctor --profile full 与 lwa setup --full --resume"
}
```

`/api/health` **只读缓存**，不会同步跑 Docker/Caddy 探测（否则存活检查会被拖慢）。两点排障须知：

- **`overall: "unknown"` 是启动占位**，表示 manager 的后台能力自检还没跑完，既不是 ready 也不是故障；它不属于 `CapabilityReport.overall` 的正式取值。
- gateway 通常比 manager 晚就绪，因此 health 会用新鲜的 gateway 缓存纠偏 `gatewayAccess`。纠偏后 `overall` / `action` 会**一并重算**，与 `capabilities` 保持一致；但仅在 manager 已有真实探测结果时才重算——占位期间不会凭 gateway 缓存推出 ready。
- manager 另有后台周期刷新完整能力（默认约 5 分钟），使 Caddy 后续恢复/掉线后 `/api/health` 的 `caddyRuntime` 等字段也能收敛；探测失败不覆盖磁盘上最后一份可解析快照。
- 鉴权后也可 `GET /api/capability?refresh=true` 同步重探。

前端据此显示降级横幅并禁用容器按钮；**后端**对容器 start/stop/restart/rebuild/recover 同样拒绝，避免绕过 UI。静态实例不受 Docker 能力门禁影响。实例快照可含 `observedState` / `observationError` / `runtimeAccess`（观测失败 ≠ stopped）。
### 实例更新（IMP-009）

```http
POST /api/instances/{id}/update
Authorization: Bearer <token>
Content-Type: application/json

{"zipPath": "foo-v2.zip", "restart": true, "keepData": true, "forceKindChange": false}
```

* `zipPath`：相对路径以 `inbox/` 为根；也支持 inbox 内的绝对路径。
* 成功响应含 `skipped` / `rebuilt` / `restarted` 与最新 `instance` 快照。
  - **容器**（`runtime=docker-compose`）且 `restart=true`、原为 running：走 **rebuild**（`rebuilt=true`），不轻量 restart。
  - **静态 / 前端**：`restarted=true`。
  - `restart=false`（对应 CLI `--no-restart`）：只换源码；容器需稍后 `lwa rebuild` / `POST .../rebuild`。
* 与 CLI `lwa import inbox/foo.zip --update <id>` 共用 `importer.update_zip` 代码路径。
* **乐观并发（S2-09 / issue #57-3，V0.9.3）**：body 可带 `expectedRevision`（列表/详情快照里的 `revision`，整数；类型非法 400）。实例在该快照之后被其它通道（CLI / daemon / Agent / 另一个管理页标签）更新过 → **409 `revision_conflict`**，错误体含 `expected` / `actual`。管理页前端每次更新都自动携带；update-from-dir / update-from-git 同样支持。更新成功后由更新流程自身 CAS 递增 `revision`。

### 文件夹源导入与更新（IMP-047）

#### 从文件夹导入

```http
POST /api/import-from-dir
Authorization: Bearer <token>
Content-Type: application/json

{"sourceDir": "/home/user/my-site", "name": "可选", "pathAlias": "可选"}
```

* `sourceDir`：本机文件夹绝对路径（必须以 `/` 开头）。
* LWA 将文件夹内容**复制**进工作区 `apps/<id>/current/`（非就地运行）。
* 导入后实例 `sourceKind=folder`，`sourceDirPath` 记录关联目录路径。
* 与 CLI `lwa import --from-dir <path>` 共用 `importer.import_from_dir` 代码路径。

#### 选择文件夹（IMP-051）

```http
POST /api/pick-directory
Authorization: Bearer <token>
```

* 由 **manager 进程在 LWA 宿主机**调起系统目录对话框（macOS 访达 / Linux zenity|kdialog），返回 `{"path":"/abs/..."}`。
* **仅 loopback**（`127.0.0.1` / `::1`）可调用；局域网访问即使持有 token 也返回 **403 `loopback_required`**（避免对话框弹在服务器屏幕上、或误用访问机路径）。
* 用户取消 → 400 `cancelled`；无 GUI/缺工具 → 400 `unavailable`；超时 → 400 `timeout`。管理页在非本机地址时禁用「选择文件夹」按钮，仍可手输绝对路径。

#### 从源目录更新

```http
POST /api/instances/{id}/update-from-dir
Authorization: Bearer <token>
Content-Type: application/json

{"restart": true, "keepData": true, "forceKindChange": false}
```

* 仅适用于 `sourceKind=folder` 的实例；zip 源实例返回 400。
* 内容指纹（SHA256 of sorted file paths + contents）与 `sourceSyncHash` 一致时
  自动跳过（`skipped=true`），不 rebuild / restart；存在待处理预构建时不跳过，允许重试。
* 源目录不存在时返回错误（不会回退到 mount 模式）。
* 与 CLI `lwa import --from-dir <path> --update <id>` 共用 `importer.update_from_dir` 代码路径。
* 容器实例若配置了 `hostBuild` / `preSync`，更新触发的 rebuild 会先在 `apps/<id>/current/` 执行该宿主命令，再构建镜像（DEV-170 / issue #61 阶段二）。zip 与 GitHub 源更新端点同此行为。
* 配置或修改生效命令会置待处理标记，清空命令会清标记。源码更新失败后可重试同一 ZIP、文件夹或 Git 提交；停止状态或关闭自动重启时，可用管理页重建按钮消费该标记。

### GitHub 源导入与更新（IMP-065）

#### 从 GitHub 导入

```http
POST /api/import-from-git
Authorization: Bearer <token>
Content-Type: application/json

{"url": "https://github.com/<owner>/<repo>", "ref": "可选分支/标签",
 "subdir": "可选子目录", "name": "可选", "pathAlias": "可选"}
```

* 仅支持 `https://github.com/<owner>/<repo>`（精确 host、仅 443；拒绝 userinfo /
  query / fragment / `/tree/` 等网页段——网页地址请改用 `ref` + `subdir` 字段）。
* LWA 在**宿主机**一次性浅克隆（`--depth 1`，空 template + 禁 hooks +
  `GIT_LFS_SKIP_SMUDGE=1`）到工作区外临时目录，打包（跳过 `.git` 与 symlink）后
  走与 zip 完全相同的识别管线；**不限 loopback**（LAN + token 可用）。
* 成功体含 `autoStart`（对齐 import-from-dir：识别成功且 tiny/small 自动启动；
  `status=pending` 才是真·未识别，前端会报错并保持对话框）。
* 失败体 `error.detail.kind` 携带闭集 errorKind：`invalid_url` /
  `host_not_allowed` / `userinfo_forbidden` / `git_missing` /
  `remote_unreachable` / `ref_not_found` / `clone_timeout` / `size_exceeded`。
* 并发导入经 `import_activity` 闸门排队；staging 每路独立 tempfile，用完即删。
* 私有仓凭据与代理（`https_proxy`）都配置在 **LWA 宿主机**（不是浏览器所在
  机器）；LWA 不保存、不回显凭据。

#### 从 GitHub 更新

```http
POST /api/instances/{id}/update-from-git
Authorization: Bearer <token>
Content-Type: application/json

{"url": "可选（规范化后须与实例记录一致）", "restart": true, "keepData": true}
```

* 仅适用于 `sourceKind=git` 的实例；无 `url` 时用 manifest 存储的仓库地址与
  ref/tag 类型做 `git ls-remote` 探测。zip/folder 源实例显式传 `url` 时
  原地切换为 git 源（issue #28，换源不换实例）。
* 远端 OID 未变 → `skipped=true`（「无需更新」，零克隆零重建）；有新提交 →
  重新浅克隆 → 既有原地升级（保留 id / 端口 / data / 别名）。按完整 commit SHA
  钉版导入的实例不探测远端、始终 `skipped=true`；换版本须用 CLI 显式传新 `--ref`
  并加 `--allow-source-change`（管理页按钮不接受 ref / subdir）。
* git 实例传入 `url` 与实例 `sourceGitUrl` 不一致 → 400（`source_mismatch`）；
  更换仓库请先删除实例再导入。
* git 源实例不能用 zip `update` 更新（会被拒绝）；可用 CLI
  `--from-dir <目录> --update` 原地切换为文件夹源。

### 路径别名（IMP-006 / IMP-014 / IMP-022）

```http
PATCH /api/instances/{id}/path-alias
Authorization: Bearer <token>
Content-Type: application/json

{"alias": "voiceprint-demo"}
```

清除别名：

```json
{"alias": null}
```

规则与 CLI `--path-alias` / `lwa alias set` **完全一致**：

* **适用形态**：`shared-static`（纯静态 / 前端构建产物）与 **`docker-compose` 容器实例**（IMP-014）均可设置；其它形态返回 `400`。
* **Caddy 硬依赖（IMP-022）**：设置别名（`alias` 非 null）时，静态后端必须为 **caddy**。`builtin`（或 caddy 未安装而降级）下会 **明确报错拦截**，不再无声写元数据。清除别名（`alias: null`）在任何后端下均允许。
* slug 格式：`^[a-z0-9]+(-[a-z0-9]+)*$`，长度 ≤ 63。
* 保留字（如 `api`、`health`）与全局唯一性校验；改别名时**排除当前实例自身**。
* 写入 manifest `static.routeMode` / `routeHost`（或容器侧 network 字段）与 `network.routeMode` / `routeHost` / `routeUrl`；同步 registry。
* 实例 **running** 且后端为 **Caddy** 时，regenerate `static-gateway/aliases/<id>.conf` 并 `reload_all`。
* **SPA 限制（IMP-023）**：构建产物若使用绝对路径资源（如 `/assets/app.js`），在 `/<alias>/` 下可能空 200 / 404 / 错误 MIME 白屏；相对路径或 Vite `base: './'` 等配置可正常使用。`lwa access review` 会检出 `aliasResourceMismatch`。
* **双入口兼容（issue #156）**：应用有两种受支持的构建形态——
  * **相对 base（推荐）**（Vite `base: './'`）：端口直达（`:18000/`）与别名入口（`:8080/<alias>/`）**同时可用**。注意不能笼统只改 `base: './'`：hash 路由通常直接可用；**history 路由**还需运行时 `<base href>`（或 `BASE_URL` 推导等机制）为深链接提供路由与 API 解析基址，否则在 `/<alias>/books/1` 刷新时相对 API 会错解析到 `/<alias>/books/api/...`。
  * **别名绝对前缀**（`VITE_BASE=/<alias>/`）：对 `shared-static` 静态应用，本机 `127.0.0.1:<hostPort>` 已通过条件改写（仅匹配精确 `/<alias>` 与 `/<alias>/*` 且原路径无同名真实文件时剥离前缀）兼容 `/<alias>/assets/*` 资源，本机直达不再白屏，且不误伤同前缀文件也不触发网关反代二次剥离；容器实例的本机直连口仍由容器内服务自管，按别名构建的容器仍建议优先使用网关别名入口。
  管理页「访问地址」列对设置了别名的实例，在别名入口旁标「推荐」，端口 / 本机链接（及回退到端口直达的局域网候选）悬浮提示说明按别名构建的应用端口直达会白屏。`lwa access review` 检测到端口直达入口 HTML 引用 `/<alias>/` 前缀资源时，输出一条 `ℹ` 提示和正确入口（JSON：实例 `portDirectBlank: true` 与 `notes`）；这是 INFO，不升 WARN，实例仍为 OK。

列表与详情 API 额外返回（IMP-007 / IMP-006 / IMP-019 / IMP-043）：

| 字段 | 说明 |
| --- | --- |
| `name` | 显示名（优先 `--name` / 主页 `<title>`（含 `dist/`/`build/` 等产物入口） / slug 美化；见 IMP-043） |
| `hostPort` | 实例宿主端口 |
| `internalPort` | manifest 中的内部/期望端口（容器或 scanner 识别） |
| `portMappingLabel` | 形如 `33001 → 18001` 的映射说明 |
| `routeHost` | 路径别名 slug（无则为 null） |
| `routeUrl` | 统一入口 URL（`routeMode=name` 且 Caddy 可用时） |
| `lanUrl` | 当前合成的直达 URL（读时按 guest/LAN 探测 IP 合成，不盲信落盘）。**WSL NAT 下这是仅宿主可达的地址，不是局域网入口** |
| `localhostUrl` | 本机回环兜底 URL（`http://127.0.0.1:<hostPort>/`，LAN 不通时可用） |
| `currentLanIp` | 当前探测/配置的 IP（IMP-040；WSL NAT 下为 guest 地址） |
| `persistedLanIp` | 落盘 `lanUrl` 中的 host（可能已陈旧） |
| `lanAddressStale` | 落盘 host 与当前探测 IP 是否不一致（只表示漂移，不表示局域网可达） |
| `lanUrlSource` | `live` / `manual` / `manifest` |
| `lanReachability` | 地址范围：`loopback` / `windows-host` / `lan` / `unknown`（非 WSL 为 null） |
| `lanExposure` | 暴露状态：`entry-missing` / `candidate-unverified` / `externally-verified` / `unknown`（portproxy 探测超时或读取被拒时保留 `unknown`，不武断判 `entry-missing`）。只有观察位置为 `lan-client`、且协议/主机/端口/路径与**当前入口**一致的成功观测才能升格为 `externally-verified`；guest 或 Windows 本机成功不能代替；HTTP 观测不能给随后改成的 HTTPS 入口当已验证 |
| `hostLanIp` / `hostLanUrl` | Windows 物理网卡 IP，以及已发现转发时的局域网候选 URL |
| `lanObservation` / `lanObservationStale` | 最近一次受约束的外部观测（位置、协议、响应证据、时间）；网络/映射变化，或观测的协议/主机/端口/路径与当前入口不一致时 `lanObservationStale=true`，暴露状态回到待验证。重启/重建会保留该记录，不会静默删除 |
| `windowsListening` | Windows 是否在**对外监听端口**上有 TCP 监听（有 portproxy 时用规则的 `listen_port`，没有映射时才用实例/网关端口）；监听读取失败时为 `null`，不与「没有入口」混为一谈 |
| `wslNetworkMode` / `accessScopeNote` | 实际网络模式（nat/mirrored/…）与给用户看的范围说明 |
| `dynamicIpForwarding` | 已有 portproxy 规则指向会随 WSL 重启漂移的 guest IP 时为 true（doctor `wsl_lan_exposure` 与 `lwa status` 的「转发风险」同步提示；非 WSL 恒为 false） |
| `redundant` | 是否为同 zip 指纹分组中的冗余实例（非最早者，IMP-019） |
| `configLossReasons` | 冗余实例携带的「删除即丢失」独立配置清单（路径别名 / buildEnv，issue #31；非冗余实例为空数组） |
| `reconcileCircuit` | 构建熔断提示（issue #35）：连续构建失败进入小时级退避、达人工阈值后停止自动重试；`lwa start` / `lwa rebuild` 清熔断。仅熔断激活时返回，详情面板显示为「构建熔断」 |
| `lastOperation` | 操作态（S2-02 / issue #57-2）：最近一次生命周期操作的结果 `{kind, status, buildId, startedAt, finishedAt, error, source}`，`status` 取 `queued` / `building` / `running` / `succeeded` / `failed` / `cancelled`。构建排队超时、构建失败等不会把仍在服务的实例标成「失败」；管理页状态列始终只展示单一核心状态——进行中操作直接切为对应过渡态（如「排队中」「重建中」），历史失败/取消记录展示在唯一状态徽标的悬停提示与详情面板「最近操作」一行（不再叠加第二枚徽标）；`lwa status` 同步输出该行 |
| `revision` | 实例内容/配置修订号（S2-09 / issue #57-3，V0.9.3）：registry 权威计数，更新（zip/文件夹/git）与 rebuild 成功 CAS 递增；start/stop/restart/recover 与状态观测不改。生命周期操作可带 `expectedRevision` 做乐观并发，过期返回 **409 `revision_conflict`**；管理页每次操作自动携带列表快照的 revision，遇 409 提示「实例已被其他操作更新，请刷新后重试」并自动刷新列表 |
| `aliasGuardResult` | 别名守卫三态（V0.9.3，issue #52）：`passed` / `passed(api-only)`（纯 API 契约，N5）/ `failed(content)` / `failed(transient)` / `skipped(非 Caddy 后端|显式跳过|实例未运行)`；实例卡片路径别名旁显示状态徽标，悬浮可见失败原因 |
| `aliasGuardCheckedAt` | 最近一次别名守卫检查时间 |
| `aliasGuardError` | 最近一次守卫失败原因（passed/skipped 时为 null） |
| `aliasLiveVerifiedAt` | 最近一次别名活验证通过时间（issue #21） |
| `aliasProbeCoverage` | 采样覆盖（issue #58）：`{checked, found, truncated, skippedExternal}`，上限 20 条 |

详情中的 `manifest.nameSource` 为 `user` / `html_title` / `slug`（或旧数据 `null`），用于判断是否允许 title 回填。

### 刷新访问地址（IMP-040）

```http
POST /api/access/refresh
Authorization: Bearer <token>
```

立即用当前 LAN IP 重算并落盘各实例 `lanUrl`/`routeUrl`（与 `lwa access refresh` 同源）。 无可信地址时保留已有 manifest，响应包含 `lanReason` 和 `lanProbeAddress` 供诊断。管理页在 `lanAddressStale` 时会提示并可一键调用。已记录的外部观测不会被这次刷新删掉；网络指纹或入口协议/主机/端口/路径变了会在读时标为失效。

### 记录外部观测

```http
POST /api/instances/{id}/lan-observation
Authorization: Bearer <token>
Content-Type: application/json

{
  "vantage": "lan-client",
  "protocol": "https",
  "evidence": "content-match",
  "statusCode": 200,
  "url": "https://<windows-lan-ip>:8443/alias/"
}
```

记录一次受约束的外部观测（与 `lwa access record-observation` 同源）。`vantage` 只接受 `lan-client` / `windows-host` / `guest`；`evidence` 只接受 `content-match` / `page` / `timeout` / `connection-refused` / `tls-error` / `auth-401`。LWA 不会自己从其他设备探测，也不会把 guest 或 Windows 本机成功写成局域网已通。

`url` 须为完整 HTTP(S) URL，且协议与 `protocol` 一致。非法 URL 返回 **400 `LAN_OBSERVATION_INVALID`**，不会覆盖已有观测。
只有 URL 的协议、主机、端口、路径都与当前候选入口一致，成功观测才可升格为外部已验证。
省略 `url` 时只保存证据、不升格；旧的非法 URL 记录仍可查看，但 `lanObservationStale=true`，不会让列表或详情返回 500。

### 网关后端切换（IMP-037）

```http
POST /api/gateway/switch
Authorization: Bearer <token>
Content-Type: application/json

{"backend": "caddy"|"builtin", "dryRun": false, "review": true}
```

与 `lwa gateway switch` 同源原子事务。成功返回 `GatewaySwitchResult`（含 `ok` /
`fullyOk` / `accessOk` / `stages`）；后端切换失败时 HTTP 409 + detail 为同一结构。
`ok=true` 但 `accessOk=false` 表示后端已切成功，但访问地址刷新或复核出错，或复核有 FAIL（只有 WARN 时 `accessOk` 仍为 `true`，需看复核明细）。
并发护栏（V0.7.10）：切换全程持跨进程锁，与 CLI 或另一个管理页切换并发时，
后到者约 15s 后失败并提示稍后重试（BUG-514）；切 builtin 遇运行中但 manifest
损坏的静态实例时拒绝执行（BUG-516），详情见切换结果 `error`。

### 浏览量统计（IMP-024 / 025 / 026 / 027 / 028）

```http
GET /api/pageviews
Authorization: Bearer <token>
```

响应形如 `{"instances": {"<id>": {"hits": N, "uniqueIps": N, "lastSeen": "...", "source": "caddy|builtin|container"}}}`。
请求时惰性摄入最新访问日志再返回聚合：

| 来源 | 何时 | 说明 |
| --- | --- | --- |
| `caddy` | `staticGateway=caddy` 且（静态，或容器有路径别名） | 读 `logs/static-access.log`；有别名按 `/<alias>/`，无别名静态按 host 端口（IMP-028）；容器别名见 IMP-027 |
| `builtin` | builtin / Caddy 不可用降级 | 每实例 `gateway.log`（CLF） |
| `container` | 容器且无 Caddy 别名 | docker logs 尽力解析（近似） |

仅 **page** 级命中计入 `hits`（静态资源 / `__lwa_probe` 探测排除，IMP-025）。`uniqueIps` 为实例级去重（IMP-026，与详情 `uniqueIpList` 长度一致）。

```http
GET /api/instances/{id}/pageviews?limit=50
Authorization: Bearer <token>
```

返回 `byDay`、`recent`、以及全量 `uniqueIpList`（含 `ip` / `count` / `lastSeen` / `local`）。数据在工作区 `run/pageviews.db`。

### 单个实例删除（IMP-035）

```http
POST /api/instances/{id}/remove?purge=false&force=false
Authorization: Bearer <token>
```

两种语义（与 CLI `lwa remove` 一致）：

| 参数 | 含义 |
| --- | --- |
| `purge=false`（默认） | **仅移除**：停服 + 清 registry，**保留** `apps/<id>/` |
| `purge=true` | **彻底删除**：在仅移除基础上再删 `apps/<id>/` |
| `force=true` | 仅当 `purge=true` 且 `data/` 非空时需要；跳过非空保护 |

成功响应至少含：`{"instanceId","action":"remove","purge","force"}`。

`purge=true` 或 `force=true` 属于删盘操作：请求体必须带与实例 ID 完全一致的 `confirmId`，缺失或不符返回 HTTP **400**、错误码 `confirmation_required`。示例：`POST /api/instances/my-app/remove?purge=true`，请求体 `{"confirmId":"my-app"}`。

若 `purge=true&force=false` 且 `data/` 非空，返回 HTTP **409**、错误码 **`data_nonempty`**（不是 500）。管理页据此进入「强制删除」再确认，**不会**自动带 `force=true` 重试。其他错误码不得进入 force 分支。

IMP-041：每次删除请求会在 `manager.log` 写一行无 token 的 `audit remove instance=… status=… code=…`；服务层另有可 grep 的 `remove stage=…` 阶段日志与 orphan `remove_stage` 事件（详见 [FAQ](faq.md)「删除后如何对账」）。

### 冗余实例（IMP-019）

```http
GET /api/redundant
Authorization: Bearer <token>
```

返回 `{"instances": [...], "count": N}`，每项含 `id` / `name` / `sourceZipHash` / `createdAt` / `updatedAt` / `pathAlias` / `skipReasons` / `configLossReasons`。`configLossReasons` 非空表示删除该实例会丢失独立配置（路径别名 / buildEnv）。

```http
POST /api/redundant/remove?purge=false&force=false&allowConfigLoss=false
Authorization: Bearer <token>
```

批量移除冗余（保留每组最早导入者），与 CLI `lwa remove --redundant` 同路径。`purge` / `force` 的删盘含义同单个 `remove`，但确认方式不同：本接口用查询参数 `confirm=true`（`purge=true` 或 `force=true` 时必带，否则 HTTP **409** `confirmation_required`），单个 `remove` 用请求体 `confirmId`。

**护栏（issue #31）**：携带独立配置的冗余实例（`configLossReasons` 非空）默认**跳过**；仅传 `allowConfigLoss=true` 才会删除。响应形如：

```json
{
  "action": "remove-redundant",
  "removed": ["plain-dup"],
  "count": 1,
  "skipped": [{"id": "alias-dup", "reasons": ["配置了路径别名 /my-alias/"]}]
}
```

## 前端功能

单页前端（`/`，Vue 3）提供：

* **概览面板**：实例总数、各状态计数（含「需恢复」；统计卡片采用单行水平居中布局，标题在左、数字在右以节省首屏高度）、类型分布、主机 CPU/内存/磁盘、端口池占用；**能力降级横幅**（Full / Docker / Caddy overall≠ready 时显示原因与建议命令）；任一实例 `lanAddressStale` 时另有 **LAN 地址漂移**横幅，并可一键「刷新访问地址」（`POST /api/access/refresh`，IMP-040）；任一实例 `lanReachability=windows-host` 或 `lanExposure=entry-missing` 时另有 **「WSL 地址不是局域网入口」**横幅（展示 `accessScopeNote` 与 Windows 局域网 IP；LWA 不代改 Windows 网络，详见 `lwa doctor`）。
* **实例列表**：每行显示名称（**IMP-043**：导入优先显式 `--name`，其次主页 HTML `<title>`——含 `dist/`/`build/` 等托管产物入口，实体按浏览器语义解码——否则 slug 美化；`nameSource` 区分 `user` / `html_title` / `slug`；旧自动名回填持实例锁；名称最多两行省略，列宽随内容自然分配；**ADJ-048**：名称列上限 220→440px，宽度来自访问地址改两行排版后的让渡）、冗余实例带「冗余」徽章与行高亮、状态、形态、族、运行层、技术栈、访问地址（**ADJ-048**：两行排版——第一行「端口 · 本机」，第二行路径别名；列宽取两行中较宽者，即端口/本机为下限、最长别名为上限；WSL NAT 下端口链接显示为「宿主」并提示仅 Windows 宿主可达，存在 `hostLanUrl` 时追加未经外部验证的「局域网候选」链接，详情面板相应新增局域网候选 / Windows 局域网 IP / 地址范围 / 暴露状态 / 网络说明 / WSL 网络模式六行）、**网络范围**（宽屏独立列，窄屏收回到名称下方）、**浏览量**、更新时间（原「期望态」与「资源」列已从主表移除，仍在实例详情抽屉保留）；操作区含日志 / **路径别名** / 浏览量详情 / start / stop / restart / rebuild / **取消构建** / **删除**（**所有实例**均有入口，不再仅冗余；`building/starting/stopping/removing/cancelling` 时相应禁用）；状态为 `queued` / `building` / `cancelling` 时显示「取消构建」（IMP-039）；Docker 能力降级时容器启停按钮禁用；状态为 `网关不可达`（gateway_down）或 `配置无效`（config_invalid）时额外显示「恢复」按钮（DEV-043；CLI：`lwa recover <id>`）。
* **筛选**：按状态 / 形态搜索；「仅待处理/失败」与「仅冗余」勾选；顶部可「批量删除冗余」（仍只处理冗余，每组保留最早者；工具栏同时显示琥珀竖条释义）。
* **批量删除冗余确认（issue #31）**：点「批量删除冗余」不再弹原生 confirm，改为模态逐项列出处置——表格含实例 / 状态 / 别名 / 更新时间 / 处置 / 保留六列；运行或过渡态始终跳过，独立配置默认跳过。底部可显式勾选允许损失配置，可删数为0时确认禁用；「有意保留」使实例退出候选。提交后 toast 汇总「已清理 N 个，跳过 M 个」。
* **删除确认（IMP-035）**：受控双阶段模态——① 选择「仅移除」（默认，`purge=false`）或「彻底删除」（`purge=true`）；② 输入完整项目 ID；彻底删除须勾选「理解数据不可恢复」。非空 `data/` 首次 purge 得 409 `data_nonempty` 后，再勾选强制确认才发 `force=true`（不自动重试）。打开时焦点进入对话框，Tab 限制在模态内，Esc/关闭后恢复触发按钮焦点。
* **路径别名对话框**：`shared-static` 与 `docker-compose` 实例操作区「路径别名」按钮可用（pending/building/queued 态禁用）；输入 slug 保存或清除；校验错误在对话框内展示。builtin 后端下设置会失败并展示后端错误信息（IMP-022）。
* **从文件夹导入（IMP-047 / IMP-051）**：顶栏「导入文件夹」打开对话框；请选**项目根或 dist/**（含 `index.html` / `package.json`），不要只选 `src/`。源路径右侧「选择文件夹」仅在 **loopback** 可用（宿主机原生选目录）；局域网访问时按钮禁用，请粘贴 LWA 机器绝对路径。导入仍复制进工作区，非就地运行。API 错误文案不含 `[ZIP_IMPORT_ERROR]` 等前缀。
* **构建代理**：顶栏「构建代理」打开对话框，填写 `http://` 或 `https://` 地址并勾选启用（不接受 `socks5://` / `socks5h://`，默认构建里的 pip 没有 SOCKS 依赖；端口须为 1-65535 的合法数字，非法值保存时直接拒绝且不改动配置文件）。点击「检测系统代理」可读取**管理服务所在主机**的代理设置并填入地址；检测不会自动启用或保存。它优先读取管理服务进程的代理环境变量，在 macOS 和 Windows 上没有代理环境变量时还会读取系统代理；Linux/WSL 依赖进程环境变量，不会读取桌面设置或 Windows 代理。仅支持直接设置的 HTTP/HTTPS 代理，不解析 PAC 自动配置。保存后写入工作区 `local-web.yml` 的 `buildProxy`。下一次镜像构建的**容器内安装命令**与宿主机前端安装会使用它；已经运行的应用不走这个代理。代理只经 Compose `build.args` 以 Docker 内置代理构建参数传入构建，不在 Dockerfile 声明 `ARG`，因此地址与凭据不会留在 `docker history`。填宿主机回环地址（如 `http://127.0.0.1:10808`）时，构建参数会自动改写为 `host.docker.internal` 并注入 host-gateway 映射——代理需开启「允许局域网连接」（监听 `0.0.0.0`），仅监听 `127.0.0.1` 的代理在桥接网络里仍连不上。原生 Linux Docker 上若代理只监听宿主回环，请在对话框勾选「构建使用宿主网络」（等价于 `buildProxy.network: host`，写入 Compose `build.network: host`）：此时构建容器共享宿主网络，地址原样使用 `127.0.0.1`，无需 host-gateway 映射；该选项仅在代理启用时生效，Docker Desktop 不需要。**基础镜像拉取由 Docker daemon 执行，不走该代理**：拉镜像需要代理时请配置 Docker daemon/Desktop 代理或 registry-mirrors（构建时若检测到 daemon 未配代理会输出提示）。原生 Linux 上若只有 daemon 配置了回环代理、工作区未启用构建代理，构建前也会明确提示：镜像拉取可使用 daemon 代理，但默认桥接构建不能访问该回环地址；需要经代理安装依赖时，应同时启用工作区代理并选择宿主网络；daemon 用的是 socks 代理时，改为提示改用该代理软件提供的 http:// 端口（工作区构建代理只接受 http/https）。Docker Desktop 不显示这条 Linux 专用提示。关闭启用后，下一次构建恢复直连。
* **浏览量**：列表列展示累计访问；点击打开按天分布、最近命中与独立 IP 列表（IMP-024/026；page 级过滤 IMP-025）。

> **状态说明（DEV-043 / BUG-071 / IMP-033 / IMP-058）**：Caddy 模式下，enabled 静态实例在 master（工作区独立分配 `run/admin-port`，旧工作区兼容 `:2019`）不可达时显示 `网关不可达`，在 master 在线但站点端口不通时显示 `配置无效`——二者均不再被误标为普通「已停止」。Docker 观测失败时显示 unknown / 权限提示，不误写 stopped。**V0.7.7** 起容器实例新增 `verifying`（Gate-C 存活探针等待中）、`degraded`（必选探针通过但可选探针失败）状态，参见 [FAQ](faq.md#实例状态为-verifying--degraded--failedimp-058-gate-c)；**V0.8.6（第二批 CHK-252）起后端 `status` 不再写入 `degraded`**（进程态保持 `running`，验证告警独立记入 `verificationSummary`）。**V0.7.9**：无源码声明/发现的健康端点时，API 能力无法实证会显示降级而非失败。管理页状态列采用**单一核心状态**展示：每个实例任一时刻只显示一枚当前最核心的状态徽标（不再叠加第二枚副徽标）——进行中的操作直接切换为对应过渡态（`启动中` / `停止中` / `重启中` / `构建中` / `重建中` / `更新中` / `排队中` / `验证中` / `取消中`），验证有警告在前端状态列统一归并为「降级运行」（后端 API `status` 仍为 `running`，明细见 manifest/API `verificationSummary`）；运行中实例若最近一次操作失败，名称旁显示行内简短提示（如「上次重建失败」），悬停与详情「最近操作」展示完整时间与原因（后端 `status` 与 `lastOperation` 仍分别保留以支持观测与自动回滚）。就绪门槛探针可用 `lwa probe set` 显式声明。点击「恢复」会先尝试拉起 Caddy master 再 restart 实例（容器路径仍受能力门禁）。
* **实例详情**：manifest、构建记录、事件流、资源占用、分类日志查看器；含路径别名说明与 CLI 等价命令提示。**V0.9.4（S3-01）**：容器实例新增「**版本**」面板——列出留档版本（构建号 / 时间 / 源码哈希 / 镜像是否仍在 / 构建结果，当前在用的版本标注「在用」、不可回滚），底部显示保留数与合计磁盘占用；每个可回滚版本带「回滚」按钮，点击弹二次确认窗——固定展示 D8 范围说明（只回滚镜像与生成配置，**不回滚 `data/`**；回滚后验证失败自动尝试恢复原版本，恢复结果实证验证后如实上报），preStart 含迁移命令时追加红色警示「旧版本代码可能无法兼容当前数据库结构」并要求勾选「我已了解风险」后才可提交；提交携带列表快照的 `expectedRevision`，冲突时提示刷新后重试。**V0.9.4（S3-04）**：详情中新增「**最近操作**」区块，按时间倒序合并生命周期事件、构建记录与最近一次操作态（`lastOperation`），每行标注发起方（`cli` / `manager` / `daemon` / `agent`；历史事件显示 `unknown`），构建行附耗时。完整时间线用 `lwa logs <id> --timeline`，接口为 `GET /api/instances/{id}/timeline?limit=`。
* **待处理区**：pending 实例（可重扫 `lwa scan`）与 failed 实例（显示 `lastError`）。

## 与 CLI 一致性

管理页的生命周期操作直接调用 `local_webpage_access.lifecycle` 的同名函数，
**与 CLI `lwa start/stop/restart/rebuild/cancel-build/remove` 走完全相同的代码路径**（验收标准 3）。
路径别名与 zip 更新分别调用 `path_alias.set_instance_path_alias` 与 `importer.update_zip`，
与 CLI `lwa alias set/clear`、`lwa import --update`、`lwa access refresh`、`lwa gateway switch` 一致；冗余清理与 `lwa remove --redundant` 一致。
因此管理页展示的状态与 `lwa status` 始终一致。

## 绑定安全

新工作区模板默认 `managerHost: 127.0.0.1`（仅本机回环），不会默认监听 `0.0.0.0`，实例后端同样固定回环。需要远程管理时，通过管理面可见范围（`lan` / `tailscale`）、内部 HTTPS（`gatewayTls: internal`）以及来源/网段授权启用；远程请求仍需有效 token。旧模型/旧工作区可能仍使用 `managerHost: 0.0.0.0` 的局域网明文监听；
`local_webpage_access/security.py` 的 `validate_manager_binding` 会在启动时校验：若绑定到 LAN/通配地址，**必须存在 token**，否则拒绝启动。详见 [安全边界](security-boundary.md)。

## 相关文档

- [运维手册](operations-playbook.md) — 网关选型、冗余清理、容器别名、浏览量与 Caddy 排障
- [Runtime 工作区说明](runtime-workspace.md)

### 冗余清理补充保护与实例配置

清理弹窗列出实例、状态、别名、更新时间和处置。默认跳过独立配置；勾选“允许丢失独立配置”才向
`POST /api/redundant/remove?allowConfigLoss=true` 传递显式授权。运行/过渡态保护始终有效，
可清理数量为 0 时确认按钮禁用。预览后的状态或配置变化会在后端删除锁内重新检查。
返回的 `skipped` 也包含运行态保护和单实例删除失败，不只表示独立配置。

点击“有意保留”将 `redundancyAcknowledged` 设为 true，实例退出冗余候选与徽标；
可用 `lwa configure <id> --no-acknowledge-redundancy` 撤销。
`GET /api/redundant` 及列表中的冗余实例新增 `skipReasons`（不可覆盖的保护原因）、
`pathAlias`、`updatedAt`；原 `configLossReasons` 保留。

经现有 API 鉴权的 `PATCH /api/instances/<id>/settings` 接受以下字段的部分更新，拒绝未知字段：

```json
{"buildEnv":{"VITE_BASE":"/demo/"},"buildBaseFromAlias":false,"redundancyAcknowledged":true,"systemDeps":["ffmpeg"],"buildHooks":["apt-get update"],"hostBuild":"cd frontend && npm run build","preSync":null,"extraVolumes":["/mnt/share:/data/share:ro"]}
```

`extraVolumes`（S3-05）为容器实例的额外 bind 挂载整组替换（`SRC:DST[:ro]` 字符串数组，非容器实例拒绝）；保存前执行与渲染相同的结构校验与安全审计，返回体含 `extraVolumes`。挂载变化在 `lwa restart` 时生效。

`buildEnv` 为整组替换，null 清空；布尔字段必须是真正布尔值。`buildEnv` / 别名 base
跟随支持宿主前端构建，也支持 docker-compose 容器构建（Dockerfile ARG/ENV + Compose
`build.args`，issue #39）。`systemDeps` 支持两类容器：Python（Debian，apt 切源链，
渲染在 `COPY current/` 之前）与 Node（Alpine，`apk add --no-cache`，渲染在 npm 依赖安装之前）。
`buildHooks` 在依赖安装之后执行，补不了 node-gyp 这类安装期失败（DOC-201）。其他类型保存非空
`systemDeps` 会被拒绝。
`systemDeps` / `buildHooks` 为整组替换（数组），接口不会自动 rebuild。设置弹窗暂未
暴露 `systemDeps` / `buildHooks`，推荐用 `lwa configure <id> --system-deps /
--build-hook`（含 `--clear-*` 清空变体）操作。

## 网络可见范围

点击管理页右上角的 **网络设置** 查看工作区配置。要调整单个应用，请使用该实例的 **私网设置** 或 **公网发布**（宽屏位于「网络范围」列的徽章下方，窄屏收回到实例名称下方）。每次只打开一个实例的设置，标题显示实例 ID。确认提交期间，弹窗刷新、关闭和 Esc 暂时停用。提交结束后可切换实例。关闭弹窗、按 Esc 或在实例弹窗中点击「前往风险与恢复」切换至工作区弹窗，都会立即丢弃原实例未提交的草稿/预览并作废在途预览请求，已经确认的变更仍然生效。管理面切换造成当前远程会话失联时，失联告警与本机恢复提示会保留到管理面重新可访问并成功加载快照为止，关闭或重开弹窗都不会清除。

右上角按钮在出口关闭时显示「网络设置」，出口已开启时显示「网络设置 · 出口已开」，快照过期或版本不兼容时显示「网络设置 · 待核实」。存在待复核、可能仍公开或网关受阻时按钮带红色圆点和读屏提示，首页告警横幅列明分类；点击「查看风险与恢复」会打开网络设置并自动展开、滚动并聚焦到底部「风险、复核与恢复」区（无风险时该区默认收起）。悬停按钮可看到管理面、新实例默认私网和出口状态摘要。

### 工作区网络设置

1. **工作区管理面**控制谁可以访问管理页。选择 `local`、`lan` 或 `tailscale`。选择 LAN 时用逗号分隔多个 CIDR 网段。预览会提示当前会话是否可能断开，并提供本机恢复地址 `http://127.0.0.1:<managerPort>/`。管理面不提供 `public` 选项。网关受限时，弹窗显示原因和切换指引。
2. **工作区应用默认值**允许多选 LAN 和 Tailscale。都不选时，新实例默认仅本机可访问。更改默认值不会改动已有实例，也不会授予公网访问权限。
3. **工作区公网出口**控制是否允许逐实例发布。点击「预览激活出口」并确认，等待状态显示「已激活」。仅预览时，各实例的「公网发布」仍为灰色。激活出口不会自动公开应用。停用前请查看受影响的实例并二次确认。重新启用不会恢复旧授权。

### 单个实例的网络设置

- **私网设置**显示该实例已保存的授权及来源。「使用工作区默认值」会把当前工作区的 LAN 和 Tailscale 选择填入草稿。核对新增和撤销的授权，再点「确认应用私网变更」。实例 LAN 网段单独设置，清空后应用会删除该实例的网段覆盖，恢复使用工作区应用网段。切换表头的地址显示不影响授权。
- **公网发布**在工作区公网出口关闭时置灰。出口启用后，先显式二选一（`loopback` 仅回环回源或 `direct` 直接对外监听），再填写监听地址与专用端口。未选方式时自检会被拒绝。运行「公开前自检」，核实未知项后预览并确认。修改接入方式、地址、端口或地址族会清空旧自检结果与旧预览，需要重新检查和预览。直接模式显示实际协议 `http`、地址与端口。回环模式提供可复制的回源地址，该地址仅供本机代理或隧道使用。
- **撤回公网**保留私网授权。已发布的实例可在「公网发布」中单独预览并确认撤回。若出口已关闭但仍有绑定或可能公开的风险，可写实例在网关可用时会单独显示「撤回公网」。无需为清理残留重新激活出口。

- **逐实例 HTTP 分享（V0.11.4；V0.11.7 布局优化）**：私网弹窗顶部放置「使用工作区默认值」与默认值说明，下方将 **LAN** 与 **Tailscale** 拆分为两行独立排布；仅勾选对应私网（或已存在该范围 HTTP 分享草稿）时，同行右侧才按需展开「局域网额外开启 HTTP 分享」/「Tailscale 额外开启 HTTP 分享」复选框与说明，默认关闭；HTTPS 始终保留为主入口。勾选/取消会先自动预览新增和撤销的明文路径与完整关闭警告，用户确认提交后才写入；成功后提供「确认开启并复制 HTTP 链接」（剪贴板不可用时显示可手动复制的完整 `http://` 地址）。未授权范围、无内部 HTTPS、非 Caddy、网关受限/阻断、分享端口不可用、实例不可写或证据过期时明确说明不可开启原因；表头切换仅改变查看范围，不产生写入。只改分享也属于有效策略变化，需要确认并推进修订。关闭单条分享在私网弹窗内操作，只移除该地址；关闭某监听最后一条时提示对应监听将关闭。草稿、在途预览、轮询与切换实例沿用同一会话失效规则：迟到响应不能覆盖新实例草稿或摘要。
- **地址与徽章**：列表、详情、复制与 CLI/API 统一区分「HTTPS 主地址」和「HTTP 分享」额外入口。主表「网络范围」列仅展示纯粹的网络范围徽章（`LAN`、`Tailscale`、`公网直连`/`回环回源`/`仅本机` 及风险标）与核心按钮（`私网设置`、`公网发布`，异常态保留 `撤回公网`），不再放 `HTTP·LAN` / `HTTP·TS` 徽章或行内复制/关闭按钮；已核实 HTTP 分享直接在「访问地址」列以 `LAN-HTTP` / `TS-HTTP` 行展示并配右侧复制图标，缺失/待核实/残留风险显示为不可点击、不可复制提示并可在私网弹窗或支持区处理（私网弹窗内仍保留 `HTTP·LAN` / `HTTP·TS` 条目标签）。
- **端口与迁移诊断（V0.11.3/V0.11.4）**：网络设置与支持区展示端口池实际容量、可绑定数、系统占用/未知冲突原因（`GET /api/port-pool?probe=1`，正常登记与账本保留单列在占用中，不计为冲突；页面以中文展示原因）及只读迁移预览（`GET /api/visibility/port-migration`，别名 `GET /api/port-migration/preview`），列出保留/换号/冲突/归属未明和链接对照；池内未归属监听仅提示并从候选排除，不阻断无换号迁移，迁移执行仍须使用 CLI 的预览摘要、确认与维护窗口。网关横幅/状态按 `gateway.state`（`blocked` / `restricted_preview` / `recovering` / `not_running` / `unavailable` / `unverified` / `running`）区分，恢复区显示失败类别、尝试次数、下次重试、停止原因和可执行步骤；没有实际网关证据时不以期望值填充实际结果。

### 风险与恢复

在「网络设置」底部展开「风险、复核与恢复」，查看只读实例、待复核实例、网关状态和资源保留。「公网残留/未核实风险实例」分组列出仍可写实例的公网风险；只读或不可写记录独立展示，同名新旧身份不会因名称相同而合并。主页也会提示可能仍公开、需要复核或网关受阻的情况。

- 对 `review_required` 实例，填写复核人和说明后完成人工复核。
- 网关处于 `block_reuse` 时，核实旧监听与路由后再执行受保护恢复。恢复只重放仍有授权且上次已应用的路由。
- `retracted_reserved` 表示已撤回、资源待释放。确认旧监听关闭、无活跃连接且外部映射已解除后再释放保留。

可见范围接口沿用管理令牌与来源检查。前端会核对响应头 `X-LWA-API-Version: 1` 和 `/api/health` 的 `apiVersion`。状态过期或版本不匹配时暂停写入，请刷新并重新核实。

**`/api/visibility/*` 正式路由（19 条，均需管理 token 与来源守卫）**：`GET /api/visibility`（快照，含 `X-LWA-API-Version`）、`GET /api/visibility/doctor`、`GET /api/visibility/port-migration`（只读迁移预览；另有别名 `GET /api/port-migration/preview`）、`GET /api/visibility/outlet`、`GET /api/visibility/instances/{id}`、`POST /api/visibility/instances/{id}/preview|apply|revoke|complete-review`、`POST /api/visibility/outlet/preview|apply`、`POST /api/visibility/defaults/preview|apply`、`POST /api/visibility/management/preview|apply`、`POST /api/visibility/preflight`、`POST /api/visibility/reservations/release`、`POST /api/visibility/recover`、`POST /api/visibility/recover-blocked`。所有写接口必须携带有效管理 token；预览返回一次性 `confirmation_digest`，确认请求须复用同一目标参数。

**逐实例 HTTP 分享与诊断契约（V0.11.4）**：快照包含顶层 `httpShare`（`status`/`detail`/`hint`/`verified`/`internalHttpsEnabled`/`sharePort`/`available`/`reasons`）、`authorized.httpShareScopes`、实例级 `httpShare`（`status`/`authorizedScopes`/`corrupt`/`expected`/`actual`/`verified`/`entries`/`unverified`/`riskReasons`）、列表行的 `visibilityHttpShare`，以及 `gateway.state`/`gateway.recovery`。`GET /api/instances/{id}` 详情同样返回 `httpShare`。`preview`/`apply` 接受 `httpShareScopes`（兼容别名 `http_share_scopes`，两键同时出现且不一致拒绝）；省略保留合法交集，`[]` 清空，仅可包含当前已授权私网范围。`GET /api/port-pool?probe=1` 返回 `probeEnabled`、`bookedFree`、`bindable`、`occupancy`、`capacity`、`conflicts`（`{port,reasons,instanceId}`）。

远程来源与跨源写请求仍受管理面范围/Origin/令牌校验；API 与 CLI 执行同一服务层规则，不因入口不同而放宽。
