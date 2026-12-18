# 命令参考

本文集中说明 `lwa` 的常用命令与配置入口。首次使用请先读 [README](../README.md#中文文档)。

命令示例中的 `<ID>` 是导入结果中的实例 ID，尖括号表示需要替换的参数。执行 `lwa <命令> --help` 查看全部选项；全局 `-v` 打开 DEBUG 日志。

## 工作区与安装

| 命令 | 用途 |
| --- | --- |
| `lwa setup` | 检测宿主工具，无需已有工作区；缺失依赖时给出安装指引（Python 低于 3.13 时按发行版给出）。缺 Docker 时交互环境会询问是否执行内置安装脚本；非交互环境用 `--install-docker` 强制执行、`--no-install-docker` 跳过询问 |
| `lwa setup --script [--full]` | 打印内置安装脚本路径（默认只列 Docker Engine + Compose，加 `--full` 另列 Caddy），并附当前平台的参考安装脚本（注释为主，Linux 的 Python 段按发行版分流）；只输出不执行，需人工审阅 |
| `lwa init --workspace <目录>` | 创建工作区、配置与 registry；默认目录为当前目录 |
| `lwa init --workspace <目录> --full --yes` | 初始化后安装 Docker/Caddy，并验收运行能力 |
| `lwa setup --full --yes` | 在已有工作区执行完整装配与能力验收 |
| `lwa setup --full --resume` | 权限或会话刷新后继续验收 |
| `lwa --workspace <目录> <命令>` | 从任意目录操作指定的已有工作区 |
| `lwa workspace use <目录>` / `lwa workspace use --clear` | 记住或清除默认工作区 |
| `lwa workspace relocate <新目录> --dry-run` | 预检同卷工作区迁移；正式迁移与恢复见[迁移手册](workspace-rename.md) |
| `lwa update` | 更新 LWA 自身：默认先把源码仓库安全快进（要求 tracked 文件干净、未领先或未分叉、未 detached；浅克隆须能证明快进关系），再刷新运行环境并重启自有服务；`--no-pull` 跳过源码快进，仅用本地代码刷新 |
| `lwa update --check [--repo <源码根>] [--json]` | 只探测远端版本，不改工作树与运行环境，不需要已初始化工作区；退出码 0 探测完成 / 1 本地仓库或参数不合法 / 2 远端不可达；与 `--dry-run` 互斥 |
| `lwa update --dry-run` | 零写入预览更新计划（不联网、不取锁） |
| `lwa version` | 显示版本 |

工作区定位顺序：显式 `--workspace` → 当前目录向上查找 `local-web.yml` → `LWA_WORKSPACE` → `lwa workspace use` 保存的目录。

`--full` 以运行能力验收为完成条件。若提示 `sessionRefreshRequired`，按提示重登或刷新组权限后再执行 `--resume`。详见[装配与运维](operations-playbook.md)。

## 导入与更新

| 命令 | 用途 |
| --- | --- |
| `lwa import <zip> --name <名称>` | 从 zip 创建实例 |
| `lwa import --from-dir <目录>` | 复制本机文件夹到工作区，不在原始目录内运行 |
| `lwa import --from-git <URL> --ref <分支、标签或完整 commit SHA> --subdir <子目录>` | 从 GitHub 导入；`--ref` 与 `--subdir` 可省略，仅支持 github.com |
| `lwa import <zip> --update <ID>` | 原地更新 zip 源，保留实例 ID、端口、别名及数据目录 |
| `lwa import --from-dir <目录> --update <ID>` | 从文件夹更新；也可把 zip/GitHub 源实例切换为文件夹源 |
| `lwa import --from-git <URL> --update <ID>` | 从 GitHub 更新；也可切换既有实例的源类型。按完整 commit SHA 钉版的实例不探测远端、始终报无变更 |
| `lwa import --from-git <URL> --update <ID> --ref <新ref> --allow-source-change` | 更换已有 git 实例的分支 / 标签 / commit 或 `--subdir`，保留原实例 |
| `lwa import --from-dir <新目录> --update <ID> --allow-source-change` | 更换已关联的文件夹路径，保留原实例 |
| `lwa import <zip> --update <ID> --dry-run` | 预览更新；全新导入不支持 `--dry-run` |
| `lwa import <zip> --name <名称> --path-alias <别名>` | 导入时登记路径别名（需 Caddy；不能与 `--update` 同用） |
| `lwa import … --update <ID> --no-restart` | 更新后不自动 restart（维护窗口用；默认原实例在运行则 restart）；新包的 kind 或 runtime 与原实例不同时须加 `--force-kind-change` |
| `lwa scan <ID>` | 重新识别指定实例；省略 ID 时扫描待识别实例 |

更新默认保留 `data/`。使用 `--no-keep-data` 会清空 `data/`，使用前应备份并查看帮助。未识别或未确认的项目保持 `pending`，不会被当作静态站强行启动。支持的项目布局见[已知限制](known-limitations.md)。

## 实例运行、版本与清理

| 命令 | 用途 |
| --- | --- |
| `lwa list` / `lwa status [ID]` | 查看实例列表、状态与端口；status 额外显示已配置的别名地址 |
| `lwa start <ID>` / `lwa stop <ID>` / `lwa restart <ID>` | 启动、停止、重启。`start` 在首选部署失败且有等价候选时默认交互确认：`--auto-fallback` 或 `--yes` 自动降级，`--no-fallback` 直接失败；非交互终端须显式给其一，否则退出码 1 |
| `lwa recover <ID>` | 尝试恢复实例，必要时先拉起网关 |
| `lwa env record <ID> [--force]` | 为 V0.9.14 及更早部署的旧容器实例补记 last-good 业务环境：比对运行容器环境与 `docker/.env.local`，逐键一致才记录；不一致只列键名，核对后用 `--force` 显式确认（issue #154，见[工作区文档](runtime-workspace.md)） |
| `lwa rebuild <ID>` | 通过构建队列强制重建当前工作区中的项目副本；若有待处理的宿主预构建，先执行它再构建容器 |
| `lwa rebuild <ID> --sync` | 先同步关联文件夹或 GitHub 源，再重建；容器实例若配置了 `hostBuild` / `preSync`，会在构建镜像前于 `current/` 执行一次宿主预构建 |
| `lwa rebuild <ID> --sync --ignore-alias-guard` | 确认风险后，同时跳过源码同步前与重建后的别名守卫；folder/Git 同步均记录绕过审计。默认不跳过 |
| `lwa rebuild <ID> --force` | 确认继续执行会删除前端产物目录的旧 `buildHooks`（默认拒绝，见 issue #141） |
| `lwa cancel-build <ID>` | 取消排队或进行中的构建，不删除缓存、镜像与数据 |
| `lwa versions <ID>` | 查看留档的容器镜像版本 |
| `lwa rollback <ID> [--to BUILD_ID]` | 回到上一可用容器版本，或指定留档版本 |
| `lwa remove <ID>` | 移除实例登记；`--purge` 同时清理磁盘文件，非空数据目录需要加 `--force` |
| `lwa remove --redundant [--purge]` | 清理冗余实例；默认跳过运行中、过渡态或带独立配置的实例 |

容器回滚还原镜像与生成配置，**不回滚数据库**。构建钩子或启动前命令包含迁移操作时，需要 `--yes` 确认。冗余清理的 `--allow-config-loss` 允许损失独立配置，但不会绕过运行中与过渡态保护。

## 实例配置

`lwa configure <ID>` 显示当前配置。构建参数改动后执行 `lwa rebuild <ID>`；额外挂载改动后执行 `lwa restart <ID>`。

| 选项 | 用途 |
| --- | --- |
| `--build-env KEY=VALUE` / `--clear-build-env` | 设置或清空构建环境变量；同时用于宿主前端命令和容器构建 |
| `--follow-alias-base` / `--no-follow-alias-base` | 让构建时的 `VITE_BASE` 跟随当前别名；项目需主动读取这个变量 |
| `--system-deps 包名` / `--clear-system-deps` | 设置容器系统依赖；Python 使用 apt，Node 使用 apk，均在项目依赖安装之前执行 |
| `--build-hook 命令` / `--clear-build-hooks` | 设置依赖安装后的构建钩子；安装原生编译工具优先用 `--system-deps` |
| `--host-build 命令` / `--pre-sync 命令` / `--clear-host-build` | 设置容器实例的宿主预构建命令（两个名字互斥）；更新触发的重建会执行；配置变化产生待处理标记，手动 start/rebuild 也可继续执行，清空配置会清除标记。命令在容器构建前于 `apps/<id>/current/` 执行。`--pre-sync` 是 issue #61 的同义名 |
| `--extra-volume SRC:DST[:ro]` / `--clear-extra-volumes` | 设置额外 bind 挂载，源与容器目标均使用绝对路径，并经过安全审计 |
| `--acknowledge-redundancy` / `--no-acknowledge-redundancy` | 标记或撤销有意保留的重复实例 |
| `--kind <类型> --runtime <运行时>` | 确认 pending 实例形态；两项须一起使用，不能与其他配置项组合 |

`--build-env`、`--system-deps`、`--build-hook`、`--extra-volume` 都是**整组替换**（`--host-build` / `--pre-sync` 设置单个命令，二者互斥），可在一次命令中重复选项来传入完整列表。确认形态时，类型取 `node`、`python` 或 `static`，运行时取 `docker-compose` 或 `shared-static`；确认后仍需核对实际启动入口。

工作区级端口池、镜像源、并发数等在 `local-web.yml` 配置。应用的 `buildHooks`、`preStart` 与持久化目录说明见[工作区文档](runtime-workspace.md)和[运维手册](operations-playbook.md)。

## 访问、网关与探针

| 命令 | 用途 |
| --- | --- |
| `lwa alias set <ID> <别名>` / `lwa alias clear <ID>` | 设置或清除路径别名；设置需要 Caddy，并经过路径兼容性检查 |
| `lwa access lan show` | 查看当前工作区的 LAN 策略、选中地址、候选接口与降级原因 |
| `lwa access lan set <IP>` / `lwa access lan auto` | 固定工作区 LAN IP 或恢复自动选址，并刷新实例入口 |
| `lwa access refresh` | 换网或 IP 变化后刷新访问地址。没有可信地址时保留现有入口并报告原因 |
| `lwa access review [--json] [--rebuild-if-needed]` | 复核实际访问入口、资源与 API 路径；API 路径对照只对 container 实例执行，不确定项与默认兜底只给 ℹ 提示、不升 WARN |
| `lwa access record-observation <ID> --vantage <lan-client/windows-host/guest> --protocol <http/https> --evidence <证据> [--status N] [--url URL]` | 记录一次来自独立设备的外部观测（LWA 不自行跨设备探测）；成功观测仅在协议/端口/路径与当前入口一致且网络指纹未变时升格为已验证 |
| `lwa access release-reservation --port <PORT> --listen-host <HOST> --confirm --confirmed-by <人> --reason <原因> --active-connections 0 --backend-clear --external-mapping confirmed_removed` | 释放旧监听/路由已核实清除的端口/别名保留；缺少确认或任一核实证据时拒绝执行 |
| `lwa access recover-blocked --confirm --confirmed-by <人> --reason <原因>` | 当路由网关状态为 `block_reuse` 时执行受保护恢复：核对当前运行配置后，只重放“当前仍授权且上次已应用”的路由交集 |
| `lwa gateway on [--rebuild-if-needed]` / `lwa gateway off` / `lwa gateway status` | 管理工作区的 Caddy 网关；`on` 交接后默认跑一次 access review，加 `--rebuild-if-needed` 对检出 IMP-023 资源错位的实例自动 rebuild |
| `lwa gateway switch <caddy或builtin> [--dry-run] [--json] [--no-review]` | 预检或切换静态网关后端，失败回滚；切换成功后默认做一次 access refresh 与 review（`--no-review` 跳过）。切换失败、回滚未完全成功或访问复核出错/有 FAIL 时退出码 1 |
| `lwa probe show <ID>` | 查看继承、覆盖及最终生效的探针 |
| `lwa probe set <ID> <路径> [--expected-status N]` | 增加必选就绪探针 |
| `lwa probe reset <ID>` / `lwa probe auto <ID> <on或off>` | 清空探针覆盖，或切换自动契约探针 |
| `lwa ca export [--out PATH]` | 导出内部 CA 根证书、指纹及客户端信任指引 |

默认 HTTP 别名入口为 `:8080`。内部 CA 的 HTTPS 配置、端口与客户端信任步骤见 [HTTPS 指南](https.md)。Caddy admin 端口只用于本机管理，不应开放到局域网。

## 管理页、自动导入与自启

| 命令 | 用途 |
| --- | --- |
| `lwa manager on` / `off` / `status` / `logs` | 启停、查看管理页服务与日志；`start` 为前台运行 |
| `lwa manager token [--json]` | 查看当前 token 及轮换时间 |
| `lwa daemon on` / `off` / `status` | 控制 inbox 监听与实例自愈 |
| `lwa services restart [--no-reconcile]` | 协调重启后台服务加载当前代码，保留自启配置，不拉取源码或重装包 |
| `lwa autostart install [--with-caddy] [--no-enable] [--linger]` | 安装 systemd / launchd 单元 |
| `lwa autostart enable` / `disable` / `status` | 管理自启；enable/disable 可加 `--service manager`、`daemon` 或 `gateway` 限定单个服务 |
| `lwa autostart check [--json]` / `lwa autostart repair [--with-caddy]` | 检查或修复自启配置 |
| `lwa autostart uninstall [--purge-linger]` / `lwa autostart doctor-hints` | 卸载自启或查看诊断提示 |

默认管理页为 `http://127.0.0.1:17800/`，LAN 访问需要 token；默认每 168 小时轮换。daemon 监听工作区 `inbox/`，导入 zip 并启动符合自动启动条件的轻量实例。详见[管理页](manager-page.md)、[工作区](runtime-workspace.md)和[自启指南](autostart.md)。

## 诊断与统计

| 命令 | 用途 |
| --- | --- |
| `lwa logs <ID> [-c 分类] [-n 行数] [--timeline]` | 查看 build/run/gateway/import/scan 日志或操作时间线 |
| `lwa doctor [ID] [--json] [--profile full] [--access]` | 检查环境、实例、服务与访问；未初始化时可用 `--json` 获取平台诊断 |
| `lwa capabilities [--json]` | 查看工作区运行能力 |
| `lwa stats [ID]` / `lwa pageviews [ID] [-n 条数]` | 查看资源占用或浏览量 |
| `lwa migrate-user <ID> [--root]` | 显式迁移旧容器的运行身份：默认先过属主与数据目录写权限预检，通过才改为非 root；`--root` 是反向操作，显式选择 root 兼容并跳过预检。rebuild 后生效 |
| `lwa registry check [--json]` / `lwa registry repair [-y]` | 只读检查 registry 孤儿行，或确认后修复 |

症状、日志位置与处理步骤见 [FAQ](faq.md)。

## 本机 Agent 与 MCP

| 命令 | 用途 |
| --- | --- |
| `lwa agent connection-info --workspace <绝对路径> [--json]` | 输出接入地址、工作区标识及配置自检，不输出 token |
| `lwa mcp --workspace <绝对路径>` | 启动 stdio MCP 适配器；需要安装 `[mcp]` 可选依赖 |

在仓库根目录执行 `python -m pip install -e '.[mcp]'` 安装 MCP 依赖。Agent 通道只允许本机回环且要求有效 token，部署流程、鉴权和源目录授权见 [Agent 指南](agent-guide.md)。

## 网络可见范围命令（正式契约）

所有写命令支持 `--preview` 查看影响与确认摘要；实际写入需携带预览返回的 `--preview-digest <digest>`，缩减/切换/发布/停用等高风险操作还需 `--confirm`。非交互缺少摘要或确认时返回非零退出码且不写入。`--json` 输出 `{"ok": true, ...}` 或 `{"ok": false, "error": {"code": "...", "message": "..."}}`。

### 初始化与导入

```bash
lwa init -w <dir> --management-scope local|lan|tailscale [--management-network 192.168.1.0/24 --management-network 10.0.0.5/32]
lwa init -w <dir> --application-default lan --application-default tailscale
lwa import app.zip --visibility local|lan|tailscale|lan+tailscale
```

- 管理面禁止 `public`；`--management-network` 可重复且仅 `scope=lan` 可用；非法参数在创建目录/配置前以退出码 2 拒绝。
- `--application-default` 仅接受 `lan`/`tailscale`，不追溯已有实例。
- `lwa import --visibility public` 在导入开始前以退出码 2 拒绝；导入后需逐实例发布。`--visibility` 不可与 `--update` 同用。

### 管理面可见范围

```bash
lwa manager visibility show --json
lwa manager visibility set lan --network 192.168.1.0/24 --preview --json
lwa manager visibility set lan --network 192.168.1.0/24 --preview-digest <digest> --confirm --json
```

- `set` 接受 `local` / `lan` / `tailscale`（拒绝 `public`）；`--session-source` / `--session-kind` 可声明当前会话来源以评估失联风险。
- 输出包含 `localRecoveryUrl` 与本机恢复提示；变更不会关闭回环管理。
- 新模型 `scope=local` 时 `lwa manager on/status` 只显示本机地址与切换提示，不再伪造 LAN 入口；`builtin` 后端不能与应用远程管理范围同时启用。
- `lwa manager visibility default [lan|tailscale|local] --preview [--json]` / `--preview-digest <digest>` 管理新应用默认私有范围（禁止 public，不追溯已有实例）。

### 实例、出口与状态

```bash
lwa access show [instance_id] [--json]       # 只读快照/实例状态
lwa access status --json                     # 工作区只读快照
lwa access outlet --json                     # 查询出口开关
lwa access outlet --enable --preview --json
lwa access outlet --enable --preview-digest <digest> --json
lwa access outlet --disable --preview --json
lwa access outlet --disable --preview-digest <digest> --confirm --json
lwa access set demo local|lan|tailscale|lan+tailscale --preview --json
lwa access set demo --private lan --private tailscale --preview --json
lwa access set demo --private lan --lan-network 192.168.1.0/24 --preview --json
lwa access set demo --private lan --preview-digest <digest> --json
lwa access set demo public --mode loopback --listen-host 127.0.0.1 --listen-port 41000 --preview --json
lwa access set demo --mode loopback --listen-host 127.0.0.1 --listen-port 41000 --private lan   --preview-digest <digest> --confirm --json
lwa access revoke demo --preview --json
lwa access revoke demo --preview-digest <digest> --confirm --json
lwa access release-reservation --port 41000 --listen-host 127.0.0.1 --confirm --confirmed-by ops --reason "已核实清理" --active-connections 0 --backend-clear --external-mapping confirmed_removed --json
lwa access recover-blocked --confirm --confirmed-by ops --reason "人工核对运行配置后恢复" --json
```

- 公网发布必须显式 `--mode direct|loopback` 并提供 `--listen-host` / `--listen-port`（可选 `--family ipv4|ipv6`）；缺少方式或方式改变/扩大范围需重新预览并确认，旧预览摘要不可复用。
- `--lan-network <CIDR>` 可重复，用于设置当前实例的 LAN 授权网段覆盖；省略时保留已有覆盖，公网撤回与普通私网变更不会误删该配置。网段变更同样纳入预览摘要。
- `loopback` 只在明确回环地址监听供自有代理/隧道回源，不是互联网链接；`direct` 按明确非回环地址监听，实际协议为 `http`，不宣称公网必达或可信证书。
- `revoke` 仅撤回公网授权并保留 LAN/Tailscale 私网与其他实例；切换 `local` 会撤销全部远程入口但保留本机回环。
- 操作可带 `--operation-id` 幂等重放；同一 ID 参数不同返回冲突，不重复发布。
- 现有 `lwa access lan set` / `refresh` / `review` / `record-observation` 保持原有职责：选址、刷新与复核不会擅自修改授权或公开实例。

### 旧工作区迁移

```bash
lwa workspace visibility-migrate-preview --json
lwa workspace visibility-migrate-apply --preview-digest <digest> --backup-confirmed --json
lwa workspace visibility-migrate-restore --confirm-old-ports-reopen --json
```

- 预览严格只读，核对配置、registry、manifest 与生成文件指纹；存在活动 WAL 或未完成恢复标记时给出阻断项。
- 整体切换不会自动创建公网授权；新应用默认仅私有。失败后进入恢复流程，恢复需确认重开旧端口且不自动启动旧服务。
