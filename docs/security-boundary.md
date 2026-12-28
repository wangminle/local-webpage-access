# 安全边界与默认保护

`lwa` 在小主机上以"导入即用"为目标，但同时对潜在风险做了多层防御。
本文说明 V1 的安全边界、默认保护策略，以及哪些操作会**被拒绝**、哪些只会**告警**。

> 安全审计的集中实现见 `src/local_webpage_access/security.py`。

## 审计分级

每个安全发现（`SecurityFinding`）分三个级别：

| 级别 | 含义 | 处置 |
| --- | --- | --- |
| `critical` | 严重风险，可导致逃逸/提权/数据泄露 | **拒绝执行**（`assert_no_critical` 抛 `SecurityError`） |
| `warn` | 中等风险，需人工确认 | 记录日志与事件，允许执行 |
| `info` | 提示性信息 | 仅记录 |

## Compose 审计（`audit_compose`）

`generate_compose` 在写出 compose.yaml **之前**做自检；任何 critical 都会阻止文件写入。

| 检查项 | 级别 | code |
| --- | --- | --- |
| `privileged: true` | critical | `privileged` |
| 挂载 Docker socket（`/var/run/docker.sock` 等） | critical | `docker_socket_mount` |
| bind mount 宿主敏感目录（`/`、`/etc`、`/var`、`/root`、`/proc`、`/var/lib/docker` 等） | critical | `host_sensitive_mount` |
| 非 `data/` 的 host bind mount | warn | `unexpected_host_mount` |
| `network_mode: host` | warn | `host_network` |
| 危险 `cap_add`（`ALL` / `SYS_ADMIN` / `NET_ADMIN` / `SYS_PTRACE` 等） | warn | `dangerous_capability` |
| 以 root 用户运行（`user: root` 或 `user: 0`） | warn | `root_user` |
| Compose YAML 非法 / 结构错误 | critical | `invalid_yaml` |

**默认 host bind mount** 是 `./data`、`../data`（实例自己的持久化目录）。
`container.extraVolumes` 是显式业务扩展口，只接受
`source:/absolute/container/path[:ro|rw]` 短格式，并始终作为带引号的 YAML
字符串写出；非 `data/` 路径会按上表规则告警或拒绝。

## Dockerfile 审计（`audit_dockerfile`）

`generate_dockerfile` 在写出 `apps/<id>/docker/Dockerfile` **之前**做自检（与
`generate_compose` 对称）；任何 critical 都会阻止文件写入。内置 Node/Python
模板本身不含 critical；此门禁防止模板被改动、Skill 覆盖或 `entry.install` /
`entry.build` 注入供应链风险指令。

| 检查项 | 级别 | code |
| --- | --- | --- |
| 显式 `USER root` 或 `USER 0` | warn | `root_user` |
| 未声明 `USER`（默认 root） | info | `no_user` |
| `ADD <url>`（远程下载，不可复现且有供应链风险） | **critical** | `add_remote_url` |
| `RUN` 中 downloader 经 `\|`、`&&`、`;` 等直接交给 `sh` / `bash` / `python` / `node` / `perl` / `ruby` | **critical** | `pipe_to_shell` |

> Dockerfile 审计是高危模式门禁，**不是 shell 语义分析器或构建沙箱**。
> 它不承诺识别所有变形；自定义 `entry.install`、`entry.build` 和
> `buildHooks` 仍应视为会在容器构建期执行的代码，只导入信任的项目。
> manifest `systemDeps`（V0.8.16，issue #35）只接受 Debian 包名字符集
> （`[A-Za-z0-9][A-Za-z0-9.+-]*`），内插进 `apt-get install`，不接受 shell 元素。

> V1 生成的 Dockerfile 默认非 root（`node:24.22.1-alpine` 用 `node` 用户，
> `python:3.13-slim` 创建 `app` 用户并切换）。warn/info 仍记录日志但不阻断写出。
> 手工改写 `docker/Dockerfile` 且不经 `generate_dockerfile` 的路径本期不扫描；
> 下次 `lwa rebuild` / 宿主流程重新生成时会再次过门禁。

## zip 成员审计（`audit_zip_members`）

作为 `safe_extract` 的**纵深防御**第二层，`audit_zip_members` 在成员名层面
独立检查路径穿越与符号链接：

| 检查项 | 级别 | code |
| --- | --- | --- |
| 绝对路径（`/etc/...`） | critical | `zip_absolute_path` |
| Windows 盘符（`C:\...`） | critical | `zip_drive_letter` |
| `..` 穿越序列 | critical | `zip_slip` |
| 符号链接成员（`S_IFLNK`） | critical | `zip_symlink` |

导入器在 `safe_extract` 中对每个成员做 `resolve().relative_to(target)` 校验，
**即便审计层漏过，解压层也会拒绝**。

## 配置文件凭据过滤（V0.9.8 / BUG-870·883）

`.npmrc` / `.yarnrc` / `.yarnrc.yml` 承载构建配置（`legacy-peer-deps`、registry
等），不因潜在凭据整文件剥离；`safe_extract` 改为**内容级过滤**——
`_auth` / `_authToken` / `_password` / 裸 token / `yarn npmAuthToken` /
`npmAuthIdent` 认证行在解压前剥离，命中记入 `content_filtered`（仅行号，
不含内容）。文件无法按 UTF-8 解码时保守**整文件剥离**并记 `content_stripped`
——凭据不会未经检查进入镜像或构建上下文。

## 未识别 zip 风险提示

导入后若实例为 `pending`（未能识别运行形态），导入器会写入一条 `security` 事件：

> 该 zip 来源未经信任确认。zip 内可能包含构建脚本（npm postinstall、pip install 脚本、Dockerfile RUN）、挂载声明或对外服务，存在供应链与运行时风险。请在确认来源可信后，再执行构建或启动；uncertain 实例默认保持 pending，不会自动构建或启动。

提示用户在 `lwa start` 前检查 `apps/<id>/current/` 的实际内容。

## 管理页绑定校验（`validate_manager_binding`）

`lwa manager on` / `lwa manager start` 时校验绑定地址与 token：

| 绑定地址 | 无 token | 有 token |
| --- | --- | --- |
| `127.0.0.1` / `localhost` | 允许 | 允许 |
| `0.0.0.0` / LAN IP / 通配 | **拒绝**（critical） | 允许 |

> 新工作区模板默认 `managerHost: 127.0.0.1`（仅回环）；旧模型/旧工作区才可能保留 `0.0.0.0`（局域网明文）。
> 无论新模型还是旧模型，绑定为 LAN/通配地址都**必须存在 token**，否则拒绝启动。新模型远程管理还须管理面范围授权（`lan` / `tailscale`）、内部 HTTPS 与允许来源/网段，远程请求必须携带 token。首次在绑定远程地址启动时会自动生成 token；若手动删除 token 文件又绑定到 LAN，启动会被拒绝，强制用户先解决鉴权。

* token 文件：`run/manager-token.json`，权限 `0600`。
* 应用日志（`logs/lwa.log`、`logs/manager.log`）同样收紧为 `0600`，且**不落盘完整 token**
  （仅 CLI 终端打印）。查看管理页运行日志用 `lwa manager logs`。
* 轮换：删除 `run/manager-token.json` 后 `lwa manager off && lwa manager on`（旧 token 立即失效）。
* API 传 token 支持 `Authorization: Bearer`、`X-LWA-Token`，以及 `?token=` 查询参数
  （管理页新标签等）；**查询参数会进入浏览器历史 / Referer / 应用与外部代理日志**，属有意保留的便利通道，日常优先用 Header。V0.11.6 起，LWA 生成的 Caddy 访问日志、全局错误日志与重定向 `Location` 统一脱敏删除查询参数 `token`、请求头 `X-Lwa-Token`、`Referer` 与响应头 `Location`；旧模型残留站点片段由冷启动迁移并由 `lwa doctor` 告警，但不会追溯清理历史轮转文件、既有错误日志、应用自身日志或外部代理日志。详见 [管理页鉴权](manager-page.md#鉴权)。
* **回环写请求鉴权（BUG-1363 收紧，原 BUG-295 同源放行已取消）**：本机 `GET`/`HEAD`/`OPTIONS` 仍可免 token；本机任何写请求（POST/PATCH/DELETE/…）都必须携带有效管理 token（`Authorization: Bearer` 或 `X-LWA-Token`），不再信任可伪造的 `Origin`/`Sec-Fetch-Site`，缺失/无效返回 403 `csrf_forbidden`；Agent 凭据不能调用管理写接口。
* **DNS rebinding Host 校验（BUG-576）**：loopback 免鉴权判定 = 客户端地址为回环 **且** Host 头主机名属于 `127.0.0.1` / `localhost` / `::1`；攻击者域名解析到 127.0.0.1 时浏览器虽视为同源，也无法借免 token 路径发起写操作（缺 Host 头的非浏览器客户端放行）。
* **WSL NAT 回环身份不可信（BUG-980）**：Windows portproxy → `127.0.0.1` 的回环转发会丢失真实来源，peer/Host/XFF/Origin 均不能证明本机身份。WSL NAT（或网络模式探测失败，fail-closed）时回环免 token 豁免整体停用——所有 `/api/*` 须有效 token，`/api/health` 的 `workspaceRoot` 凭 token 解锁（CLI 归属探测自动携带工作区 token）；`pick-directory` 等本机专属能力在该模式下不可用。Agent M1 通道（`/api/agent/v1/*`、`lwa mcp`）消费同一信任状态：不可信时整体 `permission_denied`，有效 token 不解锁（BUG-983）——M1 没有「仅凭 token」的远程通道。信任判定在 manager 启动时以单条 `wslinfo --networking-mode` 轻量探测完成并施加短超时（BUG-982），探测失败即 fail-closed，不以完整网络诊断阻塞启动。WSL mirrored 与非 WSL 平台维持既有豁免。
* **原生目录选择（IMP-051）**：`POST /api/pick-directory` **仅 loopback** 客户端可用（即使持有有效 token，局域网也 403 `loopback_required`），防止远程触发宿主机 GUI 对话框。

## 默认资源限制

容器限额由实例 **`resourceProfile`**（IMP-018）映射为 Compose `mem_limit` / `cpus`（常见：`small`=256m/0.5、`medium`=1g/1.5 等，见 [runtime-workspace](runtime-workspace.md#资源档位imp-018)）。`local-web.yml` 的 `defaultResourceLimits` 仍为配置默认值参考：

```yaml
defaultResourceLimits:
  memory: 512m
  cpus: "0.75"
```

* 防止单实例吃满小主机内存/CPU（实际生效以实例档位为准，多数并非 512m）。
* 每实例 `restart: unless-stopped`，崩溃自动重启。
* 构建并发限流（`buildConcurrency: 1`），避免并发构建 OOM。

## 非 root 容器（issue #20）

生成的容器默认以非 root 身份运行，采用**宿主数据目录 UID/GID 对齐**方案
（`/app/data` 是宿主 bind mount，运行时属主由宿主目录决定，镜像构建期的
`chown` 会被覆盖，故不能靠镜像内建用户解决）：

* 目标身份统一取实例 `apps/<id>/data/` 目录的宿主属主（UID:GID），
  Dockerfile 末尾生成 `USER <uid>:<gid>`（Docker 支持数字形式，不要求
  镜像内存在同名用户）并以 `ENV HOME=/tmp` 提供可写 HOME；
* Compose 服务再加一层 `user: "<uid>:<gid>"`，覆盖镜像默认用户，防止
  模板漂移回 root；两侧使用同一解析结果（`container_identity` 模块）；
* rebuild 前预检：`runAsNonRoot=true` 而 `data/` 属主为 root 时**在停止
  旧容器之前**直接拒绝，提示先 `chown` 修正属主；
* 旧实例（manifest 缺 `container.runAsNonRoot` 字段）按 legacy root 运行
  并告警，不做一次性强制切换；通过写权限检查的实例经
  `lwa migrate-user <id>` 显式迁移，确需 root 兼容可 `--root` 或在
  `local-web.json` 设置 `container.runAsNonRoot=false`。

容器内进程不具备 root 权限，即便应用有漏洞也降低了逃逸面。

## Full Profile 权限契约（IMP-033）

* LWA 控制面（CLI / manager / daemon / gateway）以 **`serviceUser`** 运行，不要求 root。
* Docker 权限：通过 docker 组（或 Rootless / Desktop socket）获得；能力不足时观测写 `unknown`，
  **禁止**把运行中容器误标 stopped；管理页与 API 对容器生命周期 **fail-closed**（`capability_denied`）。
* Caddy：Full 下必须由本工作区 LWA 托管；系统 `caddy.service` / 外部占用 admin 端口（分配端口或 legacy `:2019`）fail-closed，
  不以 ACL 共享工作区给系统 Caddy 作为默认解法。
* `/api/health` 的完整 `capabilities` 仅对本机或已鉴权客户端可见；未鉴权局域网只见 `profile` 与 `overall`。
* `run/capability-*.json`、`full-setup-state.json`、token 等敏感运行态文件默认 `0600`。

## LWA 自身发出的探针请求

`lwa access review`（以及默认带复核的 `lwa gateway on` / `lwa gateway switch` / `lwa update` 收尾、`lwa doctor --access`）会对运行中的实例发起**不带凭据的 GET**：回环 `127.0.0.1:<hostPort>`、`lanUrl`、别名入口 `/<alias>/` 及其引用的绝对资源、页面 HTML/JS 写出的 `/api/...`（入口根与带别名前缀各一次），以及 container 实例的 `/<alias>/openapi.json` 与直连口 `/openapi.json`（IMP-070：正文上限 1 MiB、不跟随重定向）。只发 GET，不会替应用发 POST。实例启动与自愈的健康探测同样是对回环 `/` 的一次 GET。

* 探针请求带查询参数 `__lwa_probe=1`，访问复核的请求头为 `User-Agent: lwa-access-review`；它们会出现在实例的访问日志与容器应用日志里。来自回环的这类 GET 是 LWA 自身探测，不是外部扫描。
* `__lwa_probe` 只是浏览量统计的排除标记，**不做鉴权**：任何客户端带上该参数都不会被计入浏览量，浏览量不能当作审计日志。

## V1 不做的安全承诺

详见 [已知限制](known-limitations.md)。重点：

* **不做多租户隔离**：所有实例共享同一 Docker daemon 与主机内核。
* **不做网络隔离**：默认 bridge 网络，实例间可通信（V1 未启用自定义网络隔离）。
* **不做镜像签名校验**：基线镜像来自 Docker Hub，未做签名验证。
* **token 有周期轮换**：默认每 168h 自动轮换（IMP-046，可配 `managerTokenRotateHours`）；`lwa manager token` 可查询/取新 token。无多 token 宽限期、无细粒度角色权限。

## 网络可见范围安全边界（visibility v1）

- **管理面**：独立于应用发布，只允许 `local` / `lan`（明确 CIDR 集合）/ `tailscale`，禁止 `public`。所有请求先受管理面来源（允许网段或已核实 Tailscale 路径）、管理 Host 与入口范围校验；经网关转发或带转发头的请求不被视为本机直连，远程请求不能升级为本机 Agent。具体鉴权分层：
  - 管理页 HTML 外壳与静态资源（如 `/`、`/style.css`）：在允许的管理来源内可免 token 获取，便于远程浏览器加载页面；
  - `/api/health` 基础健康响应：允许来源内可免 token；完整 capabilities 仍仅本机或携带有效 token 时返回；
  - 业务与可见范围 API（如 `/api/instances`、`/api/visibility/*`）：远程读写必须携带有效 token（无 token 返回 `401`）；**本机读请求**（GET/HEAD/OPTIONS）在 loopback 可信且 Host 为本机时可免 token，但**本机任何写请求**同样必须携带有效管理 token（缺少返回 `403 csrf_forbidden`），不信任可伪造的 `Origin`/`Sec-Fetch-Site` 头；Agent 凭据不能调用管理 API 或 `/api/visibility/*` 写接口；`/api/agent/v1/*` 仅回环 + Header 凭据。
  - 两层 Caddy 隔离：工作区 Caddy 使用独立配置目录、独立 admin 端口（`run/admin-port`）与进程归属校验（`lwa_service_user` + 命令行 Caddyfile 属于本工作区），禁停/禁重载其他工作区或系统 Caddy；外部反代、隧道、系统防火墙与 DNS 仍由运维独立管理，不共享管理端口或凭据。
- **应用默认与导入**：只允许私有范围；导入参数与界面均拒绝 `public`，包内声明的 visibility/public/outlet 元数据被忽略并提示。
- **公网接入**：每工作区一个逻辑公网出口，每实例单独申请 `direct` 或 `loopback`；专用入口禁止复用普通别名入口、管理端口、实例端口池、备用别名、私网网关与 Caddy 管理接口。应用后端始终仅监听回环。
- **仅回环 `loopback`**：只监听明确回环地址供维护者自备代理/隧道回源；LWA 不检测代理、不登记域名/凭据、不读取第三方配置；代理不在线不会自动转为直接对外。
- **直接对外 `direct`**：只按明确授权的非回环地址与专用端口监听，不隐式增加 IPv6/全网卡，不接管 80/443、证书、DNS、防火墙或外部代理，不宣称公网必达。
- **撤回与资源保留**：撤回只撤销公网并保留私网；旧端口进入保留，不自动转给其他实例或跨重启/删除复活；停止、重载失败时如实报告“可能仍公开”，不把配置保存成功当作路由已生效。
- **网关门禁**：`builtin` 仅本机回环静态预览，不支持别名/内部 HTTPS/远程与公网专用入口；工作区 Caddy 使用独立配置、管理地址与进程归属检查，失败不会重载或停止其他工作区/外部 Caddy。冷启动按当前授权重建路由并同步清单/apply state；编译失败时拒绝启动而不是以空路由静默上线。
- **职责分工表**：LWA 负责工作区策略、实例身份/授权、资源保留、工作区 Caddy 渲染/reload/归属与自身监听诊断；操作系统/Docker 负责实际端口绑定、网络命名空间与权限；外部代理/隧道、DNS、公网证书、路由器端口映射与主机防火墙由运维负责，LWA 不检测、不托管、不宣称外部可达。
- **入口用途表**：`managerPort`（管理回环后端，新装 `17800`）仅本机；`managerTlsPort`（新装 `17943`）仅管理面远程 HTTPS；`staticGatewayPort`/`gatewayTlsPort`（新装默认 `17880` 分享/`17843` HTTPS）为共享别名/受限私网入口；HTTP 分享端口仅在显式授权的实例路径上监听，未授权时关闭且不作为授权来源；公网 `direct`/`loopback` 使用每实例独立专用网关端口；实例 `hostPort` 池（新装 `18000`～`18999`，共 1000 个；旧工作区保留原池直到显式迁移）为应用后端回环端口；Caddy admin 端口仅本机控制面。改端口号不改变用途，旧模型全量明文入口不会被推导为逐实例分享许可。
- **访问/错误日志脱敏与静态预压缩（V0.11.6）**：所有 LWA 生成的 Caddy 访问日志与全局默认日志按共享过滤器删除查询 `token`、`X-Lwa-Token`、`Referer` 与响应 `Location`，并保留 JSON 结构与轮转；全局 `log default` 覆盖 `http.log.error.*`，旧模型残留 `sites/*.conf` 在冷启动迁移并由 `lwa doctor` 巡检，历史文件与既有错误日志、应用/外部代理日志不由 LWA 接管。静态预压缩默认关闭，仅在显式配置 `staticPrecompress` 时用于前端构建产物，用户可编辑静态目录不启用；侧车解压校验一致后才原子替换，不删除原文件或构建产物已有压缩资产，同名冲突时校验或中止。
- **逐实例私网 HTTP 分享（V0.11.4）**：`httpShareScopes` 只能是已授权私网 `lan`/`tailscale` 的子集，默认空；未授权、Caddy/内部 HTTPS 不可用、网关受限/阻断或证据过期时拒绝开启，绝不将 HTTPS 主入口降级为默认 HTTP。分享监听按已声明别名/根路径专口与来源网段渲染，未知路径返回 403/404 且不转发上游；撤销范围只移除对应路径，最后一条路径移除后关闭该监听且重启不复开。纯分享启停不把 HTTP 专属名称加入 TLS SAN、不触发重签；旧配置全量明文、旧转发/代理映射、不得冒充分享授权。诊断把缺失、多开、协议/TLS 错配、撤销残留与证据不足分开报告，回滚保留授权撤销结果与未清理监听风险。
- **旧转发残留风险**：换网、迁移、撤回或删除实例后，宿主机/Windows portproxy/路由器/外部反代上的旧端口映射不会由 LWA 自动清理，旧地址可能仍指向新监听或其他服务；须由运维核对并解除外部映射，LWA 仅在维护者显式确认后才释放端口/别名保留（`retracted_reserved`）。
- **直开/同源风险**：`direct` 公网入口默认明文，暴露面取决于地址绑定与专用端口；`loopback` 仅本机回环，不是互联网链接。浏览器同源请求可携带本机凭据，管理页静态资源/同源脚本与远程接入须避免把管理 token 暴露给不受信页面或外部代理日志；`?token=` 会进入历史/日志，日常只用 Header。
