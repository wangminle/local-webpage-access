# Local Webpage Access Skills

正式产品名称：**Local Webpage Access**（CLI：`lwa`）。Skill 目录统一 `lwa-` 前缀。

这些 skills 是写给大模型（LLM）的**操作手册**，用于处理 `lwa` 自动化流程中
"判断不准"或"需要修复"的环节。每个 skill 只负责**判断、生成、修复配置**，
最终执行（构建、启动、停端口）仍由 `lwa` 完成（设计 §18）。

**命名约定**：目录与 skill 名统一使用 `lwa-` 前缀（共 **20** 个），避免与其他项目的 skill 撞名。

日常运维（网关选型、冗余清理、容器别名、浏览量）见仓库 [`docs/operations-playbook.md`](../../../docs/operations-playbook.md)。

**Agent（LLM）接入必读**：鉴权方式、API 与部署输入限制、并发/重试约束与操作红线见仓库
[`docs/agent-guide.md`](../../../docs/agent-guide.md)。本目录 skills 只覆盖导入后的
"判断与修复"环节；接入与鉴权以该指南为准。

## 总览

| Skill | 触发场景 | 输出 |
| --- | --- | --- |
| [`lwa-import-zip`](lwa-import-zip/SKILL.md) | 拿到 zip 要部署 / 同项目出新版本 | 判断 import vs `--update`，避免重复新建 |
| [`lwa-import-folder`](lwa-import-folder/SKILL.md) | 本机目录导入 / `--from-dir` 更新 / zip·git 实例原地切 folder 源（V0.8.12，issue #28） | 只读复制进工作区；禁止就地运行；路径须绝对且与关联一致；管理页选目录仅 loopback（IMP-051） |
| [`lwa-import-git`](lwa-import-git/SKILL.md) | GitHub 仓库一键导入与更新（IMP-065）；zip/folder 实例原地切 git 源（V0.8.12，issue #28） | 浅克隆 staging + ls-remote 无变更探测；工作区外浅克隆后走 zip 管线；管理页 GitHub 导入不限 loopback（065.d，LAN + token） |
| [`lwa-update-runtime`](lwa-update-runtime/SKILL.md) | 代码升级后刷新 runtime | `lwa update` 一键（V0.8.0 起含源码快进 + 新解释器接力，无需先 git pull）；手动兜底重启 manager/daemon |
| [`lwa-relocate-workspace`](lwa-relocate-workspace/SKILL.md) | 同卷改名/迁移 Runtime 工作区 | 只调 `lwa workspace relocate`；禁 sed/mv/删 daemon-processed |
| [`lwa-review-access-urls`](lwa-review-access-urls/SKILL.md) | 换网 / 升级后访问地址失效或别名白屏 | refresh → review → 分层排障；rebuild 须显式确认 |
| [`lwa-detect-stack`](lwa-detect-stack/SKILL.md) | 识别项目技术栈 | 修改 `local-web.json` 的 `stack`/`kind` |
| [`lwa-detect-internal-port`](lwa-detect-internal-port/SKILL.md) | 找不到应用监听端口 | 修改 `local-web.json` 的 `internalPort` |
| [`lwa-build-frontend-static`](lwa-build-frontend-static/SKILL.md) | 前端 SPA 需构建为静态产物 | 修改 `local-web.json` + 构建脚本 |
| [`lwa-dockerize-node-app`](lwa-dockerize-node-app/SKILL.md) | Node 后端容器化 | 核对 manifest，由 `lwa` 重新渲染 Dockerfile |
| [`lwa-dockerize-python-app`](lwa-dockerize-python-app/SKILL.md) | Python 后端容器化 | 核对 manifest，由 `lwa` 重新渲染 Dockerfile |
| [`lwa-dockerize-fullstack-sqlite`](lwa-dockerize-fullstack-sqlite/SKILL.md) | 全栈 + SQLite 容器化 | 核对 manifest，由 `lwa` 重新渲染 Dockerfile 与 compose |
| [`lwa-generate-static-gateway-config`](lwa-generate-static-gateway-config/SKILL.md) | 静态实例需网关 | 核对/触发生成 `sites/<id>.conf`（主 Caddyfile 由 lwa 组装） |
| [`lwa-generate-compose`](lwa-generate-compose/SKILL.md) | 单服务 compose 与 manifest 不一致 | 改 manifest；不往生成的 compose 追加 Redis/Postgres |
| [`lwa-fix-docker-build-failure`](lwa-fix-docker-build-failure/SKILL.md) | 构建失败 | 诊断 + 改 `systemDeps` / `buildHooks` / 依赖声明 |
| [`lwa-fix-container-startup-failure`](lwa-fix-container-startup-failure/SKILL.md) | 容器启动失败 | 诊断 + 改 `entry.start` / 资源档位 |
| [`lwa-fix-port-binding`](lwa-fix-port-binding/SKILL.md) | 端口冲突 | 修改端口映射 |
| [`lwa-diagnose-health-check`](lwa-diagnose-health-check/SKILL.md) | 健康检查失败 | 诊断说明 + 修复建议 |
| [`lwa-setup-host-environment`](lwa-setup-host-environment/SKILL.md) | 新机器首次部署 / 环境缺失 / Full Profile | 宿主机工具安装 + `--default`/`--full`/`--resume` + `doctor --profile full` / `capabilities` |
| [`lwa-setup-autostart`](lwa-setup-autostart/SKILL.md) | 开机/登录自启 / 重启后没起来 | `lwa autostart install/check/repair` 跨平台前台监管指引（IMP-030）；含 docker 组与 session refresh |

## 输入约定

所有 skill 的输入均来自 `lwa` 工作区，无需额外采集：

1. **项目目录结构** —— `apps/<id>/current/` 的文件树。
2. **初始 `local-web.json`** —— `apps/<id>/local-web.json`。
3. **构建日志** —— `apps/<id>/logs/build.log`。
4. **启动日志** —— `apps/<id>/logs/run.log`。
5. **健康检查结果** —— registry 的 `last_health_check_at` / `last_error`。

## 输出约定

skill 的持久输出落在 manifest 与诊断说明。`docker/Dockerfile` 与 `docker/compose.yaml` 由 `lwa start` / `lwa rebuild` 按 manifest **重新渲染**，不是 skill 的可编辑产物。

1. 修改后的 `local-web.json`（`kind` / `runtime` / `servingMode` / `entry.*` / `container.internalPort` / `systemDeps` / `buildHooks` / `preStart` / `buildEnv` / `extraVolumes`）。
2. 诊断说明（写入事件日志或返回给 `lwa`）。
3. 静态网关仍由 `lwa gateway` 生成；不要手改主 Caddyfile。

## 通用禁止事项

适用于所有 skill：

- **先复用已有工作区，勿另开第二套 Runtime（IMP-053）**：操作前先
  `curl -s http://127.0.0.1:17800/api/health`（或本机 `managerPort`）。若
  `ok` 且带 `workspaceRoot`，用 `lwa --workspace <workspaceRoot> import` /
  `start` / `update`，或先 `lwa workspace use <workspaceRoot>` 记住默认值。
  **禁止**再 `mkdir ~/lwa-workspace && lwa init`（默认抢同一
  17800/8080，管理页只看见一半实例）。确需第二工作区时须改
  `managerPort` / `staticGatewayPort` / `portPool`。
- **不直接运行长期服务**（`docker run -d`、`npm start` 守护进程等由 `lwa` 决定）。
- **不修改 `data/` 内容**（用户数据，只读）。
- **不引入 privileged、Docker socket 挂载、宿主敏感目录**（安全边界，§17）。
- **不在 Dockerfile 使用 `ADD <url>` 或 `curl|sh` / `wget|sh`**（`generate_dockerfile` critical 门禁会拒绝写出）。
- **不在容器内以 root 运行**（如非必要）。
- **不改动工作区外的文件**（`apps/<id>/` 和 `static-gateway/` 之外只读）。
- **不修改 registry SQLite**（由 `lwa` 通过 lifecycle 写入）。

## pending 实例处理流程（WBS-24.15）

**新环境首次部署**请先走 [`lwa-setup-host-environment`](lwa-setup-host-environment/SKILL.md)：
Python 引导（系统 `python3` 低于 3.13 时用 uv：`uv venv --seed --python 3.13 .venv`）→
`.venv/bin/python -m pip install -e .` → `.venv/bin/lwa setup`（default，无需工作区）→ 按提示安装缺失工具 →
`lwa init`（执行裸 `lwa` 前先 `source .venv/bin/activate`；Full 用 `lwa init --full --yes`，或先 init 再 `lwa setup --full --yes`）→
`lwa doctor`（Full 再加 `--profile full` / `lwa capabilities --json`；exit 2 则 `--resume`）。

当 `lwa import` 或 `lwa daemon` 把实例标记为 `pending` 时，按以下流程处理：

```text
1. lwa scan <id> 重新识别
   ├── 识别成功（detection.pending=False）→ lwa start
   └── 仍 pending → 进入大模型介入
2. 选择 skill：
   - 不知技术栈          → lwa-detect-stack
   - 知道栈但不知端口    → lwa-detect-internal-port
   - 前端项目            → lwa-build-frontend-static
   - 后端需容器化        → lwa-dockerize-{node-app,python-app,fullstack-sqlite}
   - 多服务              → lwa-generate-compose
   - 静态需网关          → lwa-generate-static-gateway-config
3. skill 产出配置后，执行 lwa rebuild / lwa start 验证
   ├── 成功 → 实例进入 running
   └── 失败 → 进入修复 skill：
       - 构建失败        → 先可 `lwa cancel-build <id>`（若仍 queued/building），再 lwa-fix-docker-build-failure
       - 启动失败        → lwa-fix-container-startup-failure
       - 端口冲突        → lwa-fix-port-binding
       - 健康检查不过    → lwa-diagnose-health-check
4. 修复后回到步骤 3，最多重试 2 轮后转人工
```
