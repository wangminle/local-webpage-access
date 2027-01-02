# Runtime 工作区说明

`lwa init` 会在你指定的目录（例如本仓库下的 `runtime/`）创建 **Runtime 工作区**——这是 lwa **实际运行时的项目文件夹**，所有导入的 zip、实例数据、日志、端口登记与管理页状态都落在这里。

> CLI 会自动向上查找包含 `local-web.yml` 的目录作为当前工作区。在 Runtime 目录内执行 `lwa` 命令即可，无需每次加 `-w`。

> **改名 / 搬目录**：优先 `lwa workspace relocate`（IMP-042）；人工逃生舱见 [工作区迁移手册](workspace-rename.md)。

## 快速上手

```bash
cd runtime          # 进入工作区（示例路径；也可用下面的 --workspace 免 cd）
lwa setup           # 可选：检查宿主机工具（default，无需工作区）
lwa init            # 首次：生成目录与配置（已 init 可跳过）
# Full：lwa init --full --yes，或先 init 再 lwa setup --full --yes
lwa doctor --profile full   # Full 环境建议
lwa manager on      # 管理页（默认 init 后自动拉起，端口 17800）
lwa import inbox/xxx.zip --name my-app
lwa start my-app
lwa list
```

### 指定工作区的四种方式（V0.9.7）

按优先级从高到低：`lwa --workspace <dir> <命令>`（或 `-w`，一次性的显式指定）→ 当前目录向上找到 `local-web.yml`（cd 进工作区的传统方式）→ `LWA_WORKSPACE` 环境变量 → `lwa workspace use <dir>` 保存的默认工作区（`~/.config/lwa/default-workspace`，`lwa workspace use --clear` 清除）。都未命中时提示以上四种方式，不会在项目目录里误建第二套工作区。多工作区主机或从任意目录操作时优先用 `--workspace`。

管理页：新工作区默认仅回环监听 http://127.0.0.1:17800/（`managerHost: 127.0.0.1`、`instanceBindHost: 127.0.0.1`，应用默认私有范围为 `[]`）；本机读免 token，任何本机写请求与管理 API 均须携带当前管理 token（不信任可伪造的 Origin/Sec-Fetch-Site）。旧模型/旧工作区才可能默认 `0.0.0.0:17800` 明文。新模型远程管理需显式授权 `lan` / `tailscale` 管理范围并启用内部 HTTPS，经受限来源访问且携带 token；`/api/health` 带 token 才返回完整 capabilities。

---

## 顶层目录一览

```
runtime/                      ← 工作区根（Runtime 根目录）
├── local-web.yml             ← 全局配置（端口池、管理页、静态网关、profile/serviceUser 等）
├── inbox/                    ← 待导入 zip 投放区（daemon 监听；成功→processed/，连续失败→failed/）
├── apps/                     ← 已导入实例（每个子目录一个实例）
├── registry/                 ← SQLite 全局索引（local-web.db）与构建闸门（build-locks.db）
├── static-gateway/           ← 静态网关配置（Caddyfile、sites/aliases 片段、visibility-routes.json 等）
├── logs/                     ← 工作区级日志：lwa.log / manager.log / daemon.log / gateway.log / static-access.log
├── run/                      ← token、服务状态、可见范围 apply state/迁移日志、端口与 admin 登记、pageviews.db、capability-*.json
├── templates/                ← 网关/配置模板副本（如 static/caddy_site.conf.tpl、local-web.yml.example）
└── skills/                   ← 从包内复制的大模型 Skill 文档
```

### `inbox/`

- **用途**：放置待导入的 `.zip`；`lwa import inbox/foo.zip` 或 daemon 自动导入。
- **注意**：zip 内若含 `node_modules` 等大目录，导入时会 **自动剥离**可重建依赖；仍保留 zip slip / 符号链接安全审计。
- **归档（IMP-011）**：daemon 导入成功（started/pending/conflict 终态）后会把 zip 物理移入 `inbox/processed/`（同名加时间戳），从扫描视野移除，避免重复导入与 `-2/-3` 冗余实例；slug 冲突时不再自动改名，而是记事件并提示用 `lwa import <zip> --update <slug>`。
- **死信（BUG-297）**：同一 zip 指纹连续导入失败达到阈值（默认 5 次）后，daemon 将其移入 `inbox/failed/` 停止无限重试；修好后移回 `inbox/` 根目录即可再试。详情见 `logs/daemon.log`。

### `apps/<instance-id>/`

每个导入成功的实例一个目录，`instance-id` 一般为 slug（如 `voiceprint-v3-demo`）。

| 路径 | 用途 |
| --- | --- |
| `source/original.zip` | 导入时保存的原始 zip 副本 |
| `current/` | 解压后的项目源码（扫描、构建输入） |
| `public/` | 静态托管根目录（纯静态或前端 build 产物同步于此） |
| `data/` | 持久化数据（如 SQLite bind mount 对应目录；导入时为空） |
| `logs/` | 实例分类日志：`build.log` `run.log` `gateway.log` `import.log` `scan.log` |
| `docker/` | 容器实例的 `Dockerfile`、`compose.yaml`、`.env` |
| `local-web.json` | 实例 manifest（名称、技术栈、端口、运行态等） |

### `registry/local-web.db`

- **用途**：SQLite 全局 registry（instances / ports / events / builds / resources 等）。
- **关系**：`local-web.json` 是实例目录内的真相文件；registry 是管理页与 `lwa list` 的查询索引。
- **同目录**：`registry/build-locks.db` 为构建队列跨进程闸门（DEV-047），CLI / 管理页 / daemon 共享。

### `static-gateway/`

- **用途**：共享静态网关配置。
- **Caddy 模式**：旧模型使用 `sites/<id>.conf` 与 `aliases/<id>.conf` 片段；新模型（`visibility`）由当前授权重新编译并原子写成主 `Caddyfile`，同时落盘取证清单 `static-gateway/visibility-routes.json`（不要手工编辑，勿作为运行真源）。站点块开启 JSON access log（`logs/static-access.log`：别名按路径前缀归属，无别名静态按 host 端口归属，IMP-024/028）；V0.11.6 起日志统一用 Caddy `format filter` 脱敏（删除查询 `token`、`X-Lwa-Token`、`Referer`），保留轮转与 JSON 结构。显式启用 `staticPrecompress` 的前端构建产物会同步生成 `.gz`/`.zst`/`.br` 侧车并写入 `manifest.static.precompressed`。
- **builtin 模式**：每个静态实例仍占独立 hostPort，由内置 `http.server` 子进程服务；**不支持**路径别名统一入口。设置别名会被 **IMP-022 拦截报错**（仅清除别名允许）；访问请用 hostPort。

### `logs/`

- **用途**：工作区级日志（IMP-034）：
  - `lwa.log` — CLI / 通用操作；非 CLI 来源（daemon / manager / Agent 通道）的操作阶段（`lifecycle_stage`）也会按来源镜像一份到此，行首带 `source=`（issue #16、issue #59 / S2-08；完整 daemon 日志仍在 `daemon.log`）
  - `manager.log` / `daemon.log` / `gateway.log` — 各后台进程
  - `static-access.log` — Caddy JSON access log（别名入口 + 无别名静态直连端口；浏览量 IMP-024/028）
- 排障对照见 [FAQ · 症状→日志](faq.md#症状--日志文件--命令imp-034)。

### `run/`

- **用途**：运行态元数据，例如：
  - `manager-token.json` — 管理页 API token（0600；本机写请求/管理 API 也须携带）
  - `agent-token.json` — 受限 Agent/MCP 凭据（0600；仅 `/api/agent/v1/*` 可用，不能调用管理写 API）
  - `admin-port` — 本工作区 Caddy 独立 admin 端口登记
  - `visibility-gateway-state.json` — 可见范围路由 apply state（`status`/`stage`/`applied_digest`/`applied_plan`/`block_reuse`；冷启动重建后同步）
  - `visibility-migration-journal.json` — 整套迁移/恢复日志；存在未完成状态时诊断给出下一步
  - `manager.json` — 管理页后台进程状态；`manager-start.lock` 串行化 `manager on`，
    `manager.instance.lock` 为管理页运行态单实例锁（内核文件锁；两把锁的文件创建后
    长期保留、不会删除，崩溃残留无需人工清理，BUG-193/641/642）
  - `daemon.json` / `daemon.lock` — daemon 开关与 watcher 锁
  - `gateway.json` — Caddy 网关后台服务态（IMP-010）
  - `caddy.pid` — Caddy master pid（`caddy start --pidfile` 写入）
  - `pageviews.db` — 浏览量聚合、page 过滤、独立 IP 与摄入游标（IMP-024～026）
  - `capability-manager.json` / `capability-daemon.json` / `capability-gateway.json` — 各进程真实身份写入的能力缓存（IMP-033；CLI 不得冒充）
  - `full-setup-state.json` — Full Profile 安装进度与 `sessionRefreshRequired` 等状态
  - `pkg-cache/<包管理器>/` / `source-health.json` / `build-owners/<id>.json` — 宿主前端构建的包管理器缓存（独立于 `current/`，超时重试不必重装全部依赖）、下载源失败与冷却记录、手动构建 owner 标记（daemon 自愈据此让路；进程退出或超时后自动失效，V0.9.10）

## 网关与开机自启

- **Caddy 网关生命周期（IMP-010）**：`lwa gateway on/off/status` 管理工作区 Caddy master
  （以 `run/admin-port` 登记的工作区独立 admin 端口探活为存活信据，旧工作区兼容 `:2019`）；
  `lwa manager on` 在满足启动前提时按配置按需联动 `maybe_start_gateway` 拉起网关（不绕过可见范围与恢复守卫）。
  **default** 档在未启用内部 HTTPS 时无 Caddy 可回退 `builtin`（新模型下仅限本机回环预览）；V0.11.3+ 新装默认开启 `gatewayTls: internal`，缺 Caddy 时不会静默降级明文，需安装 Caddy、或显式执行 `lwa gateway switch builtin`（暂停内部 HTTPS 并通过 `gatewayTlsSuspended: internal` 暂存，切回 `caddy` 时自动恢复，切至受限本机预览）或使用 `lwa init --static-gateway builtin`；**Full** 档要求 Caddy 严格可用，不静默降级。
- **daemon 自愈（DEV-042 / IMP-033）**：watcher 启动时与每 `DEFAULT_SUPERVISE_INTERVAL`（60s）
  执行一次 `reconcile()`，恢复 `desired=running` 但状态偏离（stopped/failed/gateway_down
  等）的实例——builtin 静态进程死了重新 spawn、容器走轻量 start。观测失败
  （`permission_denied` / timeout / unknown）或 Full Profile `overall≠ready` 时**跳过容器自动纠正**。
  Caddy 后端且网关被显式关闭（`lwa gateway off`）时跳过 caddy 静态实例，避免与手动停止冲突。
- **开机自启（IMP-030）**：优先 `lwa autostart install [--with-caddy]`（见 [autostart.md](autostart.md)）；
  `lwa setup --autostart` 为兼容旧入口。macOS launchd / Linux·WSL systemd user unit。
  **Windows 原生不受支持**；仅可在 WSL2 内安装自启，Windows 宿主侧只需注册「登录时唤醒 WSL」任务（见 autostart.md）。

### `templates/`、`skills/`

- **templates/**：`lwa init` 复制的包内模板，当前主要为 `static/caddy_site.conf.tpl`（静态网关站点片段）与 `local-web.yml.example`。Dockerfile / Compose 由代码内模板（`dockerfile_templates.py` / compose 生成逻辑）按实例写出到 `apps/<id>/docker/`，不在工作区 `templates/` 下维护可编辑副本。
- **skills/**：AI 助手协作用 SKILL.md，描述 import/start/排障等流程。

---

## 容器实例：资源档位与业务密钥

### 资源档位（IMP-018）

scanner 推断的 `resourceProfile` 会映射为 Compose `mem_limit` / `cpus`，写入实例 `docker/.env`（`${MEMORY_LIMIT}` / `${CPU_LIMIT}`）：

| 档位 | 内存 | CPU | 适用 |
| --- | --- | --- | --- |
| `tiny` | 128m | 0.25 | 纯静态/极轻量（静态实例不走容器，映射仅作对称） |
| `small`（默认回退） | 256m | 0.5 | 普通 Web 后端（FastAPI/Flask/Django 基础栈） |
| `medium` | 1g | 1.5 | 含重依赖（lancedb/pyarrow/torch/openai …）或 streamlit/gradio |
| `heavy` | 2g | 3 | 预留高档位（scanner 不自动赋予，可由 skill 手动提升） |

- **自动升档**：scanner 命中重依赖（`lancedb / pyarrow / torch / transformers / tensorflow / openai / anthropic / chromadb / pymilvus`）会自动升 `medium`（只升不降）。
- **改档位**：编辑 `apps/<id>/local-web.json` 的 `resourceProfile` 后 `lwa rebuild <id>` 重新生成 compose（mem_limit 随档位生效）。
- **未知档位**回退 `small`，保证 Compose 始终拿到合法限制。

### 业务密钥与 `.env.local`（IMP-015）

容器实例的 `docker/.env` 由 lwa 生成（端口、`DATABASE_URL`、资源限制等基础设施变量）。**业务密钥**（API key、第三方 token）不要写进 `.env`，改用 `.env.local`：

1. 源码根有 `.env.example` → 导入时自动复制为 `docker/.env.example`（不覆盖）。
2. 按提示把密钥填入 `docker/.env.local`（**缺失不报错**——compose `env_file` 用 `required: false` 可选注入）。
3. compose 启动顺序：`.env`（基础设施）→ `.env.local`（业务密钥，可选）。

```bash
# 导入含 .env.example 的项目后
cp apps/<id>/docker/.env.example apps/<id>/docker/.env.local
$EDITOR apps/<id>/docker/.env.local   # 填 OPENAI_API_KEY 等
lwa restart <id>
```

`.env.local` 不进 git（含密钥），由用户自行保管与备份。

**修改或删除 `.env.local` 后，下一次 `lwa start` / `restart` / `recover` 会自动生效**（BUG-992）：运行配置指纹包含该文件的内容，仅运行配置变化时会触发轻量 recreate（`up --force-recreate` 注入新环境，**不重建镜像、保留数据卷**）。基线已是 v3 且部署指纹均未变化时，无需 recreate；升级旧基线、源码或镜像等变化须按实际部署决策处理。

部署成功后会保存一份受限权限的业务环境恢复副本。新容器启动或必选探针失败时，回滚使用这份副本恢复旧环境（BUG-998）。升级前的旧实例若尚无副本，且无法用 v3 指纹证明当前环境与上次成功部署一致，本次替换会在停机前中止，旧容器继续服务。v2 及更早的指纹未覆盖业务环境，因此需要用官方迁移命令补记（issue #154）：

```bash
lwa env record <实例ID>            # 比对运行容器环境与 docker/.env.local，一致才补记
lwa env record <实例ID> --force    # 不一致且你已核对后，显式确认仍然记录（记审计事件）
```

`lwa env record` 读取运行容器的 `Config.Env`，只比对 `.env.local` 中出现的键（镜像或 compose 自带的其他变量忽略）。全部一致时写入受限权限（0600）的恢复副本并记审计事件；有差异时**不记录**，只列出键名（不打印取值，避免泄漏密钥）。含 `$` 插值或继承宿主环境的键无法逐键证明，也按差异处理。只有当你核对后确认现场 `.env.local` 确实是上次成功部署的内容，才使用 `--force`；如果文件已被改坏，应先恢复文件。已有记录时该命令不会覆盖。有可恢复环境的旧实例首次运行会因指纹升级（v2→v3）一次性 recreate。

### 旧实例升级到 v3 运行配置指纹

v2 及更早的基线没有记录 `.env.local`，即使升级时没有修改该文件，也不能据此证明
容器里的业务环境与文件一致。升级 LWA 本身不等于所有应用容器都已完成迁移；
下一次 start / restart / recover（包括 daemon 自愈恢复）可能触发容器替换。
请为首次迁移安排维护窗口，逐实例操作：

1. 记录实例 ID、镜像 ID、容器 ID、端口、别名和当前业务可用性，备份持久数据及
   `.env.local`（原先不存在也应记录）。环境文件可能包含密钥，备份须限制访问。
2. 确认有可恢复的旧业务环境。若提示“缺少可恢复的旧业务环境记录”，旧容器会保留；
   对该实例执行 `lwa env record <id>`（旧容器必须已创建；一致才补记，不一致只列键名，
   核对后才可加 `--force`）。补记后重试第 3 步。不要手改指纹或手工创建 `.env-good`
   来跳过保护。
3. 对目标实例执行 `lwa restart <id>`（停止的实例用 `lwa start <id>`）。仅运行配置
   变化且 Compose、生成的 `.env` 与原容器镜像仍可用时，走轻量 recreate，保留端口和
   持久卷；缺少这些条件可能回退完整重建，源码等构建输入变化也可能触发重建。
   替换中断时长取决于应用启动和健康检查，不承诺固定秒数。
4. 操作后核对端口与别名、页面及关键资源、健康检查、业务数据读写；轻量 recreate
   应保持镜像 ID 不变、容器 ID 改变。新容器或必选探针失败时检查回滚结果，确认旧业务
   恢复后再处理下一实例，不把“命令返回”或“容器 Up”单独作为验收通过。
5. 成功后会记录 v3 基线。随后部署输入均未变化的 start / restart 不应再次因本次
   指纹迁移而替换容器。`source_freshness` WARN 需另行核对源码并安排同步重建，
   无需为消除告警把所有业务实例一起重建。

---

## 与端口、访问地址的关系

| 服务 | 新装默认端口（旧配置兼容） | 新模型（含 `visibility` 段）说明 |
| --- | --- | --- |
| 管理页（本机后端） | `17800` | `local-web.yml` → `managerPort`；新模板固定仅监听 `127.0.0.1` |
| 管理页（远程内部 HTTPS） | `17943`（旧 `9443`） | `local-web.yml` → `managerTlsPort`；授权管理面 `lan`/`tailscale` 且启用内部 HTTPS 后对外提供 |
| Caddy Admin 接口 | `run/admin-port`（旧工作区 `2019`） | 仅监听 `127.0.0.1`，供工作区独立重载与探活，禁止对外暴露 |
| 受限网关入口 | HTTPS `17843` / HTTP 分享 `17880`（旧 `8443` / `8080`） | 路径别名/私网网关入口；`gatewayTls: internal` 时默认 HTTPS，HTTP 分享端口无逐实例授权时不监听 |
| 实例后端 | `18000–18999`（旧 `18000–19999`） | `portPool` 内分配，每实例一个 hostPort；新模型固定仅本机回环（`instanceBindHost: 127.0.0.1`） |
| 私网访问入口 | 别名 `/<alias>/` 或受限网关专用端口 | 按实例私网范围（LAN/Tailscale）授权后生效；无别名实例由网关分配专用端口，不暴露后端 hostPort |
| 公网专用入口 | 按发布预览确认的专用端口 | 每实例显式选择 `direct` 或 `loopback` 方式后生成；回环方式只提供本机 `127.0.0.1` 入口 |

WSL2 NAT 模式下表中远程客户端使用的 `<LAN-IP>` 是仅 Windows 宿主可达的 guest 地址，局域网入口需 Windows 侧转发，见[已知限制 · LAN 访问与防火墙](known-limitations.md#lan-访问与防火墙)。新模型下应转发实际获授权的网关/专用入口端口，而不是实例后端 hostPort。

每个实例 hostPort **独立**，可同时 running（见 IMP-004）。路径别名（IMP-006 / IMP-014）为**可选**：未设置别名时，私网授权会由受限网关分配专用入口端口。**设置别名需要 Caddy**（IMP-022）；容器实例须先 `lwa start` 拿到 hostPort 再 `lwa alias set`。

> **旧模型/旧工作区**（没有 `visibility` 段的未迁移工作区）才可能出现 `instanceBindHost: 0.0.0.0`，并沿用旧语义：`http://<LAN-IP>:<hostPort>/` 直连实例后端，以及 `http://<LAN-IP>:<staticGatewayPort>/<alias>/` 路径别名并存。旧模型仅作只读/迁移输入，建议先 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换；新工作区不要设置 `0.0.0.0`。

设置方式：

```bash
# 导入时指定（静态/前端与容器均可；容器由导入器先写 routeHost，首次 start 生成别名片段）
lwa import inbox/foo.zip --path-alias my-demo

# 导入后修改（静态或 docker-compose）
lwa alias set <id> new-slug
lwa alias clear <id>

# 或在管理页实例列表 → 操作区「路径别名」
```

详见 [管理页说明](manager-page.md)、[运维手册](operations-playbook.md)。

---

## 本仓库中的 `runtime/` 示例

开发仓内的 `runtime/` 即一个真实工作区，当前可能包含：

- 实例 `demo-static`（18000）
- 实例 `voiceprint-v3-demo` / 声纹管理页面 V3 演示（18001）
- 管理页监听 17800

该目录通常 **不提交 Git**（已在 `.gitignore`），仅作本地运行与演示。

---

## 开发期：lwa 源码更新后如何重载

V0.4.0 起优先运行 `lwa update`。当前实现已包含管理页路径别名在线修改（IMP-006 WBS 006.07~006.10）。**V0.8.0 / IMP-063** 起 `lwa update` 为**一键更新通道**：自动 `fetch → 固定候选 OID → git merge --ff-only → pip install -e .`，HEAD 变化后由**新解释器接力**执行 Runtime 后半段（skills 同步、配置补齐、重启、复核），不再需要先人工 `git pull`；断网/代理失败降级 warning 仍可离线刷新（`--no-pull` 显式跳过源码阶段；`--check` 只探测远端版本；tracked 脏/分叉/状态未知/detached/浅历史会拒绝快进并结构化报错，且在 pip/重启前直接失败返回）。服务重启按**三态 reconcile**（IMP-059）：运行中→重启；`run/*.json` 标记 enabled 但意外未运行→自动拉起并标注「意外未运行（中断约 X），已恢复」；enabled=false→跳过（`--no-reconcile` 仅排障用）。**若开机自启单元在管，会走 `coordinated_restart`/`coordinated_start`（监督器 `kickstart -k` / `systemctl restart`/`start`），保证单一进程**，勿再手搓 `off && on` 与 KeepAlive 抢锁。**V0.7.1** 起：若正在导入（zip / 文件夹），重启前会等待 `run/import.lock` 释放（约 180s），超时则跳过重启以免打断导入。Full Profile 收尾会验收合并后的能力缓存。**改仓库代码后仅 `pip install -e .` 不够**——管理页、daemon、gateway 等后台子进程仍跑旧代码；无代码更新、只需让三服务加载当前代码时，用 `lwa services restart`（V0.8.16，issue #33：协调重启、保留自启意图，`lwa doctor` 的 `service_version_drift` 会提示这类版本漂移）。

升级收尾（IMP-038）：后台重启后会 **access refresh**，并默认跑一次轻量 **access review**（可用 `--no-review-access` 跳过）。DHCP 换网后的 LAN 漂移另见 [运维手册 §7.2](operations-playbook.md)；AI 协作流程见 Skill **`lwa-review-access-urls`**。

```bash
# 推荐：一条命令完成工作区热重载（已与自启协调）
lwa update

# 跳过升级后的访问复核（仅刷新地址）：
# lwa update --no-review-access

# ── 仅当 lwa update 失败时的手动兜底 ──
# 仓库根：刷新 editable 安装（用 lwa 所在 venv 的解释器；裸 pip 在未激活 venv 时会落到系统 pip）
.venv/bin/python -m pip install -e .

# 工作区：重启 lwa 自有服务
cd runtime
# 自启在管时：按服务停用自启再手搓 off/on，否则 KeepAlive/Restart 会立刻拉回旧进程；
# 恢复时同样按服务启用，避免顺带开启原本停用的其他服务（BUG-647）
lwa autostart disable --service manager
lwa manager off && lwa manager on
lwa autostart enable --service manager
lwa autostart disable --service daemon
lwa daemon off && lwa daemon on    # 若启用了 daemon
lwa autostart enable --service daemon

# 可选：托管/import 逻辑变更时重启业务实例
lwa restart <instance-id>

lwa version && lwa doctor --access
```

AI 助手可参照 Skill **`lwa-update-runtime`**（`lwa init` 后会复制到工作区 `skills/`）。V0.4.0 起优先使用 `lwa update` 自动完成上述步骤；升级后请确认管理页 `/api/health` 的 `version` 与 `lwa version` 输出一致，且实例列表可见「路径别名」按钮。手动命令仅作为排障兜底；细节见 [开机自启](autostart.md)「停服与自启的协调」。

---

## 相关文档

- [README](../README.md) — 安装与命令总览
- [运维手册](operations-playbook.md) — 网关选型、冗余清理、容器别名、浏览量、Caddy 排障
- [工作区迁移](workspace-rename.md) — `lwa workspace relocate` + 人工逃生舱（DOC-081 / IMP-042）；V0.6.12 起另见运维手册 §8.1 裸 mv 防复发与 doctor `workspace_path_consistency`（V0.6.13 加固 registry SKIP / 挂载查询 fail-safe）
- [管理页说明](manager-page.md)

## 网络可见范围（visibility v1）

`local-web.yml` 的 `visibility` 段定义工作区策略：

```yaml
visibility:
  version: 1
  management:
    scope: local          # local | lan | tailscale；禁止 public
    networks: []         # scope=lan 时必填 CIDR 列表
  applicationDefault:
    private: []          # lan / tailscale 子集；仅新实例采用，不追溯
  outlet:
    enabled: false       # 逻辑公网出口默认关闭；空出口不代表任何应用已公开
  lanNetworks: []        # 工作区级应用 LAN 授权网段（CIDR）；独立于管理面 scope
```

- 兼容别名：旧配置顶层 `applicationNetworks` / `appNetworks` / `applicationLanNetworks` / `appLanNetworks` 或 `applicationDefault.networks` 会提升为 `lanNetworks`；同一字段重复出现拒绝。`management.scope=lan` 的旧配置网段仍兼容作为应用 LAN 网段。
- 实例级策略包含 `private`、`public` 及可选 `lanNetworks`（逐实例覆盖 LAN 网段）；显式传空列表 `lanNetworks: []` 表示清空该实例覆盖，省略字段（如 API/Agent 局部编辑）保持现有覆盖。
- 新工作区默认 `managerHost: 127.0.0.1`、`instanceBindHost: 127.0.0.1`，管理面仅从本机回环直连可用；本机恢复地址始终为 `http://127.0.0.1:<managerPort>/`。
- 未包含 `visibility` 段的旧工作区继续按旧模型运行，不会被自动迁移；需要先执行只读预览 `lwa workspace visibility-migrate-preview`，再按清单备份确认切换。
- 实例身份、私网授权、公网授权、端口保留与操作审计保存在 SQLite registry；路由清单位于 `static-gateway/visibility-routes.json`，不要手工编辑。
- `inbox/` 投递与导入只采用显式 `--visibility` 私有参数或工作区应用默认值；包内声明的 visibility/public 元数据会被忽略并提示。
