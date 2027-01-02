# 常见问题与排障

## 快速排障入口

**首次部署**请先运行：

```bash
lwa setup             # 检测宿主机工具，打印安装指引（default，无需工作区）
lwa setup --script    # 打印内置 Docker 安装脚本路径（--full 时含 Caddy）与按发行版生成的参考安装脚本（注释为主，需人工审阅后执行）
lwa init              # 初始化工作区
# Full 二选一：
lwa init --full --yes              # 初始化并装齐依赖 + 能力闭环（非 TTY 必须 --yes）
# 或先 init，再在工作区内：
lwa setup --full --yes             # 装齐依赖并做 Full 能力闭环（需要已 init）
lwa setup --full --resume          # 重登后继续验收（exit 2 时）
```

以上命令都要求 lwa 已装进 Python ≥ 3.13 的 venv。系统自带 `python3` 更低时（Ubuntu 22.04 = 3.10、24.04 = 3.12；Debian 12 = 3.11），先按[运维手册「Python 引导」](operations-playbook.md#python-引导imp-068先于下面所有档位)用 uv 建好 venv 并安装，再执行。

| 档位 | 命令 | 行为 |
| --- | --- | --- |
| default（缺省） | `lwa setup` / `lwa init` | 检测+指引；缺 Caddy 时交互询问（默认回车安装；`--install-caddy` / `--no-install-caddy` 显式选择，只装 Caddy 不触发 Full）；缺 Docker 时 TTY 可询问是否跑内置脚本（默认否）；`setup` 无需工作区 |
| full | `lwa setup --full` / `lwa init --full` | 安装 Caddy/Docker/Compose，并验收 Full 能力闭环（见下）；**需已初始化工作区**；非 TTY 必须 `--yes` |

`--default` 与 `--full` 互斥。默认推荐流程安装 Caddy 采用保留模式：已有 active/enabled 的系统 `caddy.service` 时停止安装，不会擅自停用/接管；Full Profile 才会停用冲突系统服务。default 链中跳过后可执行 `lwa setup --install-caddy` 补装，或在已有工作区用 `lwa gateway switch caddy` 切换。内置脚本覆盖 macOS / Ubuntu LTS（22.04/24.04/26.04）/ Debian Stable（12/13）/ Fedora（43/44）（含 WSL2）。**Windows 原生不受支持**——请在 WSL2 内安装运行。详见 [运维手册 · 宿主机装配](operations-playbook.md#零宿主机装配imp-031032033) 与 [已知限制](known-limitations.md)。

遇到问题时，第一步永远是：

```bash
lwa doctor          # 检查 Python / Docker / Compose / 端口池 / registry / 磁盘 / 内存 / workspace_path_consistency 等
lwa doctor <id>     # 对单个实例做深度诊断（日志、状态、文件）
lwa doctor --json   # 机器可读报告（含 platformSupport；未 init 亦可输出平台诊断）
```

`doctor` 有 fail 时退出码为 1，可在脚本/CI 中用作门禁。未初始化工作区时，人类可读模式仍需工作区；`--json` 会尽量输出 `platformSupport` 供平台排障。`workspace_path_consistency`（V0.6.12）会核对派生路径、Caddy 引用是否落在当前工作区、SQLite data mount；**V0.6.13** 起 registry 不可读、Docker 不可用或挂载观测失败时对应子项返回 SKIP（而非假绿 OK）。

`doctor` 与 `version` 豁免平台门禁（其余命令在平台 unsupported 时会直接 exit 2），所以 doctor 的人类可读输出**总会**在末尾追加「平台支持」段——平台不达标时，这里是你唯一能看到原因的地方：

```text
── 平台支持 ──
  platform=wsl supported=False wslVersion=unknown distro=ubuntu 24.04
  - 无法确定 WSL 包版本（wslVersion=unknown）；写操作 fail-closed，请在 Windows 侧执行 wsl --version（需 ≥ 2.1.5）
  建议：无法在 WSL 内读取 Windows 侧 WSL 包版本（多为 interop 被禁用）：…
```

平台 `supported=False` 时 `doctor` 退出码为 1。

### Full Profile（IMP-033）

```bash
lwa doctor --profile full     # 输出 overall / 各上下文 Docker / Caddy / Gateway / 建议动作
lwa capabilities --json       # 与 doctor full 同源 CapabilityReport
lwa setup --full --resume     # 组权限刷新后继续；exit 2=session_refresh_required，exit 1=unready
```

`--profile full` 的人类可读摘要含 8 行能力：CLI Docker、Manager Docker、Daemon Docker、Caddy binary、Caddy runtime、Caddy owner、Caddy workspace、Gateway access。若平台同时 `supported=False`，「建议」会改为提示先解决平台问题，**不会**引导你直接跑 `lwa setup --full`（那会被平台门禁挡在 exit 2）。

`CapabilityReport.overall` 只有三个取值：

| overall | 含义 | 常见动作 |
| --- | --- | --- |
| `ready` | Full 强制能力均已证明 | 可无人值守跑容器与 Caddy |
| `degraded` | 能力可用但未完全闭环 | 按 `action` 修复后复验 |
| `unready` | 缺组件、权限不足、Caddy owner 不匹配、后台缓存未闭环，或 `sessionRefreshRequired=true` | 按 `action` 字段提示修复；**不得**当作安装成功 |

`sessionRefreshRequired` 是 CapabilityReport 里的**布尔字段**（不是 overall 取值）；Full 下为 `true` 时 overall 一定是 `unready`。它对应 `lwa setup --full` 的退出码 2：

| `lwa setup --full` 退出码 | 含义 | 动作 |
| --- | --- | --- |
| 0 | 装配完成且能力闭环 | — |
| 2 | `sessionRefreshRequired`：已加 docker 组但当前会话未继承 | 重登或 `newgrp docker` 后 `--resume`，并重启 manager/daemon |
| 1 | 其余 unready | 按输出提示修复后 `--resume` |

Full 下系统 `caddy.service` / 外部占用 admin 端口（V0.9.3 起按工作区分配，未分配为 `:2019`）会 fail-closed；须由 LWA gateway 以 `serviceUser` 托管。

### 后台 capability 缓存 `overall=unready`，但 `lwa doctor --profile full` 已是 ready？

**以 `lwa doctor --profile full`（CLI 实时探活）为准。** 后台 `run/capability-{daemon,manager,gateway}.json` 的 `overall` 是各进程自己的合并视角，历史上曾出现「假红」：

| 误判（勿再采用） | 实情 |
| --- | --- |
| 「`cliDockerAccess` 后台恒 unknown → 永远 unready」 | **不成立**。BUG-239 已让后台角色不把 `cliDockerAccess` 计入 Full `required`。 |
| 「后台完全不周期刷新」 | **不成立**。manager（BUG-379）与 gateway（约 300s）会周期刷新；**仅 daemon** 曾只在启动探一次（BUG-407，已修）。 |
| 真因 | **BUG-406**：gateway/daemon 写缓存曾 `include_backend_cached=False`，Full 仍要求 peer Docker/gateway 字段 → peer=`unknown` → overall 永久 unready（gateway 每 5 分钟只是重复假红）。 |

**V0.6.10** 起：gateway/daemon 与 manager 一样合并存活 peer 缓存（BUG-406）；daemon 启动后约 15s 再探一次，随后约每 300s 刷新（BUG-407）；角色快照 `overall` 按本角色职责计算（ADJ-035），CLI/manager 仍做全局聚合。若仍见假红，先确认已部署本版并 `systemctl --user restart lwa-daemon.service lwa-manager.service lwa-gateway.service`。

### `lwa-gateway` 卡死：Caddy 已通但 `gateway.json` 仍 `enabled=false`、无 capability 缓存？

**V0.6.10 初版回归（BUG-412 / ADJ-036）**：`caddy_start` 曾用 `Popen(stdout/stderr=PIPE)` + 无超时 `communicate()`；`caddy start` daemonize 后 master 继承 pipe 写端，gateway 进程永久阻塞在启动，探活循环与缓存写入都不跑——但 Caddy 本身可能已起来（`:8080` 仍 200）。

修复后（含本修复的构建）：`caddy_start` 改为 `DEVNULL` + `poll`/`wait(timeout=)`，不再读 PIPE。升级后执行：

```bash
systemctl --user restart lwa-gateway.service
# 数秒内应出现「gateway 前台监管就绪」；run/gateway.json 为 enabled=true
# run/capability-gateway.json 应写出；lwa doctor --profile full 的 Gateway 不再长期 unknown
```

若仍卡住：`systemctl --user stop lwa-gateway.service`，确认无残留 `caddy`/`gateway_service`，清理 `run/gateway-start.lock` 后再 start。

## 症状 → 日志文件 → 命令（IMP-034）

| 症状 | 先看哪个文件 | 命令 |
| --- | --- | --- |
| CLI 操作后无痕迹 / 关终端丢日志 | 工作区 `logs/lwa.log` | 任意 `lwa status` / `lwa start` 后再 `tail logs/lwa.log` |
| daemon 不导入 inbox | `logs/daemon.log`；`inbox/failed/`（连续失败死信） | `lwa daemon status`；修好 zip 后移回 `inbox/`；`lwa doctor` |
| 管理页异常 / 能力降级横幅 | `logs/manager.log`、`/api/health`（须本机或带 token） | `lwa manager status`；`lwa capabilities --json` |
| 构建无输出、`build.log` 长时间为空 | `apps/<id>/logs/build.log` + `logs/lwa.log`（阶段事件）+ registry events | `lwa logs <id> --category build`；`lwa doctor <id>` |
| 管理页显示 stopped 但容器仍在跑 | `observationError` / `runtimeAccess=permission_denied`；`capability probe` | `lwa doctor --profile full`；`newgrp docker` 后重启 manager/daemon |
| 容器 API 返回 409 `capability_denied` | 管理页或 curl 直调生命周期 | 先修 Docker 能力再操作；静态实例不受此阻断 |
| Caddy reload 权限失败 / owner 不匹配 | `logs/gateway.log`；系统 `caddy.service` | `lwa gateway status`；`lwa setup --full --resume` |

## 环境类问题

### `lwa init` 提示「管理页 :17800 已在运行」怎么办？（IMP-053）

`lwa init` 会探测默认端口 `127.0.0.1:17800`；若已有其它工作区的管理页在跑，会输出**黄色软提示**（不阻断），建议复用而非另建：

```bash
curl -s http://127.0.0.1:17800/api/health   # 看返回的 workspaceRoot
```

* 有 `workspaceRoot` → **cd 到该目录**再 `lwa import` / `lwa start` / `lwa update`，不要新建第二套。
* 默认端口（`managerPort=17800` / `staticGatewayPort` / `portPool`）按**一机一工作区**设计；两套工作区抢同一端口会让管理页只看到一半实例。
* 确需第二工作区：在新区 `local-web.yml` 改全三段端口（`managerPort` / `staticGatewayPort` / `portPool`）后再 `lwa init`。

### Python 版本不满足

```
[fail] python_version: Python 3.10.12 不满足最低要求 ≥ 3.13
       建议：Ubuntu 22.04 的仓库没有 Python 3.13（自带 Python 3.10，apt/dnf 也装不到 3.13）。推荐用 uv 管理独立 CPython：…
```

`lwa` 依赖 Python 3.13+（pydantic v2 / typing 特性）。**「建议」行已按当前发行版给出**（`lwa setup` 与 `lwa doctor` 都会读 `/etc/os-release`），照做即可；不要自行执行 `apt/dnf install python3.13`——Ubuntu 22.04/24.04/26.04 与 Debian 12 的仓库里没有这个包：

* **自带 `python3` 低于 3.13**（Ubuntu 22.04 = 3.10、24.04 = 3.12；Debian 12 = 3.11）：用 uv 装独立的 CPython，不改动系统 Python——`uv python install 3.13` → `uv venv --seed --python 3.13 .venv` → `.venv/bin/python -m pip --version` → `.venv/bin/python -m pip install -e .`。`--python 3.13` 必须显式钉住（否则宿主的 `.python-version` 或更新的解释器会抢走选择）；`--seed` 必带，否则 venv 里没有 pip，`lwa update` 会在升级途中断链。
* **自带 `python3` 已是 3.13 或更高**（Ubuntu 26.04、Debian 13、Fedora 43/44）：`sudo apt install python3-venv python3-pip`（Fedora 用 `sudo dnf install python3-pip`）→ `python3 -V` 确认 → `python3 -m venv .venv`。
* pyenv 需要编译依赖、耗时更长；PPA / Deadsnakes 等第三方源属于额外信任边界，不作推荐。

完整步骤、uv 的安装与 PATH 说明、代理下 `pip install -e .` 拉不到构建后端时的处理，见[运维手册「Python 引导」](operations-playbook.md#python-引导imp-068先于下面所有档位)。

### Docker 不可用

```
[fail] docker: Docker 不可用
```

* 确认 `docker` 命令在 PATH 中：`docker version`。
* Linux：确认 dockerd 已启动（`systemctl status docker`），当前用户在 `docker` 组。
* macOS：确认 Docker Desktop 已启动；WSL2：确认 Desktop integration 或发行版内 Engine 仅保留一套。
* 未安装时可用内置脚本：`lwa setup --script` 查看路径，或 `lwa setup --full --yes` / `lwa setup --install-docker`（macOS/Linux）。
* 静态/前端实例不需要 Docker，可继续使用。

### Docker 权限不足（管理页显示 stopped，容器实际在跑）

```
[fail] docker: Docker 权限不足（无法访问 docker.sock）
```

或实例 `last_error` 含「Docker 权限不足」。

常见于刚执行 `usermod -aG docker` 后：**当前 shell / manager / daemon 尚未继承 docker 组**。

1. `newgrp docker` 或注销后重新登录；
2. 若刚跑过 `setup --full` 且 exit 2：执行 `lwa setup --full --resume`；
3. 重启后台进程，使与 CLI 权限一致：

```bash
lwa manager off && lwa manager on
lwa daemon off && lwa daemon on
# 若用了自启动：
# systemctl --user restart lwa-manager.service lwa-daemon.service
```

4. 再 `lwa capabilities --json` / `lwa status <实例>` / 刷新管理页。

LWA 以安装用户（`serviceUser`）身份运行，不要求 root；CLI、manager、daemon 须共享同一 docker 组身份。观测失败时 registry 写 `observedState=unknown` / `runtimeAccess=permission_denied`，**不会**把运行中容器误标成 stopped；daemon reconcile 也会跳过自动纠正。管理页与 API 在能力降级时阻断容器启停（前端横幅 + 后端 `409 capability_denied`）。

macOS 通常走 Docker Desktop 用户态 socket，较少出现 Linux 式 docker 组问题；权限异常时仍以 `lwa doctor --profile full` 为准。

### Docker Compose 不可用

```
[fail] docker_compose: Docker Compose 不可用
```

V1 要求 Docker Compose 插件（`docker compose` 子命令）。安装 `docker-compose-plugin`，
或升级 Docker Desktop。检测到 v1 独立二进制时会提示改用插件。

### Python / Node 后端能否不用 Docker、本机直跑？

**不能（V1 架构边界）。** lwa 运行时只有：

* 静态 / 前端产物 → `shared-static`（Caddy 或 builtin）；
* 含后端的全栈 → **仅** `docker-compose`。

没有「venv + uvicorn/gunicorn + systemd」式的本地 Python 宿主路径。这与 PRODUCT 定位一致（小主机上 zip 导入后容器化隔离），不是遗漏的 bug。若环境禁止 Docker，只能托管纯静态/前端包，或在机外自行跑后端、不走 lwa 生命周期。详见 [已知限制 · 托管与容器](known-limitations.md#托管与容器)。

### 已有的 nginx + systemd 站点能否被 lwa 纳管？

**不能。** lwa 不提供 `adopt` / 登记外部进程：不会接管系统 nginx、用户自建 systemd 单元或非本工作区的 Caddy。`lwa autostart` 只监管本工作区的 manager/daemon/gateway。

要把旧站纳入：把应用打成 zip，用 `lwa import` 重新部署（静态走统一入口，全栈走 Compose）。继续用外部 nginx 时，请与 lwa 端口错开，且 **不要** 把 Caddy admin `:2019` 或系统 `caddy.service` 与 Full Profile 工作区混用。详见 [已知限制](known-limitations.md#托管与容器)。

### 磁盘空间不足

```
[fail] disk_space: 磁盘剩余 0.8 GB，低于阈值 1.0 GB
```

清理 `inbox/`（已导入的原始 zip）、`logs/`、或 `apps/<id>/source/`（原始快照）。
也可迁移整个工作区到更大磁盘。

## 更新与服务韧性

### `lwa update` 现在会自动 git pull 吗？（IMP-063 / V0.8.0）

会。默认执行 `fetch → 固定候选 OID → git merge --ff-only → pip install -e . → 新解释器接力 Runtime 后半段`。
只做快进：tracked 文件有本地修改、与远端分叉、仓库状态未知（`git_status_unknown`，如 git
status 超时/非零或 HEAD 读取异常）、detached HEAD、浅克隆历史不足都会**拒绝快进**（工作树
零改动）并在 `pip install` / Runtime 重启之前直接失败，给出下一步指引；`--skip-pip` 与
「检测到落后」组合会在快进前拒绝（`skip_pip_conflict`）。只有网络拉取失败才降级
`sourceUpdate warning` 并继续本地刷新；显式 `--no-pull` 跳过源码阶段保留本地刷新能力。
`--no-pull --skip-pip`、已是最新 + `--skip-pip`、断网 + `--skip-pip` 保持旧语义。

* `lwa update --check [--repo ...] [--json]`：只探测远端版本（会 fetch，但不改工作树与
  Runtime；不要求已 init 工作区）。退出码：0 探测完成、1 本地仓库/参数不合法、2 远端不可达。
* `lwa update --dry-run`：零写入预览（不联网、不 fetch、不取锁），数据标 `fresh=false`。
* 无 upstream 的仓库：必须同时给 `--remote <name> --ref <branch>`（MVP 不接受 tag/commit）。
* 代理与凭据：沿用 git 自身机制（`https_proxy` 环境变量、credential helper、SSH remote），
  lwa 不内置代理配置、不存 token。
* 断网/代理失效：`sourceUpdate warning`，仍以本地代码完成全部 Runtime 刷新（离线可用）。
* 本地检查失败（工作树修改/分叉/状态未知）：`sourceUpdate failed`，不执行 pip/重启，报告给出 `errorKind` 与处理建议。
* 非 git 克隆安装：`sourceUpdate skipped` 并提示迁移到 clone + `pip install -e .`。
* 快进后 pip/接力失败：报告附人工恢复链（`git status` 复查 → 干净时
  `git reset --keep <oldHead>` → 重跑 `lwa update`）；不自动回滚。
  若失败原因是当前解释器缺少 pip 模块（issue #27），恢复链会**针对性**改为
  「ensurepip 恢复 pip → 对源码根 `pip install -e` → 重跑 `lwa update`」，
  不再指引依赖被缺失 pip 本身的动作；详见下方专节。

### 升级时报 `No module named pip`（venv 缺 pip）怎么办？（V0.8.11 / issue #27）

V0.8.11 起 `lwa update` 在**快进源码之前**预检当前解释器的 pip 模块：

* **预检发现缺失**：直接失败并给出指引，**不 fetch、不快进、零变更**——
  不会进入「代码已快进、运行环境没跟上」的中间态。按报告里的命令执行
  `<venv>/bin/python3 -m ensurepip --upgrade` 恢复 pip 后重跑 `lwa update` 即可
  （源码未动，重跑走完整流程）。
* **快进后 pip 步骤才失败**（预检与安装之间 pip 被删的竞态）：恢复链为
  ① `<venv>/bin/python3 -m ensurepip --upgrade`；② 同一解释器
  `-m pip install -e <源码根>`（避免新源码新增 CLI 启动期依赖导致 `lwa`
  无法启动）；③ 再跑 `lwa update` 完成收尾（代码已快进，重跑会按「已是最新」
  直接进入环境刷新）；④ 如确需回退代码 `git reset --keep <oldHead>`
  （恢复 pip 后通常无需）。
* `lwa update --dry-run` 也会标注该风险（pip 步骤 warning），便于升级前先修。

历史背景：V0.8.10 及之前，此故障的恢复链指引「重跑 `lwa update`（或
`pip install -e .`）」，两者都依赖被缺失的 pip 本身，形成死循环（issue #27）。

### `lwa update` 收尾 access/doctor 偶报瞬时失败？（V0.8.2 / issue #5）

重启后台服务后立刻刷新访问地址/doctor 存在竞态窗口。V0.8.2 起 update 在重启与自检之间
**等待服务就绪**（只等本次实际重启或拉起的服务，逐项探活，最多约 30s，报告 `waitReady`
步骤；原本未运行、无需重启或重启失败的服务不等待）；超时仅降级
warning 不阻断，提示稍后 `lwa doctor` 复核。若仍见瞬时 FAIL，手动重跑一次即可，持续 FAIL
才需要按 [运维手册](operations-playbook.md) 排障。

### 机器重启后 manager/网关没了、别名入口失效？（IMP-059/060/061）

三个互补机制：

1. `lwa update` 三态 reconcile（IMP-059）：`run/*.json` 标记 enabled 但未运行的自有服务会
   在 update 时自动拉起，报告标注「意外未运行（中断约 X），已恢复」；`--no-reconcile` 仅排障用。
   **V0.8.2 / issue #4**：中断时长 X 改按 live 证据估算（存活的 `run/caddy.pid`、systemd
   `InactiveEnterTimestamp`），detached 时代的陈旧 `run/gateway.json` 不再采信；无法确定时
   不再虚报时长。
2. `lwa doctor`（IMP-060）：`service_runtime_state` 对 enabled 未运行直接 **FAIL**（附
   `lwa manager on` 等恢复命令），对**已停用但进程残留**的服务 WARN（建议 `lwa X off` 清理）；
   `restart_resilience` 对任一 enabled 服务缺自启单元（逐项差集，含 gateway）/ 单元已装未启用 /
   无 linger / 容器 restart 策略不符给出 **WARN** 与实证修复命令。
   **issue #33**：`service_version_drift` 比对管理页 `/api/health` 与 daemon/gateway 状态文件里的
   绑定版本 vs 当前代码。`lwa update` 后未重启时会 WARN（doctor 不再全绿），建议再执行
   `lwa update`（无代码更新时仍会协调重启运行中的服务），或用更轻的
   `lwa services restart`（只协调重启三服务，不拉源码 / 不重装 pip）。
3. 缺省安全（IMP-061）：`lwa autostart install` 在 caddy 环境默认纳入 gateway 单元、默认
   尝试 linger；`lwa init`/`setup` 收尾在 Linux systemd 环境 TTY 交互引导安装。一条命令修复：
   `lwa autostart install --with-caddy --linger`。

### 服务启动失败后 update 还会自动拉起吗？（IMP-064 / V0.8.9）

`run/{manager,daemon,gateway}.json` 的 `enabled` 只表用户意图，启动失败不再把它写回
false——失败事实落在 `last_start_error`（原因/时间/来源）与 `consecutive_start_failures`
观测字段。要点：

* **失败自愈路径**：`lwa <svc> on` 失败 → 意图保持开、pid 清空、失败计数 +1；下一次
  `lwa update` 的 reconcile（未熔断时）自动拉起并标注「意外未运行，已恢复」。
* **熔断（防 boot loop）**：连续 ≥3 次失败且最近一次在 24h 内 → update 跳过自动拉起并
  明示 `lwa <svc> on` 手动恢复；冷却过期（>24h）放行再试一次。**手动 on 不受熔断限制**，
  手动 on 成功即清零计数；监督器（systemd/launchd）的 KeepAlive 重启语义不受影响。
* **doctor/status**：`lwa doctor` 对 enabled 未运行报 FAIL 并附上次失败原因（熔断时明示）；
  `lwa status` 自有服务段、`lwa manager/daemon/gateway status` 透出失败观测。
* **联动不翻意图**：`gateway off` 后 `lwa manager on` / update 不再把 Caddy 拉起；
  首次启用网关请显式 `lwa gateway on` 或 `lwa autostart install`（安装期置意图为开）。
* **存量污染**：本版本前因失败路径写成 `enabled=false` 且无失败记录的旧文件，与真·用户
  off 无法区分，不会自动翻回——请手动 `lwa <svc> on` 恢复。

## 导入类问题

### 零依赖 stdlib Python 服务如何导入（issue#1）

纯标准库 `http.server` 服务（无任何第三方依赖）会被 scanner 弱信号识别为
`backend-container`（stack=`stdlib-http`，置信度 medium）：顶层 `server.py` /
`app.py` / `main.py` 任一文件的 **import 语句**（AST 解析，非字符串包含，BUG-534）
import 了 `http.server` 或 `socketserver` 即命中，启动命令为
`python <入口文件>`，且零依赖项目不落任何 pip 依赖层（BUG-540）。无需再
"伪造"框架依赖绕过。

**弱信号优先级最低**：若源码根存在 `index.html` 或其他 HTML 静态证据，会优先
识别为 `static`（BUG-541）--stdlib 信号只在无静态证据、无 Python 工程文件
（`requirements.txt` / `pyproject.toml` 等）时才作为兜底生效。带预览脚本的
静态站不会因此被降级为容器应用。

注意：应用应从 **`PORT` 环境变量**读监听端口（compose 已统一注入
`PORT=${INTERNAL_PORT}`，默认 8000），否则探针探测的端口与应用实际监听端口
不一致，首次启动会判定失败。

### zip 导入失败：路径穿越（zip slip）

```
ZipImportError: 检测到路径穿越（zip slip）：../../etc/passwd
```

导入器对所有 zip 成员做 `safe_extract` 检查，任何成员解析后落在解压目录之外都会被拒绝。
这是 [安全边界](security-boundary.md) 的强制保护。请用正规工具重新打包。

### 生成 Dockerfile / Compose 失败：critical 安全问题

```
RuntimeError: 生成的 Dockerfile 含 critical 安全问题（pipe_to_shell），已拒绝写出
RuntimeError: 生成的 compose.yaml 含 critical 安全问题（privileged），已拒绝写出
```

`generate_dockerfile` / `generate_compose` 在落盘前跑审计：Dockerfile 的 `ADD <url>`、
下载后经管道或命令分隔符直接交给常见解释器执行的高危链，以及 Compose 的
privileged / Docker socket 等为 **critical**，
直接拒绝写出。常见原因：

* `local-web.json` 的 `entry.install` / `entry.build` 含下载执行链（如
  `curl … | sh`、`curl -o /tmp/x && sh /tmp/x`、`wget … | python`）。
* Skill 或手工改写的模板引入了远程 `ADD` / 危险 Compose 字段。

处理：去掉供应链风险指令，改用 `COPY` + 包管理器安装；详见 [安全边界](security-boundary.md)。

### 容器构建 pip 下载很慢或失败？（V0.8.9 / issue #18）

生成的 Dockerfile pip 层按**源链**执行：主源（china 默认阿里云）→ 官方 PyPI → 腾讯云，
每段带 `--retries 3 --timeout 60`，主源**硬故障**（不可达/超时）时 `||` 切下一段，
全链失败才让构建失败并把换源提示打进 build 日志。

* 可在 `local-web.yml` 的 `buildMirrors` 调整：`pip`（主源）、`pipFallbacks`（备用链，
  `[]` 表示只走主源）、`pipRetries` / `pipTimeout`；`enabled: false` 全部走官方源。
* `||` 只管硬故障：主源**慢但能通**时 pip 会在主源上耗完，切源不会发生——此时请直接
  换主源（改 `pip` 字段）或走代理。
* 已知事实：requirements 变更后重构建会**全量重新下载**（实测镜像源响应头使 pip
  HTTP 缓存未命中，BuildKit cache mount 在位也不救）——加一个小包也要等全部依赖
  下载完成，这不是源切换能解决的问题。

### 容器构建 apt / 系统包失败或极慢？（issue #34 / #35）

ffmpeg 等**运行时**系统包请写入 `systemDeps`（不要只塞进 `buildHooks`）。Python（Debian）
会渲染到 `COPY current/` **之前**，并走与 pip 对称的 apt 源链（china 默认阿里云 → 清华 →
官方 `deb.debian.org`，每源 `Acquire::Retries=2` / 超时 30s，带 BuildKit apt cache mount）。
Node（`node:24.22.1-alpine`）则用 `apk add --no-cache`，并且位于 npm 依赖安装层**之前**
（node-gyp 缺 `python3` / `make` / `g++` 走这里）；这条路径不走 apt 切源。`buildHooks`
仍在依赖安装之后，补不了安装期已经失败的原生模块。

```bash
lwa configure <id> --system-deps ffmpeg
lwa rebuild <id>
```

含 `apt-get` 的 `buildHooks` **不会**自动改写（通用 shell 可能含条件分支或自管源）。
请把系统包迁到 `systemDeps`：

```json
{
  "systemDeps": ["ffmpeg"],
  "buildHooks": []
}
```

原先写在 hook 里的 `apt-get install -y ffmpeg` 删除即可，由 LWA 统一做包名校验、
镜像选择、有限重试与 cache mount。构建失败时 `lastError` 会给出分类（apt / 内存 /
磁盘）以及 **不确定** 的 Killed 证据，不会单凭 `Killed` 断言 Docker VM 内存不足。

* 可在 `buildMirrors` 调整 `aptMirror` / `aptFallbacks`（`[]` 只走主源）/
  `aptRetries` / `aptTimeout`。
* apt 下载「卡很久不报错」（`aptTimeout` 只管连接/无数据超时，重试叠加多 IP 仍可能拖数分钟）：
  设 `buildMirrors.aptBudget`（秒，默认 0 = 不限）给**每个源**一个总时间预算，到点放弃该源并
  切下一个 `aptFallbacks`；日志会出现“apt 在 Ns 总时间预算内未完成下载”。预算只约束
  update 与下载阶段，dpkg 安装在下载完成后离线执行，不会被打断；预算宜大于该源正常下载所需
  时间（大包多时建议 ≥ 300）。
* 长 apt 下载会抬高 Docker Desktop VM 内存；并发构建更容易 OOM。提高 Desktop 内存上限，
  或把 `buildConcurrency` 保持为 1。
* 连续失败约 3 次后 daemon 自愈进入小时级熔断，约 5 次后停止自动重试；`lwa status`
  与管理页详情会提示。清熔断：`lwa start` / `lwa rebuild`。

### 存活探针超时但其实是应用启动即崩？（issue #35）

探针失败会附带容器状态与 `docker logs` 尾部。若容器 `restarting` / 反复退出，文案会
写明「启动即崩，见容器日志」——常见原因是非 root 用户无法在 `/app` 下建目录（LWA 默认
只 `chown` `/app/data`）。把运行时目录改到 data 卷，或在构建钩子里 `mkdir` + `chown`。

另一个成因是**源码对运行用户不可读**：宿主 umask 为 `077` / `007` 时导入的源码是
`0600` / `0700`，`COPY` 原样带进镜像，非 root 运行用户读不到。表现因项目而异：Python
包回落到 `site-packages`，实例目录随之变成不可写的 `/usr/local/var/<包名>-instance`，
`init-db` 报 `unable to open database file`；Node 项目读 `package.json` 报 `EACCES`。
生成 Dockerfile 时检测到这种情况会自动补一条 `chmod -R a+rX /app`（只补读权限，不放开
写），常规权限下构建产物不变。日志里 `import` 的路径不在 `/app` 下即可按此排查。

首次部署启动失败时，回滚会把本次创建的容器与网络 `compose down`（包括处于重启循环的
容器），不留残留。之后 `lwa remove` 即使 `docker/compose.yaml` 已被回滚删除，也会按实例的
项目标签收回容器与网络；若同名容器属于其他工作区，则拒绝删除并在日志里说明原因。

### 别名设过一次、活验证 502 后入口 404？（issue #35）

期望别名会记在 `desiredAlias`。容器健康探针通过后，`lwa start` / `lwa rebuild` 会自动
补登记并再做活验证。也可手动 `lwa alias set <id> <slug>`。显式 `lwa alias clear` 会
清空期望别名，不再自动补登记。

### 设置过的路径别名会因启动检查被清掉吗？（V0.8.9 / issue #21）

不会。别名是用户资产：**已通过过活验证**的别名（或别名片段在本次启动前就存在的
存量实例）在启动后活验证失败时只记 warning 与 `path-alias` 事件，别名元数据、
片段、registry 登记全部保留。只有**从未验证过的 deferred 别名**（导入期设置、
首次启动前无片段）在首次活验证失败时才按 BUG-586 收敛清除。另：统一入口对未
命中任何别名路由的请求返回 **404**（此前是 200 空体，入口静默失效难定位）。

### 别名验证失败时命令的退出码是什么？（V0.9.3 / issue #52，决策 D2）

`lwa start` / `restart` / `rebuild` / `import --update` 收尾统一输出一行别名摘要
`别名 /<alias>/:passed | failed(<原因>) | skipped(<原因>)`。失败按性质分类：

* **content 级**（不带前缀的加载型绝对资源、JS/CSS 返回 HTML、MIME 错误）：内容已
  更新/实例已启动，但别名不可用——命令以**退出码 4**（部分成功）结束，脚本可据此
  与「没更新成」（退出码 1）区分；修复后重新执行同一命令即可。
* **transient 级**（连接拒绝、5xx、超时）：维持 issue #21 的保留策略，只告警，
  退出码 0。
* **skipped**（非 Caddy 后端 / 显式跳过 / 实例未运行）：退出码 0。

`--ignore-alias-guard` 可显式跳过守卫（记审计事件）。`import --update` 时若实例
已有别名，新内容会在**换入前**过同一道守卫，未通过即拒绝且 `current/` 零副作用
（决策 D3），拒绝文案给出补救命令；`--ignore-alias-guard` 可越过。

`lwa import --path-alias` 遇到 Vite 源码入口（`frontend/index.html` 引用
`/src/main.ts`，产物尚未生成）时**不会误拦**（issue #142）：导入会开启
`buildBaseFromAlias`，首次构建注入 `VITE_BASE=/{alias}/`。已经构建好、入口仍是
绝对 `/assets/…` 的静态产物照旧拒绝。

源码豁免只识别实际的模块脚本标签，并确认引用的源码文件存在；注释、正文、内联脚本
里的 `/src/main.ts` 字符串不算入口。同页其他未带别名前缀的绝对加载资源仍会被拒绝。
项目配置仍须读取 `VITE_BASE`，或使用显式 `--base` 构建参数，才能生成正确的产物路径。

### 回滚会把数据（data/）也退回旧版本吗？（V0.9.4 / S3-01，决策 D8）

**不会。** 有限回滚只还原镜像与生成配置（compose.yaml / Dockerfile / .env 的
快照），`data/` 目录原样保留。这是有意为之：数据回滚涉及应用语义（表结构、
迁移方向），LWA 无法保证正确性。注意副作用——`preStart` / `buildHooks` 含
迁移命令的实例，回滚后的旧代码可能**无法兼容当前数据库结构**，因此这类实例
回滚必须显式 `--yes`（管理页勾选「我已了解风险」），命令会醒目提示风险。

回滚成功后，`lwa start` / `lwa restart` 会继续用留档镜像和快照生成物，**不会**
按 `apps/<id>/current/` 里已经更新过的源码重新构建。这是有意的：否则一次 start
就会把刚回滚掉的版本再部署回来。要回到当前源码请显式 `lwa rebuild`。

### 镜像版本留档占磁盘吗？可以调吗？（V0.9.4 / S3-01）

占，但有边界：每个容器实例默认只保留最近 **3** 个成功构建的镜像标签
（`lwa-<id>-app:b<build_id>`）与生成物快照，由 `local-web.yml` 的
`imageRetention` 控制（调大需更久历史时改它）。**部署成功后**自动 GC 超出的
版本；正在使用的镜像与上一个可用版本**永不删除**，GC 只摘标签、不动共享层。
`lwa status <id>` 显示保留版本数与合计占用，`lwa versions <id>` 列出仍留档的
版本（已被 GC 清理的版本不再显示；构建史仍可在构建记录与时间线中看到）。

### daemon 自愈会把失败的重建再跑一遍吗？（V0.9.4 / S3-01）

默认不会先重建。`selfHealPreferLastGood`（默认 true）下，daemon 发现「最近一次
操作失败且容器缺失」时，优先**拉回上一可用镜像版本**（事件 `rollback_self_heal`，
同样不回滚 data/）；只有没有可回滚版本或拉回失败，才回退到按当前源码重建的
常规自愈。容器仍在服务（如先建后换补偿成功、旧版本还在跑）时不触发回滚。

### Flask/Django 实例用什么服务器跑？怎么改成生产服务器？（V0.9.6 / IMP-066）

未显式指定 `entry.start` 时，LWA 会推断 WSGI 入口并默认生成 **Gunicorn** 生产
命令（单 worker、小线程数的低配参数）：Flask 认根 `app.py`/`main.py`/`wsgi.py`/
`app/__init__.py` 中可唯一证明的 `app = Flask(...)` 或 `create_app` 工厂；Django
认 `manage.py` 根 + 唯一 `*/wsgi.py`。项目没声明 Gunicorn 也没关系——生成 Gunicorn
命令时 Dockerfile 会分层安装平台选定的版本范围，不回写你的 requirements/pyproject。

入口无法唯一证明（多个候选 / 找不到入口）时保留 `flask run` /
`manage.py runserver` fallback，不阻断导入，但导入输出、manifest
`preflightSummary` 与 `lwa doctor`（`dev_server_fallback`）都会警告。要消除警告：
在项目依赖里声明 Gunicorn（已声明优先），或调整源码布局让入口可唯一推断，或显式
设置 `entry.start`。显式使用 Uvicorn 等 ASGI 服务器的项目不会被改写。存量实例
只在 `rebuild`/源码更新后重生成时应用该规则，升级 LWA 不改正在运行容器的 CMD。

### access review 里「不确定，不计错位」是什么意思？（V0.9.6 / BUG-843）

`lwa access review` 的绝对 API 路径对照**只对 container 实例**做，而且只用 GET
探测（不会替你发 POST）。`shared-static` 没有同源后端，不跑这项对照。当页面写出的某条路径在入口根
与带别名前缀两处都返回 404 或空 200 时，无法区分「路由不存在」与「该端点只接受 POST/登录
后才能访问」——证据不足，记为**不确定**，以 `ℹ` 开头的提示行输出（`--json` 里在实例的 `notes` 字段，不在 `findings`），不计错位、不升 WARN：只有不确定项的实例和总体都是 OK（issue #155）。若能从 `/<alias>/openapi.json`（读不到再试实例直连口 `/openapi.json`）读到应用的 OpenAPI 规范，且该 path 不含 GET，并且两端实际都是 404，则改为「OpenAPI 标明仅 POST（等），GET 404 为预期」，不再标不确定。OpenAPI 关闭、被 401 拦住、返回 HTML/普通 JSON、或 3xx 到其他应用时保持原来的不确定提示。真正
的错位（入口根 404/空 200 或只拿到 `text/html` 回退、而带前缀处路由确实存在，含 204）仍会照常告警。页面未引用、只出现在 OpenAPI 里的 path **不会**因此升 WARN。同理，前端里
`BASE + '/api/...'` 这类拼接形态不再是绝对路径证据；路径字面量先赋给变量、再以 `P + EP` 形式拼接的间接写法同样不算（字面量不会被当死写绝对路径）。页面没写出任何 `/api/...` 时只探默认兜底 `/api/`、`/api/v1/`：即使入口根缺失、带前缀可达，也只记 `ℹ`（两端都缺失则不出提示）；带前缀只返回 `text/html` 的 SPA 回退时同样不判错位——页面写出的路径记 `ℹ`，默认兜底路径则不出提示。页面明确写出的 `/api/` 仍会对照。

### 不 cd 进工作区能执行 lwa 命令吗？多工作区怎么切换？（V0.9.7）

可以。四种指定方式按优先级：`lwa --workspace <目录> <命令>`（一次性显式，也可 `-w`）→ 当前目录向上发现 `local-web.yml` → `LWA_WORKSPACE` 环境变量 → `lwa workspace use <目录>` 保存的默认工作区（`--clear` 清除，保存在 `~/.config/lwa/default-workspace`）。都未命中时命令会失败并提示这四种方式，不会在项目目录里误建第二套工作区。

### 预构建 static/ 产物过期了 LWA 会提醒吗？（V0.9.6 / #61 检查部分）

会分级提醒，但**只告警、不自动构建**：同一份源码里前端目录比 `backend/static/`
类产物新 → 疑似陈旧（`lwa doctor` 的 `frontend_artifacts_staleness` WARN，`rebuild
--sync` 后也会提示）；前端源码不在导入树内（跨仓）或时间不可区分 → 无法判断（信息
性说明）。`hostBuild` / `preSync` 已支持显式宿主预构建；时效性「确证」所需的
构建期源码指纹尚未接入，配置预构建不代表 doctor 能确证产物新旧。注意这与
「base 配错导致别名白屏」是两类问题——后者走别名资源检查。

### 实例识别为 pending

```
status: pending
```

扫描器没能确定运行形态。常见原因：

* 项目根目录缺少 `package.json` / `requirements.txt` / `pyproject.toml` 等特征文件。
* zip 内有多层嵌套目录且特征文件不在拍平后的根。
* 项目结构特殊（自定义构建）。
* **V0.7.9 已覆盖的误判**：仅 `frontend/` 的 Vite 不再被当成纯静态；`server/` Express 不再 pending；仅 Poetry 声明的 FastAPI 会解析 `[tool.poetry.dependencies]`；预检 REJECTED（如 COPY 源缺失）会置 pending 而不静默放行。子目录含 psycopg2 等重型库仍会 pending。

处理：`lwa scan <id>` 重新识别；仍 pending 时检查 `local-web.json` 的 `lastError`，
或手工补特征文件后重扫。pending 实例会写入「未知 zip 来源」风险提示事件。
**V0.9.9 起**：pending 实例的 `start` / `rebuild` / `restart` 一律拒绝（不再以静态
形态伪成功返回未构建源码），`stop` 只登记停机意图、不会把 pending 改成 stopped。
确认形态的官方通道是 `lwa configure <id> --kind ... --runtime ...`（V0.9.8 起），
或修正源码后重扫、识别成功即自动升为 stopped。

### slug 冲突与冗余实例

* **手动 `lwa import`**：同名 slug 已存在时会**报错**，提示使用 `lwa import <zip> --update <id>` 原地升级；不会静默覆盖，也不会自动建 `my-site-2`。
* **daemon 自动导入（IMP-011）**：slug 冲突时记 `import_conflict` 事件并提示 `--update`，**不再**自动追加 `-2/-3`；导入成功后 zip 会移入 `inbox/processed/`。
* **连续失败死信（BUG-297）**：同一 zip 指纹连续失败默认 5 次后移入 `inbox/failed/`；修好后移回 `inbox/` 根目录即可再试。
* **`--update` 后容器仍是旧版？**：容器实例必须 **rebuild 镜像** 才会跑新源码。V0.5.2 起，running 容器的 `--update` 默认走 `lwa rebuild`（不再轻量 `restart`）。若用了 `--no-restart`，请手动 `lwa rebuild <id>`。
* **`rebuild` 后跑的还是旧版？**（issue #8）：`rebuild` 只重建镜像 / 产物，不同步上游源码——folder / git 源在导入后再有改动时，重建出来的还是 `current/` 里的旧内容。`rebuild` 前会自动做源码陈旧检测（folder 比对内容指纹，git 短超时 `ls-remote` 比对 OID；检出时打印黄色警告并写 `source_stale` 事件，不阻断；git 离线不警告）。修法：`lwa rebuild --sync <id>`（先同步源码再重建，仅 folder/git 源）或 `lwa import --from-dir/--from-git --update <id>`。`lwa doctor` 的 `source_freshness` 检查（WARN 级、纯离线）可批量列出漂移的 folder 源实例。静态实例 rebuild 时若原端口仍由本实例站点监听，会复用该端口（V0.9.1），不会再换一个 hostPort。
* **更新后数据库指向空库？**：**V0.7.8** 起 `generate_env` 重新生成 `.env` 时会保留已有 `DATABASE_URL`，不再被源目录占位 SQLite 文件（如 `_empty_check.db`）覆盖。若需手动修改 `DATABASE_URL`，直接编辑 `docker/.env` 后 `lwa rebuild <id>`。
* **Gate-C 报 database 能力未通过？**：**V0.7.8** 起 `_verify_sqlite_database` 在 manifest 声明的文件未命中时，回退扫描 `data/` 目录下所有 `.db`/`.sqlite`/`.sqlite3` 文件，只要存在一个有效 SQLite 数据库即视为能力满足。
* **同包重复导入**：同一 zip 指纹（`sourceZipHash`）会产生冗余实例。清理：

  ```bash
  lwa remove --redundant          # 预览并清理（保留每组最早者）
  lwa remove --redundant --purge  # 连磁盘一起清
  ```

  携带独立配置（路径别名 / buildEnv）的冗余实例默认**跳过**（预览列表会标注「将跳过」），确要删除需追加 `--allow-config-loss`（issue #31）。或在管理页勾选「仅冗余」后「批量删除冗余」（弹窗列明每个实例的处置）。任意项目的行内「删除」走 IMP-035 双阶段确认（可仅移除或彻底删除）。详见 [管理页](manager-page.md) 与 [运维手册](operations-playbook.md)。

### 文件夹源导入（IMP-047 / V0.7.0+；管理页选目录 IMP-051 / V0.7.1）

```bash
lwa import --from-dir /abs/path/to/my-site
lwa import --from-dir /abs/path/to/my-site --update <id>
```

* 路径建议写**绝对路径**。相对路径会先按当前工作目录解析：解析后与已记录目录相同则按原绝对路径更新；`--allow-source-change` 换到新目录时，写入的是解析后的绝对路径。解析进工作区内部仍会被拒绝。
* 请选**项目根或 `dist/`**（含 `index.html` / `package.json`），不要只选 `src/`——否则易落入「待识别」且无法启动。
* LWA **复制**进 `apps/<id>/`，不会在关联目录就地运行。
* `--update` 时传入的目录默认须与实例关联路径一致，否则 Exit 2（不会静默改用别的目录）。确要更换关联目录并保留 id、端口、路径别名和 `data/`，加 `--allow-source-change`（交互终端会先确认新旧目录与指纹）；`--dry-run` 只展示计划、不写盘。不要删实例再导入来换目录。
* 内容未变会跳过更新。详见 [运维手册 · 文件夹源](operations-playbook.md) 与 Skill `lwa-import-folder`。
* **管理页「选择文件夹」**（IMP-051）：仅用 `http://127.0.0.1:…` 打开管理页时可用；局域网访问须手输 LWA 机器上的绝对路径。
* 识别失败（pending）时管理页会报错并保持对话框打开，不会冒充「导入成功」。
* 纯中文显示名时，实例 ID 优先取文件夹名（避免多次撞成 `instance`）。
* 导入进行中不要立刻 `lwa update`：升级会先等待导入空闲（约 180s），超时则跳过重启 manager/daemon。

### GitHub 源导入（IMP-065）

```bash
lwa import --from-git https://github.com/<owner>/<repo>
lwa import --from-git https://github.com/<owner>/<repo> --ref dev --subdir frontend
lwa import --from-git https://github.com/<owner>/<repo> --update <id>
```

* **仅支持 `https://github.com`**（MVP；SSH / `git@` / gitlab / gitea / 带
  userinfo 或 `?`/`#` 的地址一律拒绝）。`/tree/<branch>/...` 网页地址请改用
  仓库根地址 + `--ref` + `--subdir`。
* LWA 在宿主机**一次性浅克隆**到工作区外临时目录后复制进工作区（与 zip 同
  管线）；实例内不保留 `.git`，不缓存仓库。
* **更新**＝ `git ls-remote` 探测远端：无新提交提示「无需更新」（零重建）；
  有新提交重新克隆并原地升级（保留 id / 端口 / data / 别名）。`--update` 传入
  的仓库必须与实例记录一致（换仓库先删除再导入）。用完整 commit SHA 导入（钉版）
  的实例，`--update` 不探测远端、始终报「无变更」；要换版本请显式传新 `--ref`
  并加 `--allow-source-change`（改 ref / 子目录同样需要，避免静默换版本）。
* **无凭据快速失败**：git 子进程带 `GIT_TERMINAL_PROMPT=0` 且关闭 stdin——私有仓 401 时不会在后台等终端输入直到超时，而是立即失败（credential helper
是非交互的，不受影响；克隆超时杀整个进程组，不残留 `git-remote-https`）。
* **私有仓 / 代理**：凭据（credential helper / `gh auth`）与 `https_proxy` 都
  配置在 **LWA 所在机器**上——从手机/其他电脑的浏览器导入私有仓时，用的是
  LWA 机器的凭据，不是浏览器那台机器的。LWA 不托管任何凭据。
* 仓库过大（>2 GiB 或克隆超 180s）会拒绝导入；Git LFS 对象只保留指针文件；
  submodule 不递归（需要时改用文件夹导入）。
* 管理页「从 GitHub 导入」对话框**不限本机**（LAN + token 可用）；git 实例
  卡片展示仓库地址 / 分支 / 短 SHA，「从源更新」按来源类型自动分流。
* 缺 git 可执行时：导入入口直接报错（`git_missing`），`lwa doctor` 出 WARN
  （不影响 zip / 文件夹导入）。详见 Skill `lwa-import-git`。

## 容器类问题

### 容器需要额外挂载宿主目录（extraVolumes，issue#1）

挂载的正式出口是 `apps/<id>/local-web.json` 的 `container.extraVolumes`
（字符串数组，compose 短格式 `宿主路径:容器路径[:ro]`）：

```json
"container": {
  "extraVolumes": ["/home/user/.openclaw/workspace:/workspace:ro"],
  ...
}
```

命令行设置（整组替换，可重复）：

```bash
lwa configure <id> --extra-volume /home/user/data:/workspace/data:ro
lwa configure <id> --clear-extra-volumes   # 清空
```

改完执行 `lwa restart <id>` 即可生效，**无需 rebuild**：start / restart 会先按 manifest
重新渲染 compose，挂载变化会触发容器 recreate。安全边界仍在：家目录整体（`/home`、
`/Users`）、`/etc`、`docker.sock`、`.ssh`/`.aws` 等凭据目录挂载会被 compose 安全审计拒绝，
`configure` 保存前即拒绝（与渲染时同一套校验）。

> 不要手工编辑 `docker/compose.yaml` 追加挂载。start / restart 会按 manifest 重新渲染并**覆盖**
> 手改内容，覆盖时会在日志中告警；手改的内容不会持久保留。请只使用 `extraVolumes`。
> 若运行中的容器与配置不一致（例如改了配置但未 restart），`lwa doctor` 的副本一致性检查
> （`state_consistency`）会报告 `容器挂载` 漂移。

### 应用需要构建钩子 / 启动前迁移怎么办？（buildHooks / preStart，issue#7）

手工改 `entry.start` 塞初始化命令会在下次 `lwa rebuild` 重生成 Dockerfile 时被
抹掉。持久化出口是 `apps/<id>/local-web.json` 的两个字段（home-bookshelf 风格示例）：

```json
"buildHooks": ["python scripts/build_skills_bundle.py"],
"preStart": "alembic upgrade head"
```

* `buildHooks`：字符串数组，镜像构建期在依赖安装完成、源码拷入之后于 `/app`
  （源码根）逐条执行 `RUN <hook>`，适合构建期的资源打包/代码生成脚本。
* `preStart`：容器每次启动时先执行，成功后才 `exec` 启动命令（CMD 变为
  `sh -c "<preStart> && exec <start>"`），适合数据库迁移等启动前步骤；
  preStart 失败则容器直接退出，不会带病启动。
* 两个字段都不允许换行符；下载后直接交给 shell / Python / Node
  等解释器的高危执行链会被 Dockerfile 安全审计拒绝落盘。该审计是
  高危模式门禁，不等同于构建沙箱。改完后 `lwa rebuild <id>` 生效。
* **V0.9.2 起模板自行把前端产物拷到后端 `static/`，且不 `rm -rf`。** 旧文档
  （issue #47）里的绕过钩子
  `rm -rf /app/static && mkdir -p /app/static && cp -a /app/frontend/dist/. /app/static/`
  会删掉同目录下应用自有文件（例如 Skills bundle）。存量实例请
  `lwa configure <id> --clear-build-hooks` 后重建；`lwa doctor` 的
  `build_hooks_artifact_conflict` 会告警。确认仍要执行该钩子时用
  `lwa rebuild <id> --force`。LWA **不会**擅自删除用户钩子。
  检查会区分删除目标和管道、重定向目标：例如 `rm -rf /tmp/cache > /app/static/cleanup.log`
  不会被当成删除 `static/`；在管道中实际执行 `rm -rf /app/static` 仍会被阻止。

### 前端构建需要注入环境变量怎么办？（buildEnv，DEV-132）

推荐使用 `lwa configure <id> --build-env KEY=VALUE`（整组替换，可重复），详细选项见本页末尾。宿主前端构建注入安装/构建命令环境；容器实例则写入 Dockerfile `ARG`/`ENV` 与 Compose `build.args`（issue #39）。

前端项目的构建产物常依赖部署期参数（最典型：路径别名下的 Vite `base`）。
此前只能在 `entry.build` 里烤命令前缀（如 `VITE_BASE=/<alias>/ npm run build`），
但 `entry` 不在重扫保留清单——`lwa scan` / `import --update` 重建 manifest 时会被
重置，别名实例 rebuild 后即白屏。持久化出口是 `apps/<id>/local-web.json` 顶层字段：

```json
"buildEnv": {"VITE_BASE": "/my-alias/"}
```

* 宿主前端：`lwa rebuild` / 启动构建时以 `{**os.environ, **buildEnv}` 注入安装与构建命令
  （subprocess env 是整体替换语义，故以 `os.environ` 为底，PATH 不丢）。
* 容器实例：生成 Dockerfile 时声明同名 `ARG`/`ENV`；Compose `build.args` 写入 **manifest 字面值**（`$$` 转义 `$`），不走 `docker/.env`、也不被宿主同名环境覆盖。`HOST_PORT` / `INTERNAL_PORT` 等运行管理键禁止写入 `buildEnv`。
* `buildEnv` 与 `buildHooks` / `preStart` 同属重扫保留清单，`lwa scan` /
  `import --update` / git 更新不会清空。
* 项目侧需自行读取：如 Vite 在 `vite.config.js` 用
  `base: process.env.VITE_BASE ?? '/'`。若不想改项目配置，Vite 还有通用写法：
  把 `entry.build` 改成 `npm run build -- --base=/<alias>/`（CLI `--base` 覆盖），
  但该值烤在 `entry` 里，**不在保留清单**，重扫后需检查是否被重置。
* 应用源码若把默认 base 烤死为别名（编译期默认值），裸构建产物将只能服务别名
  入口，端口直达白屏——base 应是部署期参数，默认值保持 `'/'` 通用。

### "实例 xx 正在被其他操作占用"（issue#1 / issue #17）

lifecycle 锁在同一实例的操作间互斥（build/探针/回滚全程持锁）。探针失败后的
回滚收尾、daemon 自愈重建都会短时间占锁。V0.8.8+ 的报错按持有者状态分流：

* **持有者存活且心跳仍在刷新**（如 daemon 正在执行长构建，可持续数十分钟）：
  提示"请耐心等待该操作完成，无需手动重试"——这是正常进行中的操作，不是
  死锁，不要 kill 持有者；
* **持有者存活但心跳停滞**（超过 1800 秒观测阈值）：疑似持有者卡死，可排查
  并在确认无有效工作后**安全终止持有进程**（其文件锁随进程退出自动释放），
  再重试本操作。**不要手工删除 `run/lifecycle-<id>.lock`**——会破坏锁互斥
  （BUG-213 同 inode 设计），且项目没有 unlock 命令；
* **持有者进程已退出**：文件锁已随进程退出释放，稍候重试即可接管。

另外 daemon 对**刚失败**的实例会先退避一个周期（默认 60s）再自动重建，避免
与手工 `lwa restart` 相撞。daemon / manager / Agent 通道触发的操作，其
起止与 `lifecycle_stage` 阶段会镜像一份到 `logs/lwa.log`，行首带
`source=`（`source=daemon` 完整日志在 `logs/daemon.log`，issue #16；
`source=manager` 在 `manager.log`；`source=agent` 为 Agent 通道操作，
issue #59 / S2-08），构建失败后无需手动重试，盯 `lwa.log` 即可看到自动恢复进度。

### rebuild / restart 报「实例仍在运行，<操作> 已中止」？（issue #54 / N3）

`lwa rebuild`、`lwa restart`、runtime recreate（配置指纹变化触发的 force-recreate）
与工作区迁移在动手前都必须先停掉旧容器。**停机失败（`docker compose down/stop`
报错，或容器运行状态无法确认）时操作立即中止**并报「实例仍在运行，<操作> 已中止」：

* 旧容器仍在服务，**manifest 的 `containerId`/`imageId` 不会被清空**——修好
  Docker 后重试即可，不会出现「身份丢了、旧容器又删不掉」的半成品现场；
* 实例**不会被标为 failed**，registry 状态保持操作前的观测值；
* 容器本来就没在跑时停机视为成功，操作照常继续。

迁移路径的停机失败还会被 S1-05 停机安全门兜底：后置校验确认仍有容器存活时
MOVE 不会执行，`--force-quiesce` 可显式越过。

### rebuild 失败了，我的旧服务还在吗？（issue #51 / N7，先建后换）

**在跑的容器实例**重建默认走「先建后换」：

* **构建失败**（依赖装不上、buildHook 非零等）：旧容器从未被停，全程在服务；
  命令报「构建失败，旧版本仍在服务」并非零退出，`docker/` 下的生成物已自动
  恢复为重建前快照，重试前修 Dockerfile/依赖即可。
* **新版本 up 或验证失败**（旧容器已停）：自动补偿——down 新容器、恢复快照、
  把保留的 `:prev` 镜像打回 `:latest`、拉起旧版本并验证。补偿成功则服务无缝
  回到旧版本，命令报「重建失败，已回滚到旧版本并恢复服务」；补偿也失败时实例
  标 failed，`lastOperation.rollbackNotes` 列出残留项，需人工处理。
* 以上两类失败都记录在 `lastOperation`（`lwa status` 输出失败详情；管理页状态列保持单一「运行中」徽标，实例名称旁显示行内「上次重建失败」标签，悬停及详情「最近操作」展示完整时间与原因），**实例不会被误标 failed、旧服务不受影响**。
* 构建期间旧实例照常服务，构建进度见 `apps/<id>/logs/build.log` 与
  `lastOperation=building`。

**例外**：manifest `container` 段设了 `"rebuildStrategy": "stop-first"` 的实例
（低内存小主机的逃生口）恢复旧的先停后建顺序——此时构建失败没有旧版本可回退；
首次部署（无旧容器）也谈不上回滚。

### 宿主 Node 24 与项目要求的 18–22.x 不兼容

优先给工作区配置备选 Node，而不是直接忽略 engines。`nodeFallbackPaths` 填 Node
可执行文件的绝对路径，文件名必须为 `node`（不能写成同目录的 `node22`），例如：

```yaml
nodeFallbackPaths:
  - /usr/local/opt/node@22/bin/node
```

LWA 会读取项目 `engines.node`：默认 Node 已兼容时保持不变；不兼容时选择版本最高
且满足要求的备选，仅修改该项目 install、宿主 build 和 `hostBuild`/`preSync` 的
`PATH`，不切换系统全局 Node。已知默认 Node 与 engines 失配且无兼容备选时，
宿主前端构建和 `hostBuild` / `preSync` 均在执行前明确阻断。
只有确认风险后才设置 `nodeEnginesIgnore: true`；找到兼容备选时不会使用该忽略开关。
自定义 `hostBuild` / `preSync` shell 命令保持原样；需要忽略包管理器自身校验时，
须在自定义命令中明确配置对应参数，LWA 不向多段 shell 命令末尾拼接安装参数。
LWA 不自动安装 Node，容器内镜像版本仍独立按 engines 选择。

### 宿主前端构建「命令超时（1800s）」

宿主侧 install / build 单步超时默认 1800s（`local-web.yml` 的 `hostBuildTimeout`，
60～7200；monorepo 首次 install 至少按 1800s 计）。超时报错会注明「缓存已独立于
current/，不必重装全部依赖」——包管理器缓存在工作区 `run/pkg-cache/<包管理器>/`，
网络抖动时直接重试即可，不会从零下载。大仓库确实装不完时再提高 `hostBuildTimeout`。
构建错误摘要会附下载源与代理路径诊断；某个源连续失败的冷却记录见
`run/source-health.json`。`build.log` 按 `======== LWA-BUILD … attempt=N ========`
分段追加，排障只看最后一段。

### 构建失败（OOM）

小主机并发构建易 OOM。`local-web.yml` 的 `buildConcurrency` 默认 1，
**不建议调高**。仍 OOM 时：

* 降低 `defaultResourceLimits.memory`（但需保证应用能启动）。
* 用资源 profile 更小的实例（`resourceProfile: tiny`）。
* 查看 `apps/<id>/logs/build.log` 定位具体失败步骤。

### 取消进行中的构建

排队中或正在 `npm`/`pip`/`docker compose build` 时可用：

* CLI：`lwa cancel-build <id>`
* 管理页：实例行「取消构建」
* API：`POST /api/instances/{id}/cancel-build`

取消只停止当前工作，**不会**自动删除构建缓存、旧镜像或用户数据。
首次 `lwa start` 触发的构建同样可取消（BUG-990）：取消会使该次 `start`
以非零退出码结束，不会触发 Gate-C 回滚降级。
排队任务直接 `cancelled`；进行中会先进入 `cancelling`，再落到
`cancelled` 或 `cancel_failed`（不会仅因发出请求就假报已停）。

### 容器启动后立即退出

```
status: failed, lastError: 容器退出码 1
```

* `lwa logs <id> --category run` 看应用日志。
* 常见：应用监听 `127.0.0.1` 而非 `0.0.0.0`（容器内需监听 `0.0.0.0` 才能被端口映射访问）。
* 常见：`internalPort` 与应用实际监听端口不一致。检查 `local-web.json` 的 `container.internalPort`。

### 实例状态为 VERIFYING / DEGRADED / FAILED（IMP-058 Gate-C）

**V0.7.7** 起 `lwa start` 对首次部署的容器实例执行实证校验状态机：

* **VERIFYING**：容器已 `compose up` 但存活探针尚未通过（等待 HTTP 响应）。正常情况下几秒内自动转为 RUNNING。
* **FAILED**：基础存活不可达（连接拒绝/超时），或**用户显式声明的就绪探针**（`lwa probe set`）未按期望状态通过。不假报 running。查看 `lwa logs <id> --category run` 排查根因（常见：应用启动 crash、端口不对、启动脚本被 shell 操作符拆碎）。
* **DEGRADED（降级运行）**：后端进程状态仍保持 RUNNING（验证结论独立记入 `verificationSummary`，不覆盖进程观测态）；管理页状态列将其统一收敛为单一状态「降级运行」（不再叠加双徽标），悬停显示告警提示，详细字段见 manifest/API 的 `verificationSummary`（含 `optionalWarnings` / `probeNotes`）。

**三层探针语义（第二批 CHK-252）**：① 可达性——收到任意 HTTP 状态码（含 401/404/5xx）即算进程和端口活着；② 就绪性——只有用户显式声明的探针（`lwa probe set`，或项目 declared 门槛）按期望状态通过才算业务就绪，失败判 FAILED；③ 能力证据——契约探针与能力覆盖只产生告警/备注，不构成失败条件。

**关于猜测探针**：Flask/Django/Express 不保证提供 `/health` 端点。`source="guessed"` 的探针 404 视为中性（猜测落空，不产生告警）；401/403 视为「端点存在但受保护」（记录备注，不算成功也不降级）；5xx 才告警。**第二批 CHK-252 起 `source="discovered"` 的探针同样降为可选证据**——静态路由扫描无法判断鉴权与返回语义（受保护的 `/health` 返回 401 不应回滚容器），mandatory 门槛只来自用户显式声明（`lwa probe set <ID> <路径>`，或用 `lwa probe auto <ID> off` 关闭自动探针）。**V0.7.9**：源码扫描只采纳可确认的 GET/HEAD 健康路径（`/health`、`/healthz`、`/ping`、`/ready` 等），忽略 POST 与注释文本；探针对 2xx/3xx（含 204）一律通过。无声明/发现探针时 `servesApi` 产生「API 无法实证」告警（验证降级），不再因 guessed `/health` 假红或假绿。`frontend/` 子目录的 npm 构建在 `current/<subdir>` 执行；`sourceSubdir` 不得越出 `current/`。

**关于降级**：top-1 候选 build/start 失败时，按 `fallback_policy` 策略处理（默认 `confirm` 需用户确认；`auto-equivalent` 在能力等价时可自动降级；`disabled` 不降级）。后端候选不会自动降级为静态/前端候选（能力守恒）。

### 端口池耗尽

```
PortError: 端口池 [18000, 19999] 已耗尽
```

* `lwa stats` 查看端口池占用。
* 多数情况是僵尸进程持有端口（异常退出未释放）。Linux：`ss -tlnp | grep 180`；
  （若在 Windows 宿主侧查端口）`netstat -ano | findstr 180`，`taskkill /PID <pid> /F`；正式运行请在 WSL2 内操作。
* 必要时扩大 `portPool` 范围（修改 `local-web.yml` 后重启管理页/daemon）。

## 管理页类问题

### 管理 token 丢失

token 存在工作区 `run/manager-token.json`。删除该文件后 `lwa manager on`（或 `lwa manager start`）会重新生成。
**重置 token 会使旧 token 失效**。完整 token 只出现在 CLI 终端输出，不会写入 `logs/`。

### 管理页打不开 / 401

* 确认端口未被占用：`lwa doctor` 的 port_pool 检查**排除** lwa 自用端口（`managerPort`、`staticGatewayPort`、registry 已分配 hostPort），只报外部冲突；管理页端口请单独用 `ss`/`lsof` 或 `lwa manager status` 核对。
* **本机** `http://127.0.0.1:17800/` 读请求（GET/HEAD/OPTIONS）免 token，任何写请求仍须带管理 token；**局域网/Tailscale** 访问须先授权管理面范围并启用内部 HTTPS，同时携带有效 Bearer token。
* **V0.7.0 / IMP-046**：token 默认每 168h 自动轮换，旧 token 立即失效。本机执行 `lwa manager token`（或 `--json`）取新 token；也可用 `managerTokenRotateHours` 调整周期。详见 [管理页 · Token 自动轮换](manager-page.md#token-自动轮换imp-046)。
* 确认 token 正确（复制时勿带前后空格）。
* 新工作区模板固定 `managerHost: 127.0.0.1`，不会默认绑定 `0.0.0.0`；旧模型若显式绑定 `0.0.0.0` 且无 token，启动会被 `validate_manager_binding` 拒绝。

### 管理页状态与 CLI 不一致

管理页每次 `GET /api/instances` 都会先观测回写状态，理论上始终一致。
若仍不一致，运行 `lwa status` 强制刷新，或 `lwa doctor <id>` 诊断该实例。

### `lwa manager off` 后提示「端口仍有健康响应」（BUG-456）

本工作区管理页已正常停止，但 `managerPort`（默认 17800）仍被**另一工作区**的管理页占用时，会输出黄色提示而非绿字「已停止」：

```
本工作区管理页未在运行，但端口 17800 仍有健康响应（可能是其他工作区的管理页）。
请到对应工作区执行 lwa manager off，或修改 local-web.yml 的 managerPort
```

这是正常保护——避免绿字「已停止」掩盖端口实际仍被占用。要到占用方工作区执行 `lwa manager off`，或改本工作区的 `managerPort`。

### 管理页操作返回 422 Unprocessable Content（BUG-457）

带请求体的 POST（如「从源更新」「从文件夹导入」）若缺少 `Content-Type: application/json`，浏览器会以 `text/plain` 提交，FastAPI 返回 422。**V0.7.2** 起前端 `apiFetch` 对带 body 的请求自动补 `Content-Type: application/json`，此问题已修复。

若仍遇到 422（多为手动 curl 或第三方调用）：

```bash
# 手动调用 API 时务必显式声明：
curl -X POST http://127.0.0.1:17800/api/instances/<id>/update-from-dir \
  -H "Authorization: Bearer <token>" \
  -H "Content-Type: application/json" \
  -d '{"restart": true, "keepData": true}'
```

### 浏览量数字对不上 / 「直连端口不算」？

管理页浏览量已不是「仅别名入口」：

* **只计 page**：静态资源、API、带 `__lwa_probe` 的探活不计（IMP-025）。
* **独立 IP**：详情含 `uniqueIpList`（含本机标记，IMP-026）。
* **有路径别名的容器**：走 Caddy `static-access.log`（IMP-027），不是 docker logs。
* **无别名静态 + Caddy**：经 Caddy 伺服的 **hostPort 直连**也会写入同一 access log，按端口归属（IMP-028）——**会计入**。
* **builtin** 或无别名容器：仍分别靠 `gateway.log` / docker logs（后者为近似）。
* **V0.6.11 归档补读回归（BUG-418）**：若升级后 hits 每次打开管理页都暴涨，是同一 `-size.log.gz` 归档被反复补读；代码已修。脏数据可删 `run/pageviews.db`（下次打开管理页按日志重计），或手工改聚合表后把对应 `ingest_cursor.last_ts` 置为已消费归档指纹。
* **多归档 / 冷启动漏计（BUG-419）**：多份 `-size.log.gz` 并存时须全部补读；`offset=0` 重置也会读齐未消费归档。清脏时四表一起看：`pageviews` / `pageview_detail` / `pageview_ip_stats`（弹窗 IP 次数）/ `pageview_ips`（按天去重，一般不用清）。删库重建前停 manager，并去掉 `pageviews.db-wal`/`-shm`，避免 WAL 盖回。
* **V0.6.13 轮转游标加固（BUG-431/432/433）**：多轮转按最旧可读归档切尾；旧版无 rotarch 元数据的游标升级时不会把历史 gzip 误当新轮转双计；解压失败的归档不会标成已消费（恢复可读后可补读）。

详见 [manager-page 浏览量](manager-page.md) 与 [known-limitations](known-limitations.md)。

## 访问类问题

### 管理页「端口」打开旧局域网地址

换 Wi-Fi / DHCP 续约后，本机 LAN IP 变了，但实例 `local-web.json` 里可能仍是旧 `lanUrl`：

* **即时可用**：管理页列表的「端口」链接（WSL NAT 下显示为「宿主」）按**当前** IP 读时合成（IMP-040），一般无需手动操作即可点开；WSL 下局域网设备打不开时见下节「WSL 里 lwa status / 管理页地址打不开」。
* **落盘自愈**：列表轮询会节流调用 `access refresh`；也可 `POST /api/access/refresh` 或 CLI `lwa access refresh`。
* **HTTPS 别名入口（V0.9.1）**：`gatewayTls: internal` 且 Caddy 已在线时，刷新会在 8443 或 9443 仍绑旧 IP / 只剩回环时重载主 Caddyfile（两个端口分开判断）。网关已关闭则不拉起；reload 失败再执行 `lwa gateway on`。
* **升级后**：`lwa update` 在重启 manager/daemon 之后固定 refresh（可选 `--no-review-access` 跳过轻量复核）。
* **诊断**：`lwa doctor --json` 含 `currentLanIp` / `driftedInstanceIds`；深度探活用 `lwa doctor --access` 或 `lwa access review`（与 update report 同源）。
* **`lanIpStrategy=manual`**：不会自动改写落盘；请确认 `manualLanIp` 仍正确。

### 透明代理开启后，LAN 地址如何选择

运行 `lwa access lan show` 查看当前策略和候选接口。自动模式优先选择有线，再选 Wi-Fi，同类按接口顺序。系统接口枚举不可用时，UDP 源地址只作为诊断线索。没有可信候选时，`lwa access refresh` 会跳过写盘。需要固定工作区地址时，用 `lwa access lan set <IP>`，恢复默认时用 `lwa access lan auto`。

### WSL 里 `lwa status` / 管理页地址打不开（手机/其他电脑超时）

这通常不是服务没起，而是 **NAT 下的 guest 地址只有 Windows 本机能打开**。WSL 软件包 2.x 和 3.x 都一样；Windows 10 没有 mirrored，Windows 11 也要实际启用才算。

* 看 `lwa status` 是否标明「仅 Windows 宿主可达」，以及 `lwa doctor` 的 `wsl_lan_exposure` / `--json` 里的 `wslNetwork`。
* `lanAddressStale=false` 只表示地址没漂，**不能**证明局域网已通。
* LWA **不会**自动改 portproxy 或防火墙。缺少转发时 doctor 会给出供管理员审阅的命令；有转发也只标「候选」，最终须用另一台设备打开 Windows 局域网 IP。独立设备验证后用 `lwa access record-observation <ID> --vantage lan-client --protocol <http或https> --evidence <content-match或page> --status <状态码> --url <实际访问的完整地址>` 记录；`lwa access review` 的本机探活不能升格为外部已验证。网络变了，或后来改了 HTTPS/端口/路径，旧记录会失效，但不会在重启或重建时被删掉。
* 管理页经 Windows 转发访问时仍须带 token；本机 `127.0.0.1` 仅读请求免 token，写请求仍须携带管理 token（WSL NAT 模式下回环读亦不免 token）。详见 [已知限制 · LAN 访问与防火墙](known-limitations.md#lan-访问与防火墙)。

记录外部验证时，请用 `--url` 填写实际访问的完整 HTTP(S) 地址。只有协议、主机、端口、
路径与当前候选入口一致、网络指纹未变且独立设备返回成功时，才能标为外部已验证。
省略 URL 可以保存证据，但不能升格；非法 URL 会被拒绝且不写入。
升级前已有的非法 URL 记录会保留并标为失效，不会阻断实例列表或详情。

### 别名入口白屏（页面空白 / 资源空 200 或 404）

经路径别名访问白屏（新模型须先为该实例授权私网范围；本机可用 `http://127.0.0.1:8080/<alias>/` 或 `https://127.0.0.1:8443/<alias>/` 自查）。旧模型端口直连 `http://<LAN-IP>:<hostPort>/` 正常而别名白屏时，明文入口 `http://<LAN-IP>:8080/<alias>/`；`gatewayTls: internal` 时改为 `https://<LAN-IP>:8443/<alias>/`（见下「如何开启 HTTPS」）。

* **根因 A — SPA 绝对路径（IMP-023 / IMP-055）**：Vite/Vue/React 等构建产物若用默认 `base: '/'`，HTML 里是 `/assets/app.js`（绝对）。别名 `/<alias>/` 是子路径，绝对路径会绕过别名打到入口根，常见结果是**空 200**、**404**，或被 SPA/回落页吃成 **200 + text/html** -> JS 无法执行 -> 白屏。同样地，前端 API 客户端若用绝对 `/api/v1`，也会打到入口根而非后端。
  * **设别名时拦截**：`lwa alias set` / 管理页设别名时，对 **shared-static 与 docker-compose** 实例均跑守卫；若检出绝对 `src`/`href`，会直接失败并提示改造步骤（探不到入口时不拦但提示「未验证入口 HTML」）。
  * **运行期复验（V0.8.17，issue #37/#38）**：活验证读取**别名实际服务**的 HTML（不是传入的入口 HTML），空探针集不再盖 `aliasLiveVerified` 印章；`lwa restart` / `lwa recover` 与**双向**网关切换（`gateway switch`）也会复跑守卫——切回 builtin 时记 `aliasGuardResult=skipped` 与本次时间，不再沿用切换前的 `passed`/旧时间。
  * 自查：`curl -i http://127.0.0.1:8080/<alias>/`，看 HTML 里 `src=` 是 `/assets/...`（绝对＝有问题）还是 `./assets/...`（相对＝正常）；再分别 `curl -i` 无前缀与带 `/<alias>` 前缀的资源 URL，对照状态码 / Content-Length / Content-Type。
  * **修复（方案 B - 显式、可配置的 base path）**：
    - Vite 构建：`vite build --base=/<alias>/`，同步重建静态产物后重新设置别名
    - **LWA 侧免回源码（DEV-132）**：Vite 实例在 `apps/<id>/local-web.json`
      顶层加 `"buildEnv": {"VITE_BASE": "/<alias>/"}`（重扫不清空）后
      `lwa rebuild <id>`；或临时改 `entry.build` 为
      `npm run build -- --base=/<alias>/`（不在保留清单，重扫会重置）。
      设别名被守卫拦下时，Vite 实例的错误提示会附带该路径
    - Vue Router：`createWebHistory(import.meta.env.BASE_URL)`
    - 前端 API 客户端：从 `import.meta.env.BASE_URL` 派生请求路径（如 `/<alias>/api/v1`）
    - `base: './'` 可消除绝对资源路径但**不推荐作为最终方案**（Router/API 仍需跟 `BASE_URL`）
    - 若无源码或无法重建（C 类），旧模型可继续用 hostPort 端口直达；新模型可改用受限网关为其分配的专用入口端口（仍受私网范围授权），不要将实例后端 hostPort 暴露到 LAN
  * `lwa access review --rebuild-if-needed` 可自动检出静态资源错位并重建命中实例（但 API 路径错位需应用侧改造，rebuild 无法自动修复）。

* **根因 B — 浏览器缓存了旧 HTML**：产物已重建为相对路径，但浏览器仍用重建前的旧 HTML（绝对路径 + 旧 hash）→ 同样白屏。重启 lwa / 网关无效（服务端已正确，问题在客户端缓存）。
  * 自查：访问日志 `logs/static-access.log` 中出现 `GET /assets/<旧hash>.js`、`size=0` 且 referer 为别名页，即为缓存旧 HTML。
  * 修复：浏览器**硬刷新**（macOS `Cmd+Shift+R` / Windows `Ctrl+F5`），或无痕窗口 / 清该源缓存。
* **统一排查**：`lwa access review` 对每个别名实例做入口 + 绝对路径子资源对照（空 200 / 404 / 错误 MIME）；绝对 API 路径对照（IMP-055 / IMP-070）只对 **container** 实例执行，直接指出哪些实例需要 rebuild 或 API 改造；`lwa gateway on` / `lwa gateway switch` 也会在交接后默认跑一次。瞬时连接失败（TIMEOUT / REFUSED）**不**算 IMP-023，避免误触发 `--rebuild-if-needed`。
* **采样边界（V0.9.3，issue #58）**：别名活验证采样覆盖入口 HTML **直接引用**的加载型资源——`script src`、stylesheet / modulepreload / preload 等 `link`、`img` 等媒体标签与 `srcset`（相对路径拼别名前缀参与探测；外部 / 协议相对引用跳过不占名额），上限 20 条；manifest 记录 `aliasProbeCoverage={checked, found, truncated, skippedExternal}`，通过/失败消息会说明边界。JS bundle 内部动态加载的资源不在采样范围。
* **纯 API 服务（V0.9.3，N5）**：契约 `servesUi=false` 的实例没有 HTML 入口——别名入口返回任意非 5xx 即视为别名可用，记 `passed(api-only)`，跳过 HTML 与资源探针；之前这类实例设别名后验证必然失败。

### 应用开发约定：客户端 IP 与转发头（issue #9）

应用经 lwa 暴露后，**能否看到真实客户端 IP 取决于访问路径**，写应用时请按以下约定处理：

* **经网关入口（Caddy 反代，例如 `http://<LAN-IP>:8080/<alias>/`、`https://<LAN-IP>:8443/<alias>/` 或授权的专用入口端口）**：Caddy `reverse_proxy` 默认注入 `X-Forwarded-For` / `X-Forwarded-Proto` / `X-Forwarded-Host`；lwa 别名片段额外显式注入 `X-Real-IP`（issue #9）。应用应优先读 `X-Forwarded-For`（取第一个值）或 `X-Real-IP` 判断来源（本机 / 局域网），不要直接用 socket 对端地址——那永远是 Caddy 回环 `127.0.0.1`。
* **直连 hostPort 端口（`http://<LAN-IP>:<hostPort>/`）**：仅旧模型/旧工作区可能出现该 LAN 直连路径，不经过 lwa 代理，流量经 Docker NAT 进容器，应用看到的对端 IP 是 **Docker 网桥地址**（默认 `172.17.0.0/16` 段内），且**没有任何代理头**。新模型实例后端固定只监听回环，LAN/Tailscale/公网访问均须经授权网关入口或专用入口，不要计划直连后端 hostPort。
* **builtin 网关**：是纯静态服务（`python -m http.server`），不做反代，不涉及转发头。

自查示例：`curl -s -H 'X-Debug: 1' http://127.0.0.1:8080/<alias>/` 并在应用侧打印请求头，确认 `X-Real-IP` 为调用方真实地址。

暂无 HMAC 共享密钥签名头（issue #9 的「更进一步」项）：这些转发头不防伪，可信边界仍以管理面的 loopback + token 为准，应用不要把 `X-Forwarded-For` / `X-Real-IP` 当作鉴权依据。

### 如何在 Caddy 与 builtin 之间切换网关后端

不要手改 YAML 再猜顺序，用原子命令（IMP-037）：

```bash
lwa gateway switch caddy                 # 升回 Caddy（需 PATH 中有合格版本）
lwa gateway switch builtin               # 降级 builtin（Caddy 坏掉时也可用）
lwa gateway switch builtin --dry-run     # 只看将影响的实例
```

- 切到 **builtin**：保留路径别名元数据（`routeHost`），但统一入口不可用；站点仍走各 hostPort。若当前开启了内部 HTTPS（`gatewayTls: internal`，V0.11.3+ 新装默认），切换会暂停内部 HTTPS（将 `gatewayTls` 置为 `off` 并在配置中暂存 `gatewayTlsSuspended: internal`），降级为仅本机回环的受限预览（不会留下 `staticGateway=builtin` 与 `gatewayTls=internal` 冲突配置）。若存在**运行中**但 manifest 损坏/无法加载的静态实例，切换会 fail-closed 拒绝执行（`GATEWAY_MANIFEST_UNLOADABLE`，BUG-516）——这些实例切过去无进程承接会静默下线，请先修复或删除。
- 切回 **caddy**：按 manifest 重建别名片段并 reload；若配置中存在此前切到 `builtin` 时暂存的 `gatewayTlsSuspended: internal`，切回时自动恢复 `gatewayTls: internal` 并清空该暂存字段（原本为 `off` 时保持不变，BUG-1648）。若 Caddy master 启动失败，会把切换前停掉的 builtin 静态服务尽力原样拉回（`http.server`，BUG-517/523），不留下站点下线。
- 切换事务全程持有跨进程锁 `run/gateway-switch.lock`（BUG-514）：CLI 与管理页并发切换时，后到者在锁上等待约 15s 后快速失败并提示稍后重试（`GATEWAY_SWITCH_LOCKED`），不会交错写 YAML/manifest。
- 失败会回滚（含 manifest 与 registry `static_sites` 行，BUG-515）；若回滚也失败，结果带 `degraded` + `repairHint`，**不会**假报成功。
- `--json` / `POST /api/gateway/switch` 返回中：`ok=true` 表示切换事务本身成功，但 **`ok` ≠ `fullyOk`**；`accessOk=false` 表示后端已切成功，但访问地址刷新或复核出错，或复核有 FAIL。只有 WARN（含 IMP-023 资源错位、IMP-055 API 路径错位）时 `accessOk` 与 `fullyOk` 仍为 `true`，要看复核明细。`fullyOk` 需切换成功未降级且复核无 FAIL。
- **主动停止的实例**（`desiredState=stopped`）在 access review 中标 `[SKIP]`，不会因回环 REFUSED 拖垮 switch/review 的 overall（BUG-301）。
- 管理页等价：`POST /api/gateway/switch`（body `{"backend":"caddy"|"builtin"}`）。

### 如何开启 HTTPS / 浏览器报证书不受信任

V0.9.0 起在 **Caddy** 网关下设置 `gatewayTls: internal`，新装默认别名走 `https://<LAN-IP>:17843/`、管理页走独立 origin `https://<LAN-IP>:17943/`（旧工作区迁移前保留 `8443`/`9443`，manager 本身仅回环）。builtin 网关无 TLS，配置会直接拒绝。完整步骤、根证书安装与真机验收见 [https.md](https.md)。

* 先 `lwa gateway on` 再 `lwa ca export`，按打印的 SHA-256 指纹把根证书装进客户端信任库——**不要**点穿浏览器告警。
* TLS 失败会显式报错，**不会**静默回退明文。`lwa doctor` 有 `gateway_tls` 检查。
* Let's Encrypt / 公网 ACME / 自定义域名证书不在范围内。

## 数据与清理

### `lwa remove` / 管理页删除后磁盘文件还在

**仅移除**（CLI 默认；管理页选「仅移除」/`purge=false`）只删 registry 索引并停服，**保留** `apps/<id>/` 全部文件（含 `data/`），便于误删恢复或重新导入。

**彻底删除**（CLI `--purge`；管理页选「彻底删除」/`purge=true`）会再删掉 `apps/<id>/`。若 `data/` 非空：

* CLI 需额外 `--force`；
* 管理页首次会收到 HTTP 409 / `data_nonempty`，须在对话框中再次勾选「强制删除非空 data/」后才会带 `force=true`（不会自动重试）。

两种路径都要二次确认项目 ID；取消任一步不会发请求。批量「删除冗余」仍只针对冗余实例，与单项目删除入口独立。

**删除后如何对账（IMP-041）**：

* `manager.log` / `lwa.log` 中按时间序 grep `remove stage=`，可见 `begin` → `stop` / `compose_down` / `alias_cleanup` → `registry_delete` → `done`；失败或跳过会标 `result=warn|skip|fail`。
* registry `events` 在实例行删除后仍保留 orphan 总览（`event_type=remove`）与阶段事件（`event_type=remove_stage`），message 含实例 ID。
* 管理页破坏性请求另有一行 `audit remove instance=… status=… code=…`（不含 token）。
* 若删除后路径别名入口仍 502：确认 `static-gateway/aliases/<id>.conf` 已删、主 Caddyfile 无悬空 import；新版本 remove 会自动清理，历史残留可手工删片段后 `lwa gateway on` / reload。

### 如何备份

* 关键数据：每个实例的 `apps/<id>/data/`（SQLite 等）。
* 元数据：`apps/<id>/local-web.json` 与 `registry/local-web.db`。
* 冷备份：`stop` 所有实例后直接打包整个工作区目录（确认无活动 SQLite WAL/写事务）。
* 升级与降级限制：升级到可见范围新模型（SQLite schema v8 → v9）前务必先备份；已迁移工作区不可直接回退给旧版本程序读取，如需降级须按快照整套恢复，详见本文末「[升级后还能降级到旧版吗？](#升级后还能降级到旧版吗)」与 [已知限制 · 升级路径](known-limitations.md#升级路径)。

### 如何做 LWA 工作区迁移（改名 / 搬目录）

准确说法是 **LWA 工作区迁移**：不要只做 `mv` 再 `lwa start`。自启单元、`pip editable`、Docker Mounts、manifest/registry 绝对路径、生成式 Caddyfile 都会绑旧路径。

- **优先 CLI**：`lwa workspace relocate <NEW> --dry-run` → 确认后执行；Skill `lwa-relocate-workspace` 只调 CLI。
- **中断恢复**：失败后 `lwa workspace relocate --resume`（读 journal；可显式传 NEW）；必要时 `--rollback`（同卷 rename 回旧路径并逆改写配置）。
- **dry-run**：只做预检与计划，不改磁盘（不建 pageviews.db、不以写模式开 registry）。
- **人工逃生舱 / 跨盘**：见 **[LWA 工作区迁移手册](workspace-rename.md)**（DOC-081）。
- **能力范围**：`lwa workspace relocate`（IMP-042）支持 **macOS / Linux / WSL 同卷**原子改名；跨盘/跨机不自动，请按 [工作区迁移手册](workspace-rename.md) 人工处理。
- 若迁前已 `docker compose down`：含 BUG-382 的版本用 `lwa start` 即可 `up -d`；旧版本可能需临时 `lwa rebuild`。
- **V0.6.12 起裸 mv 防复发**：`lwa doctor` 的 `workspace_path_consistency` 会报告陈旧派生路径、落在旧工作区的 Caddy 引用、SQLite data mount 漂移；`gateway on` 启动前按当前工作区落盘主配置；容器 start 遇挂载漂移会 fail-safe 救援，`down` 失败或两侧数据冲突时中止并要求人工确认。**V0.6.13** 起：容器状态查询失败禁止当作「无容器」继续 start；registry 不可读时一致性检查 SKIP。修复入口：`relocate --verify` / `rebuild` / `recover` / `gateway on`。

### 如何让前端产物在 `rebuild --sync` 前自动重新构建？

后端服务托管前端编译产物的同仓项目，可配置宿主预构建（issue #61 阶段二）：

```bash
lwa configure demo --host-build "cd frontend && npm run build"
lwa rebuild demo --sync
```

命令在同步后的 `apps/demo/current/` 源根执行，继承宿主 PATH，并注入工作区构建代理、
实例 `buildEnv`、别名跟随的 `VITE_BASE` / `BASE_URL` / `PUBLIC_URL` 与工作区包缓存；
超时取 `local-web.yml` 的 `hostBuildTimeout`，输出写入实例 `logs/build.log`。
`rebuild --sync`、`import --update`、管理 API 与 Agent 源码更新触发的重建会执行该命令。
配置或修改命令、更新源码后会留下待处理标记；手动 `lwa start <id>` 或 `lwa rebuild <id>`
（包括管理页重建）也会先消费此标记，再构建容器，因此停止状态及 `--no-restart` 更新同样可继续。
没有待处理标记的普通重建不执行宿主命令；`restart` 遇到标记会提示先 start/rebuild，
daemon 自愈不执行命令，也不部署缺少预构建的产物。失败或超时发生在停旧容器前，旧服务继续运行。
ZIP、folder、Git 均可通过同一更新入口重试相同内容，成功后清除标记并恢复去重。
`--pre-sync` 是同一能力的备用字段名，与 `--host-build` 互斥；`--clear-host-build` 清除两者及待处理标记。
命令仅在 docker-compose 容器实例上允许，且不允许换行/NUL。

Django 项目若使用根目录 `package.json` + `manage.py` + `collectstatic`，当契约完整时
镜像会自动构建、收集并在 Gunicorn 下托管静态资源（BUG-997；uv 项目的 collectstatic 经
`uv run` 进入项目 venv）；契约不全（pnpm/yarn、缺 npm 锁、`STATIC_ROOT` 不在所选 settings
导入链上、`wsgi.py` 多候选或缺失）会**整体跳过**构建与收集并在 Dockerfile 留注释，此时可用
上面的 `hostBuild` 显式构建。

### 如何配置构建环境并让 base 跟随别名？

使用 `lwa configure <id>` 查看配置；例如：

```bash
lwa configure demo --build-env VITE_BASE=/demo/ --build-env APP_MODE=preview
lwa configure demo --follow-alias-base
lwa rebuild demo
```

`--build-env` 可重复，整组替换原构建环境映射；`--clear-build-env` 清空映射。
`--follow-alias-base` 开启后，每次宿主前端构建会从当前已保存别名计算 `VITE_BASE`：
有别名为 `/别名/`，清除别名后为 `/`，且优先于手动 `buildEnv.VITE_BASE`；
`--no-follow-alias-base` 关闭跟随并恢复手动值。修改别名不会自动执行构建，需执行 `lwa rebuild`。
项目的 `vite.config` **必须读取 `process.env.VITE_BASE`**，注入环境变量本身不会改变 Vite 的 base。
首次别名因旧产物绝对路径被拒绝时，可先手动设置目标 `VITE_BASE` 并 rebuild，再设置别名、开启跟随；
若跟随**已经开启**，须先 `lwa configure <id> --no-follow-alias-base` 关闭跟随（此时手动 `VITE_BASE` 才不会被
当前别名覆盖），完成目标 base 构建与别名变更后再重新开启跟随——拒绝提示中的四步指引即按此顺序给出。

宿主前端构建把这些参数注入安装/构建命令环境；容器实例写入 Dockerfile `ARG`/`ENV`
与 Compose `build.args` 字面值（不写入 `docker/.env`，以免覆盖 `HOST_PORT` 等管理键）。
Python 容器若源码含 `frontend/`（或 `web/`、`client/`）的 `package.json`，且**契约完整**
（有 `build` 脚本并带 `package-lock.json` / `npm-shrinkwrap.json`），镜像会在 COPY 后执行
`npm ci && npm run build` 并尝试把 `dist` 复制到 `backend/static`；缺锁文件、用 pnpm/yarn
或无 `build` 脚本时**跳过自动构建**（Dockerfile 留注释说明），请用 `buildHooks` 显式构建
（自定义输出目录同理）。Python 容器开启跟随时同样遵循上面的四步迁移顺序（提示与宿主一致）。
仅注入 `VITE_BASE` 不会改写已编译产物。
`buildEnv` 值禁止 CR、LF、NUL，变量名须合法。
`buildEnv`、别名跟随开关和重复实例保留标记均会在 scan、更新、rebuild 的配置重建时保留。

## 网络可见范围常见问题

### 为什么新工作区从 LAN 打不开管理页？

新版默认仅本机回环（`management.scope=local`、`managerHost=127.0.0.1`）。先在本机使用 `lwa manager visibility set lan --network <cidr> --preview --json` 预览，再确认；远程管理需要可信内部 HTTPS 与证书。本机恢复始终使用 `http://127.0.0.1:<managerPort>/`。

### 为什么没有 public 选项？

管理面与应用默认值都只允许私有范围；公网必须激活工作区出口后逐实例显式选择 `direct` 或 `loopback`，先预览再确认，且不检测上层代理。

### 为什么 builtin 下没有公网/别名/HTTPS？

`builtin` 只是受限的本机回环静态预览后端；安装并启用 Caddy 后可使用工作区专用路由与内部 HTTPS。

### 回环模式的地址能发给别人吗？

不能。`loopback` 只在明确回环地址监听，供自有代理/隧道回源，页面会标注“不是互联网链接”；代理离线不会自动转为直接对外。

### 我改了配置，为什么外部还打不开？

LWA 只报告自身配置、路由与监听能确认的状态，不探测上层代理/外部网络，也不宣告公网必达；请按 `lwa doctor` 的提示排查自身网关，再由运维核对代理/DNS/防火墙/隧道。

### 如何回滚旧工作区迁移？

先用 `lwa workspace visibility-migrate-preview --json` 查看状态；恢复用 `lwa workspace visibility-migrate-restore --confirm-old-ports-reopen`，它按一致快照恢复且不自动启动旧服务，并会重新打开旧端口，须确认外部访问策略。

### 升级后还能降级到旧版吗？

不能直接降级。新模型把 registry 从 schema v8 升到 v9，旧版程序读不了新库；必须先停服务并整套恢复升级前备份（`local-web.yml`、`registry/`、`apps/<id>/data/`、`run/`），只回退代码会损坏工作区。迁移工具也不会托管或自动清理外部代理配置。

### 撤回后为什么还显示「已撤回，待释放保留」？

这是 `retracted_reserved`：公网路由已撤，但旧端口/别名仍在保留记录中，防止被其他实例复用。确认旧监听关闭、无活跃连接、后端不再暴露且外部映射已解除后，用 `lwa access release-reservation`（别名用 `--alias`，可配 `--family ipv4|ipv6`）显式释放；证据不全时保持保留。

### 本机管理页为什么写操作要 token？

本机读（GET/HEAD/OPTIONS）仍免 token，但回环写请求若只凭可伪造的 `Origin`/`Sec-Fetch-Site` 就能放行，本机进程可绕过 Agent 凭据隔离调用管理写接口。现在所有管理写请求都必须带当前 token（`lwa manager token`），管理页首次写入会提示输入。
