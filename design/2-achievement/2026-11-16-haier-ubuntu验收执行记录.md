# haier-ubuntu（H-UBU）验收执行记录

日期：2026-11-16。对象：`design/3-plans/2026-11-16-待完成测试与多机验收清单.md` 第 2.2 节。执行机：`haier-ubuntu`（原生 Ubuntu 24.04 x86_64 物理机，同时承载两个生产容器）。被测代码：`fbbc94d`（V0.10.1-Build6574）+ macmini 工作区未提交改动（#154 / #155 / #156 / BUG-1031 收尾 #157），以隔离 checkout 方式部署到 haier，不触碰其生产工作区 `~/local-webpage-access`。

## 0. 结论

| 项 | 结论 | 摘要 |
| --- | --- | --- |
| **A. #155 / #156 Ubuntu 只读复核** | **PASS** | 生产工作区真实实例复核 `overall=ok`、无 `notes`、无 `findings`；隔离工作区构造出「仅 notes」实例保持 `ok`、`portDirectBlank=true`，与真实 `findings` 共存时升 `WARN` |
| **A. Ubuntu 全量 pytest** | **PASS（无产品回归）** | 首轮 15 failed / 4953 passed / 29 skipped；全部 15 项均定位为环境前置（缺 `mcp` extra、uv venv 无 `pip`、1 项并行偶发）；补齐前置后 15 项全通过，第二轮全量回跑见 §2.3 |
| **B. #154 / CHK-516 真实 v2 旧实例端到端迁移** | **PASS（5/5 步骤）** | V0.9.13 部署的真实 v2 容器实例：`rebuild`/`restart` 被阻断且旧容器继续服务 → 差异拒绝且只列键名 → 恢复后 `env record` 生成 0600 last-good 与审计 → `rebuild` 放行、指纹升 v3、业务数据与入口保留 → `--force` 对照审计留键名不留取值 |
| 未完成 / 受阻塞 | 无 | 无 NOT_RUN 项 |

原始命令输出保存在 `design/2-achievement/2026-11-16-haier-ubuntu证据/`（从执行机原样拷回）。

## 1. 环境与版本事实

### 1.1 主机与工具链

| 项 | 值 |
| --- | --- |
| 主机 / 系统 | `uhome-linux-21052979`（SSH 别名 `haier-ubuntu`，10.181.224.39）；Ubuntu 24.04.5 LTS；kernel 6.8.0-149-generic；x86_64 |
| Docker / Compose | Docker 29.9.3；Docker Compose v5.7.1 |
| Caddy | v2.11.4（`/usr/local/bin/caddy`） |
| uv / Node | uv 0.13.1；node v18.19.1 |
| Python（两个隔离 venv） | CPython 3.13.15（uv managed） |
| 磁盘 | `/` 234G，本轮结束余量 175G |

### 1.2 被测代码身份

| 项 | 值 |
| --- | --- |
| 基线提交 | `fbbc94d98ec243856e7a4bc64a5375e627b8bcd2`（V0.10.1-Build6574） |
| 工作区未提交 diff | `git diff HEAD` sha256 `5d541f1a0327ec88ad06675151a5ac681a75a8c6d90e46ea64960e74b7d0a4a6` |
| 未跟踪新增 | `src/local_webpage_access/cli/env.py`、`tests/scripts/test_issue154_env_record.py`（另有两份 design 文档） |
| 部署方式 | 从 macmini 工作区 `rsync` 到 haier `~/lwa-accept-20261116/repo`（排除 `.git`、`.venv`、`node_modules`、`runtime/`、`design/`、`tests/evals/`），`uv venv --python 3.13` + `uv pip install -e ".[dev]"` |
| `lwa version`（目标码） | `V0.10.1`（无 `.git`，不显示 Build 号；源码内容以上面 diff 哈希为准） |
| 旧版基线（用于制造真实 v2 实例） | `02696f9` = **V0.9.13-Build5499**，独立 checkout `~/lwa-accept-20261116/legacy-src`，独立 venv |

旧版基线（用于制造真实 v2 实例）与目标码的切换方式：旧实例由 V0.9.13 的 venv 创建并启动，之后所有 `rebuild` / `restart` / `env record` 都用目标码 venv 对同一工作区执行——即「同一工作区、同一容器，换成新版本运行」，这正是 `lwa update` 升级后在旧实例上发生的事。隔离 checkout 从 rsync 拷入、没有 `.git`，`lwa update`（要求干净 git 仓库）无法也不应在该目录执行；因此本轮以目标码直接操作旧工作区作为等价升级路径，并在下文作为验收前提明确记录。

选 V0.9.13 的原因：`_RUNTIME_CONFIG_HASH_VERSION = 3` 自 V0.9.14（`d537ffe`）才引入，V0.9.13 部署的 manifest 只有 `runtimeConfigHash`、**没有** `runtimeConfigHashVersion`，且该版本尚无 BUG-998 的 `.env-good`，正好是清单要求的「v2 基线旧实例」。`compose.py` 在该版本已默认生成 `env_file: - path: .env.local / required: false`。

### 1.3 隔离布局（与生产严格分离）

| 项 | 生产工作区 `~/local-webpage-access`（未改动） | 本轮隔离工作区 `~/lwa-accept-20261116/ws154` |
| --- | --- | --- |
| 管理页端口 | 17800（在跑） | 23000（`managerEnabled: false`，未启动） |
| 实例端口池 | 18000–19999 | **23100–23999** |
| 别名入口端口 | 8080（Caddy pid 3813081） | **23080**（独立 Caddy 实例，pid 2484890，仅本轮存在） |
| 实例前缀 | `prd-*` / `distributed-*` | **`acc154-` / `acc155-`** |
| 生产容器（全程未重启） | `lwa-prd-draft-review-workflow-v1` id `69b04918…` started 2026-11-10T14:35:27Z；`lwa-prd-review-flow-v0-2-7` id `f340cfde…` started 2026-11-08T05:01:28Z；两者 RestartCount=0 | 本轮临时容器 `lwa-acc154-flaskr`、`lwa-acc155-a`、`lwa-acc155-b` |

所有 pytest 与 #154 实验都在 `~/lwa-accept-20261116/` 内完成；对生产工作区只执行了只读 `access review`（文本与 JSON 各一次，§2.1）。

## 2. A 项结果（#155 / #156 Ubuntu 只读复核 + pytest 回归）

### 2.1 生产真实实例只读复核（目标码）

命令（全局 `--workspace` 已先经 `--help` 确认存在）：

```bash
~/lwa-accept-20261116/repo/.venv/bin/python -m local_webpage_access.cli \
  --workspace ~/local-webpage-access access review
~/lwa-accept-20261116/repo/.venv/bin/python -m local_webpage_access.cli \
  --workspace ~/local-webpage-access access review --json
```

退出码均为 0。文本输出三段均为 `[OK]`，`routeUrl`（`/prd-workflow-v3/`、`/wakeup-3d-demo-v1/`、`/prd-review-v2/`）全部 200；末尾 `总体：OK（0 失败，0 警告）`。JSON：`overall=ok`，`needsRebuild=[]`，三个实例 `status=ok`、`notes=[]`、`findings=[]`、`portDirectBlank=false`。

断言：真实实例上 **没有**因 IMP-055 不确定项或端口直达白屏说明而误升 WARN，也没有把设计内行为记成 `findings`。生产实例本身是「相对 base / 无绝对 API 引用」形态，因此不会天然产生 `notes`——`note` 语义改由 §2.2 的隔离构造验证。

只读性说明：`review_access` 代码路径只读 registry（无 `add_event`/写盘）；实测生产 `local-web.yml` 配置与 manifest 校验和不变（§5）。打开 SQLite 使 `registry/local-web.db-shm`、`-wal` 的 mtime 更新，主库 `local-web.db` mtime 保持 2026-11-16 18:11（早于本次会话）。

### 2.2 隔离工作区构造验证（notes→OK，finding→WARN）

生产实例没有天然错位，按清单允许的方式在隔离工作区构造。构造物是两个最小 Flask 探针应用（`~/lwa-accept-20261116/fixtures/`，仅用于产生确定的 HTML/API 形态，不涉及产品内部函数）：

- `acc155-a`（别名 `/acc155-a/`）：入口 HTML 只引用 `/acc155-a/style.css`（按别名构建的形态 B）与 `/api/v2/items`（应用侧 GET 404）。
- `acc155-b`（别名 `/acc155-b/`）：同上，但额外提供 **POST-only** 的 `/api/items`。

两个实例由目标码 `lwa import --from-dir … --path-alias …` 导入、`lwa start` 启动（Docker `python:3.13-slim`）。

结果（`evidence-A1-isolated.txt/.json`）：

| 实例 | status | portDirectBlank | notes | findings |
| --- | --- | --- | --- | --- |
| `acc155-a` | **ok** | **true** | 2 条（`ℹ`）：端口直达白屏说明 + IMP-055「入口根与带前缀均 404，不确定，不计错位」 | 0 |
| `acc155-b` | **warn** | true | 1 条（`ℹ` 同款白屏说明） | 1 条：`IMP-055 API 路径错位：/api/items 根路径 404，带前缀 /acc155-b/api/items 路由存在（405，153 字节）` |

文本输出中 `acc155-a` 为 `[OK]`、`acc155-b` 为 `[WARN]`，`总体：WARN（0 失败，1 警告）`——**notes 与 findings 严格分账，共存时 findings 仍升 WARN**。随后 `lwa stop acc155-b` 再跑一次 JSON（`evidence-A1-isolated-ok.json`）：`acc155-b` 变 `skip`，`acc155-a` 保持 `ok` + 2 条 notes，`overall=ok`——验证「仅 notes 的实例与总体状态保持 OK」。

### 2.3 Ubuntu 全量 pytest

执行：

```bash
cd ~/lwa-accept-20261116/repo
LC_ALL=C LANG=C .venv/bin/python -m pytest -n 3 --dist loadgroup
```

**第一轮**（与 gate 相同的并行口径；venv 只有 `[dev]`，无 `mcp`、无 `pip` 模块）：

`15 failed, 4953 passed, 29 skipped, 3 warnings in 177.39s`，退出码 1。失败全部落在三组，逐项定位：

| 组 | 用例 | 首轮原因 |
| --- | --- | --- |
| MCP（7） | `test_mcp_stdio.py` ×5、`test_bug706_709_agent_m1_guards.py::test_mcp_tools_publish_output_schema`、`test_issue40_mcp_dx.py::test_instance_id_contract_documents_standard_name` | `ModuleNotFoundError: No module named 'mcp'`（未安装 `[mcp]` extra，属清单已列的既有环境前置） |
| 更新流程（7） | `test_update_source.py` ×6、`test_updater.py::test_dry_run_never_writes_or_probes_access` | `pip 预检未通过（当前解释器缺少 pip 模块）`——uv 建的 venv 默认无 `pip`，属更新前置条件缺失 |
| 其他（1） | `test_agent_operations.py::test_worker_deploy_folder_source_writes_back_folder_identity` | 并行执行下 `assert 'failed' == 'succeeded'`；**单独运行通过**，同文件 `-n 3 --dist loadgroup` 复跑 22/22 通过 → 并行偶发，非产品回归 |

关键判定：`#154/#155/#156` 触及的模块（`lifecycle`、`rebuild_txn`、`cli/env`、`access`、`manager_static`、`path_alias`）相关用例本轮全部通过；失败列表里没有任何一条来自本批改动。

**补测**：安装环境前置后逐条重跑上述 15 项：

```bash
uv pip install --python .venv/bin/python ".[mcp]" pip
python -m pytest -q <15 个失败用例 node id>
# 15 passed
```

**第二轮全量**（同一 venv，已补 `mcp` + `pip`）：

```
4968 passed, 29 skipped in 169.14s (0:02:49)   # EXIT=0
```

即：除按清单口径记录的环境前置失败外，目标码（含 #154/#155/#156）在 Ubuntu 24.04 + Python 3.13.15 上**全量通过，无产品回归**。29 项 skip 为既有条件跳过（含 `tests/scripts/test_s3_01_docker_versions_integration.py` 需 `LWA_RUN_DOCKER_TESTS=1` 的真实 Docker 集成用例）。来源：`evidence-A2-pytest-rerun.log`。

**测试环境清理**：`/tmp/pytest-of-user`（86M）与 `/tmp/lwa-*` 临时包已删除；测试结束后 23xxx 段无 pytest 残留进程（§5 清理核对）。

## 3. B 项结果（#154 / CHK-516 真实 v2 旧实例端到端迁移）

### 3.1 前置条件（真实，非构造）

用 **V0.9.13** 在隔离工作区 `init` → `import --from-dir <flask tutorial 样本>` → 写入业务 `.env.local` → `lwa start`。得到的实例 `acc154-flaskr`（`python` / `docker-compose`）：

| 前置条件 | 实测 |
| --- | --- |
| `runtimeConfigHashVersion` 缺失或为 2 | `deploymentFingerprints` 只有 `sourceHash`/`planHash`/`configHash`/`buildConfigHash`/`runtimeConfigHash`/`imageId`，**无 `runtimeConfigHashVersion`** |
| 无 `docker/.env-good/` | `ls` 报「没有那个文件或目录」 |
| 存在 `docker/.env.local` | 存在，`-rw-------`（0600） |
| `compose.yaml` 引用它 | `compose.yaml:14 env_file:` / `:16 - path: .env.local` |
| 容器真实运行 | `lwa-acc154-flaskr Up`，端口 23100，`GET /` → 200；容器 `Config.Env` 含 `API_TOKEN`、`REGION` |

`.env.local` 内容（仅本轮测试值，已随清理销毁）：`API_TOKEN=sk-acc154-secret-v2`、`REGION=eu-west`。

### 3.2 步骤 1：升级目标码后 `rebuild` / `restart` 被阻断，旧容器继续服务

```bash
(repo/.venv/bin/python -m local_webpage_access.cli --workspace ws154 rebuild acc154-flaskr)
# EXIT=1
[HOSTING_ERROR] 实例 acc154-flaskr 缺少可恢复的旧业务环境记录，已中止替换并保留旧容器；
若现场 .env.local 就是上次成功部署的内容（旧版 v2 指纹无法自动证明），
请执行 `lwa env record acc154-flaskr`：… 一致才补记 last-good（不一致只列键名，…--force）…
```

- 阻断发生在停旧容器之前：阻断后 `docker ps` 仍为同一容器（`Up 6 minutes`，创建于 19:52:01），`GET :23100/` = 200。
- 报错信息明确给出 `lwa env record <id>` 迁移入口，并链接 `docs/runtime-workspace.md`「旧实例升级到 v3」。
- `restart` 路径同样验证：`restart 决策：runtime_recreate（runtimeConfigHash）` → 同一 `HOSTING_ERROR` 阻断，退出码 1，旧容器仍 `Up` 且 200（`evidence-B1-restart.txt`）。

### 3.3 步骤 2：制造临时差异，`env record` 拒绝且只列键名

把 `.env.local` 改为 `API_TOKEN=sk-acc154-CHANGED-secret` + 新增 `EXTRA_KEY=should-not-leak-value` 后：

```bash
env record acc154-flaskr   # EXIT=1
[LIFECYCLE_ERROR] 实例 acc154-flaskr 的 .env.local 与运行中容器环境不一致，未记录 last-good（只列键名）：
  - 取值不同：API_TOKEN
  - 容器中缺失：EXTRA_KEY
请先把 .env.local 恢复为上次成功部署的内容；…可加 --force 显式记录：lwa env record acc154-flaskr --force
```

断言：退出码非 0；只出现键名；`grep -c "sk-acc154\|should-not-leak-value"` = **0**；未生成 `.env-good`。

### 3.4 步骤 5（可选对照，先做）：`--force` 留键名不留取值

为在同一次差异现场完成对照（并保证步骤 3 仍能走「干净记录」路径），在差异仍在时先执行 `--force`：

```bash
env record acc154-flaskr --force   # EXIT=0
已按 --force 记录 last-good 业务环境：acc154-flaskr（存在差异，已写审计事件）
```

- `.env-good/.env.local` 权限 0600、`recorded` 标记存在。
- 审计事件（registry `events`）id 46：`env_record` / `last-good 业务环境由 lwa env record --force 在用户确认下补记，与运行容器存在差异（取值不同：API_TOKEN；容器缺失：EXTRA_KEY）`——**含键名，不含任何取值**。
- 随后删除本轮测试实例的 `.env-good/`（仅此一次性测试实例，回到「旧实例未记录」状态），并恢复原 `.env.local`（sha256 `daf7b2a9…`，与备份一致），再执行步骤 3，确保步骤 3 走的是真实的官方补记路径，而不是复用 `--force` 结果。

### 3.5 步骤 3：恢复一致后 `env record` 补记成功

```bash
env record acc154-flaskr   # EXIT=0
已记录 last-good 业务环境：acc154-flaskr（运行容器环境与 .env.local 逐键一致）
```

断言：`docker/.env-good/.env.local` 生成、权限 **0600**、与现场 `.env.local` 字节一致（`diff` 无输出）；`recorded` 标记存在；审计事件 id 47 `env_record`「…逐键一致」，不含取值。

### 3.6 步骤 4：再次 `rebuild` 放行，指纹升 v3，业务数据与入口保留

```bash
rebuild acc154-flaskr   # EXIT=0
已重建实例：acc154-flaskr
```

- 构建/切换成功（含 Flask instance 救援：`从容器 /app/instance 救援时保留宿主已有文件：flaskr.sqlite`）。
- manifest `deploymentFingerprints.runtimeConfigHashVersion = 3`（`runtimeConfigHash` 存在，`imageId` 更新为 `sha256:075b6504…`）。
- 容器 `lwa-acc154-flaskr Up`（新容器创建于 19:59:23），`GET :23100/` = 200。
- **业务数据**：重建前通过应用自身 UI 注册用户 `accept154` 并发布文章（`POST /create`），重建后文章仍在——列表页可检索到 `ACC154-BUSINESS-ROW`，容器内 SQLite `post` 表仍为 `[(1, 'ACC154-BUSINESS-ROW', 1)]`、`user` 表 `[(1, 'accept154')]`。
- `.env.local` 与 `.env-good/.env.local` 在重建后 sha256 仍一致，容器 `Config.Env` 仍含 `API_TOKEN`、`REGION`。

### 3.7 截至本节的 B 项结论

五步全部通过，且每一步都由官方 CLI 路径触发；没有调用产品内部函数、没有替换成已有 `.env-good` 的实例。唯一的人为操作是「在一次性测试实例上删除 `.env-good/` 以在步骤 5 之后重走步骤 3」，已在 3.4 明确记录。

## 4. 未完成 / 受阻塞项

无。清单第 2.2 节两项（#154 / CHK-516、#155 / #156 只读复核与 pytest）全部执行完毕。

说明（不改变结论）：

1. 第 2.2 节的 pytest 要求「除既有环境前置失败外无新增产品回归」——本轮按清单口径把「缺 `mcp`、缺 `pip`」作为基线失败记录，并额外做了补装后全量回跑以坐实「无产品回归」。
2. `test_agent_operations.py::test_worker_deploy_folder_source_writes_back_folder_identity` 在首轮 `-n 3` 下出现一次失败，单独运行与同文件并行复跑均通过，未复现；记为并行偶发，不计产品回归，也不计 PASS 证据。
3. 本记录未覆盖清单第 3 节的第二阶段三机复验、宿主重启/网络恢复等需要维护窗口的项目，属其它会话/轮次范围。

## 5. 清理核对（生产实例与配置无变化）

本轮创建的容器、镜像、网络、端口实例、临时目录与 Caddy 实例均按产品命令清理，生产工作区未改动：

| 检查 | 结果 |
| --- | --- |
| 生产容器 | `lwa-prd-draft-review-workflow-v1`（id `69b04918…`，started 2026-11-10T14:35:27Z，restarts=0）、`lwa-prd-review-flow-v0-2-7`（id `f340cfde…`，started 2026-11-08T05:01:28Z，restarts=0）会话前后一致 |
| 生产 Caddy | pid 3813081 会话前后一致 |
| 生产配置校验和 | `local-web.yml`、`registry/local-web.db`、`static-gateway/Caddyfile`、三份 `local-web.json`、各 `docker/.env`、`.env.local`、`compose.yaml`、`.env-good/.env.local` 会话前后 sha256 完全一致（清单见证据目录） |
| 生产文件 mtime | `local-web.yml` 2026-11-07 23:10、`Caddyfile` 2026-11-10 19:23、`local-web.db` 2026-11-16 18:11，均早于本会话（19:48 起） |
| 只读副作用 | `access review` 打开生产 registry 使 `local-web.db-shm/-wal` mtime 更新（主库未变），Caddy `static-access.log` 追加探针访问记录（`__lwa_probe=1` 标记，不计浏览量）；均为只读探测的预期痕迹 |
| 测试环境 | `ws154` 三个实例 `lwa remove --purge --force`；`lwa gateway off`；本轮 Caddy pid 2484890 结束；`lwa-acc*-*` 容器/网络/镜像删除；`alpine:3.19`（连通性探测用）删除；`~/lwa-accept-20261116`、`/tmp/pytest-of-user`、`/tmp/lwa-*` 删除 |
| 残留端口 | 23100–23102 无监听；生产 18000/18001/8080/17800 不变 |
| 清理前后快照 | 清理前/后分别采集的生产校验和、mtime、容器 ID 与 StartedAt、Caddy pid 快照 `diff` **无任何差异** |

清理后复核命令与输出见 `design/2-achievement/2026-11-16-haier-ubuntu证据/evidence-cleanup.txt`。