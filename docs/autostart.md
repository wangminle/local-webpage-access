# 开机自启（IMP-030）

让 `daemon`、`manager`（以及可选的 Caddy `gateway`）在开机/登录后自动可用，并由
**服务管理器直接监管前台进程**——崩溃即拉起（修复 BUG-138：旧方案把
`lwa daemon/manager on` 这种"快速返回的 detached 启动器"当作 `ExecStart`，监管的是
秒退的 CLI 而非真实 watcher/uvicorn）。

## 统一命令：`lwa autostart`

```bash
lwa autostart install [--with-caddy/--no-with-caddy] [--no-enable] [--linger/--no-linger]
lwa autostart enable | disable [--service manager|daemon|gateway]   # 加载/卸载单元
lwa autostart status [--json]                                   # 单元 + 前台进程 + 运行模式
lwa autostart check [--json]                                    # 完备性深检
lwa autostart repair [--with-caddy/--no-with-caddy]             # 重写路径/迁移旧单元/重新启用
lwa autostart uninstall [--purge-linger]                        # 停服务 + 删单元
lwa autostart doctor-hints                                      # 人工待办（Docker Desktop/WSL）
```

**`--service`（BUG-647）**：`enable` / `disable` 不带参数时作用于**全部已安装**
单元；带 `--service` 时只操作指定服务，保留其他服务的原启用状态。适用于
`lwa manager off` 等单服务操作后的恢复——off 会停用该服务的自启单元，
恢复时请用 `lwa autostart enable --service manager`，避免全局 enable 顺带
启用原本停用的其他服务。

**IMP-061 缺省值（V0.8.0 起，缺省安全、显式退出）**：

- `--with-caddy` 缺省（三态）：`staticGateway=caddy` 时 gateway 单元**默认纳入**；
  `--no-with-caddy` 显式排除；旧命令 `--with-caddy` 行为不变；
- `--linger` 缺省（三态）：Linux/WSL **默认尝试** `enable-linger`，失败仅 WARN 不失败；
  `--no-linger` 显式跳过；旧命令 `--linger` 行为不变；
- `lwa init` / `lwa setup` 收尾在 **Linux + systemd** 环境：交互 TTY 询问是否安装自启
  （`[y/N]`）；非 TTY（管道/CI/Agent）零阻塞，仅打印建议命令；
- `lwa status` 与 `lwa autostart status`（含 `--json` 的 `services[].mode`）标注每个
  服务的运行模式：「systemd 监管 / launchd 监管」或「裸进程（重启后不自动恢复）」；
  `lwa doctor` 的 `restart_resilience` 检查（IMP-060）会因裸进程模式给出 WARN。

`install` 生成的单元用**前台入口**：

```
python -m local_webpage_access.<daemon|manager_service|gateway_service> --workspace <工作区根>
```

并固化 `sys.executable`、工作区绝对路径、`PATH`（含 Homebrew，修复 BUG-139：caddy
不在 launchd/systemd 默认 PATH 中）。**真正启用时**（默认 `install` 或随后
`enable`）会把 `daemon` 置 `enabled=true`，前台 watcher 才会在监管下运行；
`install --no-enable` **只生成单元**，不改 `daemon.json` 运行意图。

> `lwa setup --autostart` 仍可用，但已**委托**给 `lwa autostart install`（行为一致，
> 推荐直接用新命令）。

## 平台支持

| 平台 | 后端 | 级别 | 说明 |
| --- | --- | --- | --- |
| macOS | launchd LaunchAgent | 用户登录触发 | `RunAtLoad` + `KeepAlive`（前台进程）；非无人值守系统服务 |
| Linux（Ubuntu 22.04/24.04/26.04 LTS · Debian 12/13 · Fedora 43/44） | systemd user unit | 用户服务 | `Type=simple` + `Restart=on-failure`；建议 `enable-linger` 登出保活 |
| WSL 2.1.5+ | systemd user unit | 用户服务 | 同 Linux；发行版不随 Windows 开机自启，需 Windows 登录任务唤醒 |
| Windows 原生 | — | **不支持** | 仅作 WSL2 宿主；勿在原生进程安装或配置任务计划跑 lwa |

## macOS（launchd）

```bash
cd <工作区根>
lwa autostart install            # daemon + manager（managerEnabled 时）
lwa autostart install --with-caddy   # 额外监管 gateway（仅 staticGateway=caddy）
```

生成物 `~/Library/LaunchAgents/`：

- `com.fenix.lwa.daemon.plist`
- `com.fenix.lwa.manager.plist`（`managerEnabled=true` 时）
- `com.fenix.lwa.gateway.plist`（`--with-caddy` 且 `staticGateway=caddy` 时）

plist 要点：`RunAtLoad=true`、`KeepAlive={SuccessfulExit:false}`（前台进程异常退出即
拉起）、`EnvironmentVariables.PATH` 含 `/opt/homebrew/bin` 等。`lwa autostart install`
默认即 `bootstrap` 加载单元；也可手动：

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.fenix.lwa.daemon.plist
launchctl bootout      gui/$(id -u)/com.fenix.lwa.daemon
```

**Docker Desktop 也要登录自启（issue #29）**：launchd `RunAtLoad` 在登录后立即拉起
daemon/manager/gateway，而 Docker Desktop 是用户态 GUI 进程、就绪更慢
（`/var/run/docker.sock` 尚未存在）。建议开启 Docker Desktop「Start Docker Desktop
when you sign in」（或 系统设置 → 通用 → 登录项），缩小 Docker 未就绪窗口。即便
开启自启，Docker 就绪仍需 1–2 分钟；此期间 daemon/manager 的能力探针会自动改走
10s→20s→40s 短退避快探（封顶 60s），Full Profile 假红窗口通常 1 分钟内收敛，
无需手动执行 `lwa setup --full --resume`。

## Linux / WSL（systemd user）

```bash
cd <工作区根>
# caddy 在用时一条命令装齐（gateway 默认纳入 + linger 默认尝试，IMP-061）：
lwa autostart install --with-caddy --linger
# 等价缺省写法（staticGateway=caddy 时）：
lwa autostart install
# linger 失败时手动补：
sudo loginctl enable-linger $USER   # 登出后 user 服务仍保活（强烈建议）
```

单元 `~/.config/systemd/user/lwa-daemon.service`、`lwa-manager.service`、
`lwa-gateway.service`：`Type=simple`、`Restart=on-failure`、`RestartSec=5`、
`After=network-online.target`（manager 额外 `After=lwa-daemon.service`）。WSL 需
`/etc/wsl.conf` 启用 `[boot] systemd=true`，否则 `lwa autostart` 报 systemd 不可用。

> Python 必须用固定 venv（≥3.13），`install` 固化的是 `sys.executable`。Ubuntu 22.04/24.04 与
> Debian 12 自带的 python3 低于门槛（3.10 / 3.12 / 3.11），仓库里也装不到 `python3.13`——
> `check` 会报 fail。按[运维手册「Python 引导」](operations-playbook.md#python-引导imp-068先于下面所有档位)
> 用 uv 建独立的 3.13 venv（`uv venv --seed --python 3.13 .venv`），在其中 `.venv/bin/python -m pip install -e .` 后，
> 用该解释器重跑 `lwa autostart repair`。Deadsnakes 等第三方源属于额外信任边界，不作推荐。

### WSL 的 Windows 侧

WSL 发行版不会随 Windows 开机自动启动；**systemd 用户服务也不会让发行版在无人唤醒时永久存活**（微软明确的行为）。`lwa autostart install` 在 WSL 下会打印一段
Windows 登录任务用的 PowerShell 脚本（也可用 `doctor-hints` 查看），核心是唤醒发行版：

```powershell
# 唤醒发行版并长驻保活：sleep infinity 维持生命周期，systemd 拉起 lwa-*.service
wsl.exe -d <Distro> -- bash -c 'sleep infinity'
```

把它注册到 Windows 任务计划程序（触发器「登录时」）。登录后确认：

```bash
systemctl --user status lwa-daemon lwa-manager lwa-gateway   # 按安装组合
lwa autostart check
test -f run/capability-gateway.json   # Full + --with-caddy 时建议存在
```

宿主内存 / 防火墙 / 工作区路径等运行前项见 [已知限制 · WSL2 宿主准备](known-limitations.md#wsl2-宿主准备运行前)。

### WSL 网络（可选 mirrored）

默认多为 **NAT**：发行版有独立 IP，该地址通常**只有 Windows 宿主能打开**，不是给手机/其他电脑用的局域网地址。换网、休眠或 WSL 重启后 guest IP 还可能变。先看 `lwa status` / `lwa doctor` 的地址范围与 `wsl_lan_exposure`，不要把 guest `172.x` 分享到局域网。需要局域网访问时，在 Windows 上自行配置转发或改 mirrored（LWA 不会代改）。guest IP 变化后执行：

```bash
lwa access refresh
lwa access review
```

若宿主为 **Windows 11 22H2+**，可评估 **mirrored** 网络（可选，非人人必开）：

```ini
# %UserProfile%\.wslconfig
[wsl2]
networkingMode=mirrored
dnsTunneling=true
autoProxy=true
```

改完执行 `wsl --shutdown`。常见收益：VPN / localhost 互通更顺、LAN 侧与 Windows 地址模型更接近，可减少反复 `access refresh` 的频率。官方说明见 [WSL 网络](https://learn.microsoft.com/windows/wsl/networking)。

注意：

* **Mirrored 入站走 Hyper-V firewall**（Windows 11 22H2+ / WSL 2.0.9+），须对实际业务口逐端口 `New-NetFirewallHyperVRule`（示例与验收分层见 [已知限制 · LAN 访问与防火墙](known-limitations.md#lan-访问与防火墙)）；**不要**只配普通 Windows 防火墙规则就以为 LAN 已通，也**不要**对 LAN 开放 Caddy admin `:2019`。
* `dnsTunneling` / `autoProxy` 与 `networkingMode` 分开理解：`autoProxy` 帮助 WSL 用宿主代理访问外网依赖，**不会**也不应改变 LWA 内部本机/LAN 探针的直连语义。
* `.wslconfig` 变更需 `wsl --shutdown` 后生效；若环境依赖旧 NAT 端口转发脚本，切换前先在测试机验证 `lwa doctor` 与别名入口。
* 最终 LAN 验收必须用**另一台物理机/手机**访问共享 NIC IP；Windows 用自身 NIC IP 自测失败只能记为现场观察，不能单独定论。

### WSL 恢复后的核对

自启单元安装成功、Windows 能唤醒发行版、网页恢复对 LAN 可达是三项不同结果。休眠、WSL 关闭重开、Windows 重启分别安排测试窗口并记录；不要用一次手动 `lwa gateway on` 的成功代替开机自启结论。

恢复后先确认实际模式和服务，再执行地址刷新与访问复核：

```bash
wslinfo --networking-mode
lwa autostart status --json
lwa autostart check --json
lwa access refresh
lwa access review
lwa doctor --json
```

以上 LWA 命令在原工作区中执行，或显式带 `--workspace`。NAT 需重新核对映射目标与端口；mirrored 需重新核对实际监听及入站条件。若地址变了，HTTPS 入口证书也须覆盖新名称；内部健康检查、地址新鲜度或 Windows localhost 成功均不能代替另一台 LAN 设备的访问、证书和管理鉴权验证。

完整步骤与逐场景结果表见 [验收清单 · WSL 网络分层与恢复](acceptance-checklist.md#wsl-网络分层验收)。没有实际执行的重启/换网事件保持待测。

## 停服与自启的协调（重要）

由于单元 `KeepAlive`/`Restart` 会把崩溃的进程拉回，**停服前必须先停用自启**，否则
`lwa daemon/manager/gateway off` 后进程会被立刻拉起：

```bash
lwa autostart disable     # 先停用单元（macOS 持久 launchctl disable + bootout；systemd disable --now）
lwa daemon off            # 再停进程
```

为避免踩坑，`lwa daemon/manager/gateway off` 已内置协调（`coordinated_disable`）：若对应
自启单元已**加载或启用**（含"已启用但当前 inactive"），会先尝试停用它；**停用成功**才继续
停进程，**停用失败则阻断**（退出码 1，提示先 `lwa autostart disable`）——否则停掉的进程会被
KeepAlive/Restart 立刻拉回，`off` 形同未生效。

`lwa update` 重启 manager/daemon 时**同样协调**（`coordinated_restart`）：若自启单元在管，
改用监督器原语重启（macOS `launchctl kickstart -k` / Linux `systemctl --user restart`），由
监督器全程保证单一进程，避免"stop 杀掉后被 KeepAlive/Restart 立刻拉回、再与新 spawn 的
detached 进程抢锁"产生重复 watcher/manager；单元未在管时退回 stop→start。
若 launchd 已退出但仍遗留旧 manager 持有单实例锁，两次协调重启后版本仍不一致时，
会核对状态 PID 与单元当前 PID；确认旧进程已脱离监管后，经内部停止原语清理并交 launchd
重新拉起，保留 enabled 意图。单元不可读、PID 相同或归属不明时不会停止进程。
`lwa services restart`（V0.8.16，issue #33）走同一协调路径重启 manager/daemon/gateway
三服务并保留自启意图，用于无代码更新、仅让运行中服务加载当前代码的场景。

## Caddy 所有权

Caddy 由 **LWA 托管**（`lwa-gateway` 单元跑 `gateway_service` 前台，持有 master +
admin 端口）。admin 端口 V0.9.3 起按工作区独立分配（20201–20500，登记
`run/admin-port`，主 Caddyfile 渲染 `admin 127.0.0.1:<port>`），未分配的工作区
仍为 legacy `:2019`。**切勿同时启用发行版 `caddy.service`**——在旧版本或未分配
工作区会争用 `:2019`，`check` 会判 fail。若你已用系统 `caddy.service`，请停用它再
`lwa autostart install --with-caddy`。独立 admin 端口在结构上阻断其他工作区（含已
删除工作区）的孤儿进程向共享 :2019 推配置清空本网关（BUG-783）。

## 完备性检查 `lwa autostart check`

逐项检查（任一 fail → 退出码 1；`--json` 供脚本/Skill 消费）：

- 平台 / systemd 可用性（WSL）
- 单元内 Python ≥3.13 且能 `import local_webpage_access`
- 工作区含 `local-web.yml`
- 单元形态为**前台入口**（旧 `… on` 启动器 → fail，可 `repair`）
- 单元已加载/启用，且前台进程真正存活（单元 active 但 MainPID 已死 / **身份不符本工作区前台模块** / 服务进程探测不到 → fail，杜绝假绿）
- 单元 PATH 已固化且**可用**（目录真实存在、含解释器或基础系统目录；gateway 须能按该 PATH 解析 caddy）
- Caddy 二进制可执行；**无系统 `caddy.service` 与外部 admin 端口占用冲突**（`staticGateway=caddy` 时；admin 端口按工作区分配，未分配为 legacy `:2019`）
- linger（Linux/WSL：未 linger → warn）
- WSL 发行版 / `/mnt/×` 工作区 / 网络变化提示
- Docker 引擎可达（有容器实例时，warn）；**权限不足时提示 newgrp + 重启 manager/daemon**，并建议 `lwa doctor --profile full` / `lwa capabilities`

## Docker 组与后台进程（重要）

LWA 的 manager / daemon 继承**启动时**的用户组。刚执行 `usermod -aG docker` 后：

1. 须 `newgrp docker` 或重新登录；
2. 若 `setup --full` 曾以 exit 2 结束：执行 `lwa setup --full --resume`；
3. 再重启 `lwa manager` / `lwa daemon`（或 `systemctl --user restart lwa-manager.service lwa-daemon.service`）。

否则 CLI（经 `sg docker`）能操作容器，管理页却因无 docker.sock 权限把实例观测失败（unknown / permission_denied），或 API 返回 `capability_denied`。

> systemd `--user` 单元无法可靠设置 `SupplementaryGroups=docker`，因此依赖登录会话组 + 重启单元。  
> **Full Profile 推荐（进阶）**：改用 system-level unit，`User=<serviceUser>` + `SupplementaryGroups=docker`，可绕过重登；`lwa autostart` 当前默认仍生成 user unit，完整 system unit 路径可后续补强。

> 重复 `install` 缩减服务集合（如去掉 `--with-caddy`，或关闭 `managerEnabled`）时会
> **差量卸载**不再需要的单元，避免 manifest 外孤儿。迁移 detached 失败时**不会**再
> `enable`/`bootstrap` 该服务，以免监管抢锁失败形成重启循环。

**幂等与瞬时故障韧性（V0.8.2 / issue #2、#3）**：`install`/`enable` 迁移 detached 进程前先按
`service_supervision_mode` 判定--监督器（systemd/launchd）已在管的服务**不再误停重迁**，
重复 enable 保持幂等、零中断窗口。macOS 下 `launchctl bootstrap` 偶发 error 5（bootout 竞态）
会自动短重试（共 3 次，间隔 1s）；仍失败且 gateway 意图为 enabled 时 **fail-safe 直接拉起**
gateway 进程（`start_gateway`），拉不起则给出 `lwa gateway on` 恢复指引--enable 失败不再
留下"单元未加载 + 进程下线"的空窗。另外 `check` 的 admin 端口占用检查会先核对 live
`run/caddy.pid` 与 admin owner，自家 caddy 不再误报 `caddy_conflict_2019`（issue #4）；
端口归属探测手段缺失/异常时改为「无法确认归属」并列出探测异常（仍阻断，S2-07），
不再笼统说「被外部占用」。

## 旧配置迁移

曾按旧文档（`lwa daemon on` 作 `ExecStart`）安装的单元没有崩溃恢复。`lwa autostart check`
会识别为旧 detached 启动器并报 fail；`lwa autostart repair` 把它改写为前台监管单元并
重新启用。

**`repair` 与 gateway（BUG-384 / BUG-389）**：默认**保留**磁盘上已安装的全部服务（含
`gateway`），用于工作区路径漂移后重写 `--workspace` / `WorkingDirectory`。`--with-caddy`
只表示「原先未安装时**新增** gateway」，**不是**「是否保留」。启用时只 enable
**当前配置目标集合**；config 已关闭的残留单元（如切到 `staticGateway=builtin` 后的
gateway）会 **disable** 而非重启用，避免 KeepAlive/Restart 崩溃循环。故意卸掉
gateway 请用 `lwa autostart install`（不带 `--with-caddy`）或 `uninstall`。

工作区整目录改名时，优先 `lwa workspace relocate`（见 [工作区迁移手册](workspace-rename.md)）；
仅当迁前已装过自启时才会 `autostart repair`（未装则跳过，不新装单元）。手工逃生时：
修好 editable 后在新路径再 `lwa autostart repair`。

## Windows 宿主（仅 WSL2）

**不支持**在 Windows 原生进程中安装或自启 lwa。请在 WSL2 发行版内执行 `lwa autostart install`；Windows 侧只需注册「登录时唤醒 WSL」任务（见上文「WSL 的 Windows 侧」）。


## 手工验收清单（不进 CI）

- macOS：`lwa autostart install --with-caddy` 后重新登录 → daemon/manager/gateway 前台
  进程在跑；`lwa autostart check` 全绿。
- Linux：`systemctl --user kill` 杀进程后 `Restart` 自动拉起；`lwa manager off` 不会被
  立刻拉回（协调先 disable）。
- 旧配置：`check` 报 fail，`repair` 后变前台监管。
- WSL：`detect_platform()=="wsl"`；`check` 输出 Windows 唤醒与网络待办。

## 验证

```bash
lwa autostart status          # 单元 + 前台进程
lwa autostart check           # 完备性
curl -s http://127.0.0.1:<managerPort>/api/health   # version 字段确认运行版本
```

## 网络可见范围与自启边界

- 新模型下前台启动与自启使用相同的监听校验：`lwa manager start --host` 只接受 `127.0.0.1`（省略时默认回环）；通配、LAN 或 Tailscale 地址会在监听前报错，不会只给警告。
- `builtin` 为受限后端，自启后仅本机回环静态预览；需要 LAN/Tailscale/公网专用入口时请安装并启用 Caddy 网关。
- 迁移失败、迁移日志/标记未清理，或工作区处于 `recovery_required` 冲突态时，`autostart install` / `enable` 与后台管理服务会拒绝启动（不会自动降级或绕过守卫）。先运行 `lwa workspace visibility-migrate-preview --json` 查看下一步：中断的迁移在修复原因后执行 `visibility-migrate-apply --preview-digest <digest> --backup-confirmed --confirm-recovery`；已进入切换后的失败在停止新版服务后执行 `visibility-migrate-restore --confirm-old-ports-reopen` 整套恢复，均完成后再 `lwa autostart enable` / 启动服务。
- 修改管理面范围不会关闭本机回环恢复通道；本机读请求仍免 token，写请求须携带管理 token（`lwa manager token`）。远程失联时可先在本机执行 `lwa manager visibility set local --preview --json`，按同一参数加 `--preview-digest <digest> --confirm` 确认恢复。
