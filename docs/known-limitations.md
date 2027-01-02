# V1 已知限制

本文明确 `lwa` V1 **不支持**或**有条件支持**的范围，帮助用户正确设定期望。
不在列表中的能力即为 V1 支持范围。

## 平台与运行环境

* **正式支持操作系统（IMP-036）**：
  * Linux 裸机：Ubuntu **LTS**（当前：22.04 jammy / 24.04 noble / 26.04 resolute）、Debian **Stable**（12 bookworm / 13 trixie）、Fedora（43 / 44，按「当前 + 前一稳定版」滚动窗口）；kernel ≥5.15、glibc ≥2.35、systemd。Ubuntu/Debian 版本与代号须配对；非 LTS、sid/testing、Fedora Rawhide、未纳入矩阵的未来版本一律拒绝。
  * WSL2 Linux（同上发行版；WSL 包 ≥2.1.5 且 systemd 为 PID 1）；Windows **仅作 WSL2 宿主**。WSL 下 Full Profile / `lwa autostart` 写路径禁止工作区位于 `/mnt/<drive>`（写入前 fail-closed）；只读诊断与普通 CLI 不因路径形似 `/mnt` 而全局阻断。运行前宿主准备见下文「WSL2 宿主准备」。
  * macOS：**14 Sonoma+**（滚动下限，对齐 Docker Desktop「当前及前两版」；截至 2026-07）
  * 架构仅 **x86_64/amd64**、**arm64/aarch64**
* **明确不支持**：**Windows 原生**进程（CLI/服务入口 hard fail，请改用 WSL2）；WSL1；Ubuntu 非 LTS；Debian sid/testing；Fedora Rawhide 与未纳入滚动窗口的 Fedora 版本；Alpine/musl、RHEL/CentOS/Arch 等未纳入矩阵的发行版；32 位 / ARMv7 等。
* **平台诊断**：`lwa doctor --json` 在**未初始化工作区**时仍输出 `platformSupport`（reasons / action / supported），便于排障；已初始化时人类可读模式也会在末尾打印「平台支持」段（`doctor` 与 `version` 豁免平台门禁）。
* **WSL 包版本探测**：优先 PATH 中的 `wsl.exe`，并回退 `/mnt/<drive>/Windows/System32/wsl.exe`（覆盖 `appendWindowsPath=false`）；已处理 UTF-16LE 输出与中文本地化。若 `[interop] enabled=false` 导致 Windows 二进制完全不可执行，则仍会 `wslVersion=unknown` 并 fail-closed——此时应在 Windows 侧确认版本。
* **Python**：要求 3.13+，不支持更早版本。Ubuntu 22.04/24.04 与 Debian 12 自带的 python3 更低（3.10 / 3.12 / 3.11），仓库里也装不到 `python3.13`：用 uv 装独立的 CPython 3.13 再建 venv（`lwa setup` / `lwa doctor` 会按发行版给出对应建议，完整步骤见[运维手册「Python 引导」](operations-playbook.md#python-引导imp-068先于下面所有档位)），不要替换系统 python3。Ubuntu 26.04、Debian 13、Fedora 43/44 自带的 python3 已满足要求，直接 `python3 -m venv .venv`（缺 venv/pip 支持时补装 `python3-venv` / `python3-pip`）。
* **Docker**：要求 Docker + Docker Compose 插件（`docker compose` 子命令）。
  Compose v1 独立二进制不支持；低于推荐版本时仅告警，不阻断已满足最低线的环境。
  `lwa setup --full` / 内置安装脚本覆盖 **macOS / Ubuntu / Debian / Fedora（含 WSL2）**。`--full` **需要已初始化工作区**（`lwa init --full` 或先 `init` 再 `setup --full`）；default 的 `lwa setup` 可无工作区。
  Full Profile（`profile: full`）还会验收 manager/daemon/gateway 真实 Docker 权限与 Caddy owner；未闭环不假绿（见 FAQ「Full Profile」）。
  Linux 上 LWA 以 `serviceUser` 访问 `docker.sock`（须在 `docker` 组）；`usermod -aG docker` 后须重登并重启 manager/daemon，或对 system unit 使用 `SupplementaryGroups=docker`（`lwa autostart` 默认 user unit 仍依赖会话组）。
  观测失败写 `unknown` / `runtimeAccess`，不把运行中容器误标 stopped；管理页与 API 在能力降级时阻断容器操作。
* **Caddy 所有权（Full）**：禁止静默复用系统 `caddy.service`；admin 端口（V0.9.3 起按工作区独立分配并登记 `run/admin-port`，未分配为 legacy `:2019`）必须属于本工作区 LWA Caddy。Default 档在无 Caddy 时可降级 builtin；Full 不得假绿。
* **架构**：基线镜像 `node:24.22.1-alpine` / `python:3.13-slim` 以 x86_64 / arm64 为主；
  其他架构需用户自备镜像或调整模板。

## WSL2 宿主准备（运行前）

下列项**不在** `lwa setup` 自动改写范围内，但会直接影响 Full Profile 稳定性、Docker 构建与 LAN 访问。建议在首次 `lwa init --full` / `lwa autostart install` **之前**完成。

### 工作区放在 Linux 文件系统（正确性 + 性能）

* Full / `autostart` **禁止**工作区位于 `/mnt/<drive>/…`（写入前 fail-closed）。
* 即使不做 Full，也不要把仓库、venv、`node_modules`、Docker 构建上下文、SQLite、`logs/` 放在 `/mnt/c` 等 Windows 盘：经 **9p** 跨文件系统访问时 I/O 明显变慢，构建与热路径容易卡顿。
* 推荐路径形如 `/home/<user>/…` 或其它 Linux ext4 卷。微软亦建议：由 Linux 工具操作的项目放在 WSL 的 Linux 文件系统中。

### 宿主资源配额（`.wslconfig`）

应用容器另有 `resourceProfile` / `defaultResourceLimits`（见 [runtime-workspace](runtime-workspace.md#资源档位imp-018)）；那是**容器级**限额。WSL2 虚拟机本身的内存/CPU/Swap 由 Windows 侧 `%UserProfile%\.wslconfig` 控制。小主机上若 Linux 只看到约 2～3GB，Docker + Python manager/daemon + Caddy 会同时吃紧。

示例（按宿主机实际内存调整；改完执行 `wsl --shutdown` 再生效）：

```ini
# %UserProfile%\.wslconfig
[wsl2]
memory=8GB
processors=4
swap=4GB
```

经验值：

| Windows 物理内存 | 建议给 WSL `memory` | `swap` | `processors` |
| --- | --- | --- | --- |
| 16GB | 6～8GB | 2～4GB | 宿主逻辑核的一半左右 |
| 32GB | 8～12GB | 2～4GB | 同上 |

不要把 `swap=0` 当作默认（内存尖峰时易 OOM）。官方项说明见 [WSL 设置配置](https://learn.microsoft.com/windows/wsl/wsl-config)。

> 容器内的 `mem_limit` / `cpus` **不能**替代上述 VM 配额；两者需同时合理。

### LAN 访问与防火墙

* LWA 新模型默认只监听**本机回环**；LAN/Tailscale 访问须先为实例显式授予私网范围（LAN 需选本机子网），经受限网关入口（新装路径别名 HTTPS `:17843` / 按需分享 HTTP `:17880`，旧工作区迁移前保留 `:8443`/`:8080`，无别名使用网关分配的专用端口）访问。管理页默认回环 `:17800`，远程管理须显式授权管理面范围并启用内部 HTTPS。旧模型/旧工作区才可能沿用 `:8080` 局域网 HTTP 与 `http://<LAN-IP>:<hostPort>` 直连语义。
* **端口最小化**：防火墙只放行**实际在用**的获授权入口端口（例如已授权网关入口或某实例的专用入口端口），不要把 `portPool` 整段（新装 `18000–18999`，旧工作区常见 `18000–19999`）或后端 hostPort 对 LAN 开放；新模型下管理页后端 `17800` 固定只监听本机回环，确需 LAN/Tailscale 远程管理时应放行内部 HTTPS 端口 `managerTlsPort`（新装 `17943`，旧工作区默认 `9443`）并依赖管理范围授权、内部 CA 与 manager token（仅旧模型才可能开放 `17800` 明文）。
* **不要**把 Caddy **admin 端口**（`:2019` 或 `run/admin-port` 登记的分配端口）暴露到 LAN 或公网——仅供本机 `127.0.0.1` 管理 reload。
* **WSL 网络模式按运行态判断**（BUG-923）：不要用「WSL 2.x / 3.x」或「Windows 10.0」字样代替实际模式。WSL 软件包 2.x 与 3.x 都是 WSL2 架构；Win10/Win11 都可能报告 NT `10.0`，须看 Build（≥22000 为 Windows 11）。`lwa status` / 管理页 / `lwa doctor` 的 `wsl_lan_exposure` 会区分：guest 内网地址、Windows 本机入口、局域网候选。**LWA 只读发现已有监听、转发与防火墙配置文件，不会自动改 Windows 网卡、portproxy、防火墙或 `networkingMode`。** Windows TCP 监听、Windows 防火墙配置文件、Hyper-V 防火墙各自失败时只把该项标为 unknown，不连带把网卡或 portproxy 说成不可读。guest 或 Windows 本机打开成功不能写成「外部已验证」；独立设备的结果用 `lwa access record-observation`（或管理 API）按观察位置/协议/响应/时间记录。网络或映射变化后旧记录失效，须重新验证。
  * **NAT（Windows 10 默认；Windows 11 未开 mirrored 时同样）**：`lwa` 报出的 `172.x` guest 地址只对 Windows 宿主可达。局域网设备要走 Windows 物理网卡 IP + 已有转发。`lanAddressStale=false` / `lan_url_stale` 一致只说明地址没漂，**不能**证明局域网已通。不要把 `manualLanIp` 设成 Windows 地址来改 guest `lanUrl`——该值只在读不到网卡时作为局域网候选。若缺少对应端口转发，doctor 会 WARN 并给出**供管理员审阅**的命令（默认建议 `portproxy` 指向 `127.0.0.1`，依赖 localhost 转发；`.wslconfig` 声明 `localhostForwarding=false` 时会说明回环目标不可用）。检查与命令按实例实际入口端口取值——新模型取获授权的网关入口（新装路径别名 `:17843`/`:17880`，旧工作区 `:8443`/`:8080`）或无别名时网关分配的专用端口；仅旧模型才取无别名的实例 hostPort（如 `:18000`）。标题与建议命令同一端口。HTTPS 开启时证书 SAN 会额外纳入 Windows 局域网 IP；Caddy 不绑定该地址。此时回环、guest、Windows IP 落在**同一张**由工作区 CA 根直签的证书上——按 IP 访问的客户端不发 SNI，Caddy 按连接的本地地址选证书，分开签发时经 portproxy 到达的连接永远选不到 Windows IP 那张（BUG-944）；签发依赖 guest 内的 `openssl`，缺失时退回逐地址签发并在网关日志告警，按 Windows IP 访问的 HTTPS 会报证书名称不匹配。实例直连端口的候选地址和回环检查保持 `http`；只有匹配到网关 TLS 入口时才用 `https`。
  * **mirrored（仅 Windows 11 22H2+，且实际已启用）**：guest 可与 Windows 共用局域网 IP，一般不需要 portproxy。入站由 **Hyper-V firewall** 管理（WSL 包 ≥2.0.9）。Windows 10 上写 `networkingMode=mirrored` 会回退 NAT，LWA 按实际模式说明，不声称已启用。
  * **其他/未知模式、interop 超时或规则读取被拒**：保留 unknown，不报局域网 OK。网络配置文件（Domain/Private/Public）只读；Public 时提示入站可能被拦，不改网络类别。
* **WSL NAT 下回环免 token 停用（BUG-980，已修复）**：Windows portproxy 指向 `127.0.0.1` 再进入 WSL 时丢失真实来源，回环连接可能来自远端转发，Host/XFF/Origin/Fetch-Site 均可伪造。因此 **WSL NAT（或网络模式探测失败）时回环免 token 豁免整体停用**：所有 `/api/*` 一律要求有效 token，`/api/health` 的 `workspaceRoot` 也须凭 token 解锁；本机专属目录选择器在此模式下不可用（403 `loopback_required`），请粘贴绝对路径。从 Windows 浏览器经 localhost 打开管理页会被要求输入 token（`lwa manager token` 查看）。CLI 的管理 API 调用（自检/停止/更新）自动携带工作区 token，不受影响；**Agent 专用通道（HTTP `/api/agent/v1/*` 与 `lwa mcp` stdio 桥）在该模式下整体暂停（BUG-983，`403 permission_denied`，有效 token 亦不例外）**——M1 仅本机、没有凭 token 的远程通道，切换 WSL mirrored 网络后重启 manager 可恢复；`lwa agent connection-info` 的 `manager.loopbackIdentityTrusted` 会提示该状态。该判定在 manager 启动时由单条 `wslinfo --networking-mode` 轻量探测完成（BUG-982：短超时、不串行跑完整网络诊断，避免拖慢启动）；`wslinfo` 不可用或超时同样按不可信处理。WSL mirrored 与非 WSL 平台维持既有回环豁免。
* **WSL 外部观测指纹按实例入口作用域化（BUG-981，已修复）**：观测指纹只计入与本实例入口端口相关的 portproxy 规则、TCP 监听与 Hyper-V 规则（含规则 listen/connect 一跳展开；Hyper-V 支持单端口、列表、范围及 `Any` 端口匹配），整机无关应用的临时监听或 445/80/ICMP 等无关规则增删不再使 `externally-verified` 误失效；自身入口监听关闭、相关转发或 Hyper-V 规则改动、采集能力 unknown↔available 变化仍会使观测失效，须重新验证。
* **Windows / WSL2 Mirrored（Windows 11 22H2+、WSL ≥2.0.9）**：入站由 **Hyper-V firewall** 管理，不是普通「Windows 防火墙」规则 alone。应在 **PowerShell（管理员）** 按 WSL `VMCreatorId` 逐端口放行，例如：

  ```powershell
  # 常用 WSL VMCreatorId；若环境不同以 Get-NetFirewallHyperVVMCreator 为准
  $wslId = "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}"

  New-NetFirewallHyperVRule `
    -Name "WSL-In-TCP-8080" `
    -DisplayName "WSL-In-TCP-8080" `
    -Direction Inbound `
    -VMCreatorId $wslId `
    -Protocol TCP `
    -LocalPorts 8080 `
    -Action Allow
  ```

  优先**逐端口 Allow**；不要默认把整台 WSL 的 `DefaultInboundAction` 改为 Allow。可用 `Get-NetFirewallHyperVRule` 核对是否已有 `WSL-In-TCP-*`。发行版内若启用了 `ufw`/`firewalld`，以及企业 GPO/EDR，仍可能叠加拦截——但不要把普通 Defender 入站规则写成 Mirrored 的唯一控制层。
* **验收分层**（须逐层记录，不可跳级宣称「LAN 已通」）：
  1. WSL 内 `127.0.0.1:<port>` —— 证明服务自身；
  2. Windows `localhost:<port>` —— 证明宿主/WSL localhost 互通；
  3. Windows **自身 NIC IP** —— 只记录现场结果，**不作为最终 LAN 结论**（本机自测假阴性暂缺充分官方证据，只能写作观察）；
  4. **另一台物理机/手机**访问 `http://<共享 LAN IP>:<port>` —— 最终 LAN 验收。
* 换网 / DHCP 后 LAN IP 可能变：执行 `lwa access refresh` 与 `lwa access review`（见 [运维手册](operations-playbook.md#72-访问地址刷新g1--imp-038--imp-040)）。`gatewayTls: internal` 且 Caddy 已在线时，刷新会重载仍绑旧 IP 的 TLS 站点（V0.9.1）。可选 mirrored 网络模式见 [开机自启 · WSL 网络](autostart.md#wsl-网络可选-mirrored)。
* 系统接口枚举命令缺失、失败或超时时，UDP 源地址仅用于诊断。自动刷新保留落盘链接。可运行 `lwa access lan show` 查看原因，再用 `lwa access lan set <IP>` 指定可用于该工作区的地址。
* **代理**：WSL `autoProxy=true` 便于发行版访问互联网依赖源；LWA **内部**健康/access/Caddy admin 探针走直连，不依赖用户 `unset http_proxy`。人工 `curl` 仍可能受代理影响。

### PATH / interop（可选精简）

* `lwa autostart` 生成的 systemd/launchd 单元已**固化 PATH**（含 caddy 常见路径，修 BUG-139），交互终端不必长期手动塞 `/mnt/c/Windows/System32`。
* 若几乎不依赖 Windows CLI，可在 `/etc/wsl.conf` 设 `[interop] appendWindowsPath=false` 减少 PATH 污染；版本探测仍会回退绝对路径找 `wsl.exe`（见上文「WSL 包版本探测」）。`[interop] enabled=false` 会导致包版本探测失败，Full 写路径 fail-closed——一般不要关。

## 项目识别

* **支持识别**：纯静态 HTML、纯前端 SPA（Vite/React/Vue/Svelte 等基于 `package.json` 的项目）、
  Node 后端（Express/Fastify，以及无框架、使用内置 `http` 的 `server.js` 等）、Python 后端（FastAPI/Flask/Django，以及无第三方框架的 `http.server` / `socketserver`）、含 SQLite 的全栈项目。
* **不自动识别**：Go / Rust / Java / .NET / PHP / Ruby 等其他生态（导入后标记 `pending`，
  需用户手动配置或扩展扫描器）。
* **数据库**：仅自动识别 SQLite（文件型）。MySQL / PostgreSQL / Redis 等网络数据库
  **不自动起容器**，需用户在项目内自行编排。
* **monorepo（IMP-057 Gate-1）**：支持根 package.json `workspaces` 字段（npm / yarn / bun 同格式）与 `packages/*/package.json` 目录结构的 monorepo 自动识别与主包选择。对每个子包按 6 值类型（electron_desktop / library / web_server / frontend_build / runtime_data / unknown）分类，并根据优先级规则自动选择主部署包。入口命令使用 -w <pkg-name> 语义（install 在根目录执行）。
  * **已知限制**：
    * yarn / pnpm / bun workspaces 的子包 package.json、`pnpm-workspace.yaml`、`.yarnrc.yml` / `.yarn/`、`.npmrc` 按需拷入镜像依赖层（V0.9.8，BUG-874/885/888）；根 start 脚本经包管理器选项（`yarn --cwd` / `pnpm --dir` / `npm --prefix` / `yarn workspace <name>` / `pnpm --filter` / `npm -w`）指向的子包优先于选主决策表（V0.9.8，BUG-880；`--` 之后的转发参数不参与识别）。
    * 仅靠 `pnpm-workspace.yaml` / `lerna.json` 等替代配置声明（根无 `workspaces` 字段且无 `packages/` 目录）的仓库**不自动识别**；**Nx**、**Turborepo** 等**不自动识别**，按普通项目处理（可能标记 pending）。
    * 多 web_server 子包时标记 pending（需用户手动选择；根 start 脚本显式指向时除外）。
    * 无可部署子包（纯 electron_desktop / library / runtime_data）时标记 pending。
    * frontend_build 子包的构建产物路径（packages/<name>/dist）通过 buildOutputDir 传递给托管流程；若构建工具输出到非标准目录（如 .output），需用户手动修正。

## 托管与容器

* **运行时只有两条路径（V1 架构边界）**：
  * **纯静态 / 前端构建产物** → `shared-static`（Caddy 或 builtin `http.server`）；
  * **含 Python / Node 等后端的全栈** → **仅** `docker-compose`（`host_container`）。**没有**「本机 venv / systemd 直接跑 uvicorn/gunicorn」的本地 Python 运行时；坚持不装 Docker 则无法用 lwa 托管此类后端（见 FAQ「Python 后端是否支持本地直跑」）。
* **不纳管外部既有站点**：已在机上的 nginx+systemd、独立进程、非本工作区 Caddy 等，**不能** `adopt` / 登记进 lwa 生命周期。`lwa autostart` 只监管 **本工作区** 的 manager/daemon/gateway；要把旧站纳入 lwa，须改为 zip 导入并由 lwa 重新部署（静态走网关，全栈走 Compose）。与 Full Profile「禁止静默复用系统 caddy.service / 外部 `:2019`」一致。
* **静态网关**：默认 Caddy 优先；Default 档无 Caddy 时可降级内置 `http.server`。Caddy 最低兼容 2.10.0、建议安全版本 2.11.9；`staticPrecompress` 默认关闭，仅用于前端构建产物，用户静态目录不启用。访问/错误日志与重定向 `Location` 的脱敏覆盖 LWA 生成或迁移/重载后的 Caddy 配置，不追溯清理历史轮转文件、既有错误日志、应用日志或外部代理日志；旧模型残留站点片段在网关冷启动迁移并由 `lwa doctor` 告警。
  Full Profile 要求可用的 LWA 托管 Caddy（见上）。`staticGateway=nginx` 为历史无效值（IMP-067 收敛）：新配置仅接受 `caddy | builtin`，旧 YAML 加载时自动按 builtin 兼容（单进程一次警告），`lwa update` 会备份后持久迁移为 builtin。
* **HTTPS**：V0.9.0 起 Caddy 可用 `gatewayTls: internal` 打开传输加密（内嵌 CA，新装别名 `:17843`、管理面 `:17943`，旧工作区迁移前保留 `:8443`/`:9443`；详见 [https.md](https.md)）；本机在线的 Tailscale IPv4/IPv6 地址亦已纳入证书与网关监听覆盖（BUG-1025）。**builtin 网关无 TLS**；Let's Encrypt / 公网 ACME / 自定义域名证书自动化仍不在范围内。客户端须 `lwa ca export` 后手动信任根证书，禁止点穿告警；Tailscale 网络加密不可替代浏览器证书校验。
* **自定义域名**：不支持。通过 `IP:端口` 访问。
* **WebSocket**：静态网关路径不做专门代理；容器路径依赖 Docker 端口映射，原则上可用但未专项测试。
* **数据持久化**：仅自动 bind mount `data/` 目录（V0.9.9 起 Flask `instance_path` 下的 SQLite 额外自动挂载 `data/instance:<instance 基目录>`，按 Flask 未安装包的真实语义与顶层包并列，默认容器侧为 `/app/instance`；V0.9.10 起源码以字面量自定义 `instance_path`（如 `Flask(__name__, instance_path='/data')`）时挂载点跟随该字面量，路径无法从源码安全证明时不自动挂载并告警，请用 `container.extraVolumes` 显式配置；重建前自动救出旧容器内该目录的数据，同名文件保留宿主版本）。其他路径（如日志、上传目录）需用户在项目内处理。
* **Flask instance 救援失败**：复制失败会中止重建并保留旧容器。若恢复原文件也失败，会保留 `data/instance/.lwa-rescue-pending/` 并阻止自动重试；`old/` 中的备份沿用原文件相对路径。请保留该目录及旧容器，人工核对主库与 WAL/SHM/journal 的归属后再恢复，勿直接删除事务目录后强行重建。
* **容器运行身份（issue #20）**：V0.8.8 起新导入实例默认非 root（UID/GID 对齐宿主 `data/` 属主，Dockerfile `USER` 与 Compose `user` 双保险）；**存量旧实例不会在一次普通 rebuild 中被自动切换**——manifest 缺 `container.runAsNonRoot` 的按 legacy root 运行并告警，经 `lwa migrate-user <id>`（先过属主/写权限预检）显式迁移；确需 root 兼容可 `--root` 或在 `local-web.json` 设 `container.runAsNonRoot=false`。
* **环境变量**：生成的 `.env` 仅含端口与资源限额等基础设施变量；应用所需业务密钥请写入 `docker/.env.local`（IMP-015，compose 可选注入，缺失不报错），不要改写由 lwa 生成的 `.env`。导入时若源码出现 `CMD_DB_URL` / `DB_TYPE` / `DATABASE_URL` 等数据库变量，会提示写入同一 `.env.local`，不另开配置出口。
* **Flask init-db**：仅当工厂应用含唯一 `@click.command("init-db")`、且源码能完整证明实际库路径（含自定义 `instance_path` 字面量与子目录，如 `instance/db/prod.sqlite`）时，才在启动命令前包装条件初始化；`._*`（AppleDouble）等 OS 元数据文件不参与源码拼接（BUG-978）。执行条件是可选 instance 配置文件（`from_pyfile(..., silent=True)` 所指）不存在，且库文件缺失或可证明为空（0 字节，或有效 SQLite 但 `sqlite_master` 无表——Flask 首次请求对缺失库 connect 出的 0 字节空库可因此自愈）；有表的真库与无法解析的文件一律跳过，避免教程命令清空已有数据。路径无法从源码证明（动态路径、配置覆盖、构造参数不确定、多库歧义）时不自动执行，扫描备注会提示手动初始化。
* **路径别名**：统一入口依赖 Caddy；`builtin` 下设置别名会被拦截（IMP-022）。容器实例支持别名（IMP-014），但须先 start。路径别名的前提是应用侧显式、可配置的 base path（方案 B）；LWA 做门禁与探测，不代改应用源码（IMP-055）。无源码时优先 hostPort 或未来主机名别名。
* **别名下 SPA 绝对资源路径（IMP-023 / IMP-055）**：别名入口 `handle_path` 去掉 `/<alias>/` 前缀转发，相对路径资源（`./assets/…`）正常；但 Vue/React 等 SPA 若构建时用绝对 `base: '/'`，资源（`/assets/…`）会绕过别名打到入口根 -> **空 200、404 或错误 MIME（如 JS 请求得到 text/html）**，页面白屏。

  **正解为方案 B（应用侧显式、可配置的 base path）**：
  - Vite 构建：`vite build --base=/<alias>/`（或等价可配置基址）
  - Vue Router：`createWebHistory(import.meta.env.BASE_URL)`
  - 前端 API 客户端：从 `BASE_URL` 派生请求路径（如 `/<alias>/api/v1`）
  - 后端 HTTP 路由在 Caddy `handle_path` 去前缀模型下通常保持 `/api`、`/assets`，不必改成相对路径
  - `base: './'` 可消除绝对资源路径但**不推荐作为最终方案**（Router/API 仍需跟 `BASE_URL`）

  **三类结果（IMP-055）**：

  | 类 | 含义 | 例 | LWA 动作 |
  | --- | --- | --- | --- |
  | **A** | 开箱可别名（资源已相对或已带正确 base） | prd-review 页面壳（`./js`…） | 允许设别名；仍可提示 API 若仍为绝对根路径 |
  | **B** | 现不可用，**显式 base path** 后可成功 | home-bookshelf（Vite `/assets` + `/api/v1`） | 设别名时**硬失败**并指向改造步骤；作者改完后可通过 |
  | **C** | 路径别名模型下无解（无源码/硬编码/要双入口全完整等） | 无法重建的绝对根 SPA | 硬失败；建议 hostPort 或未来主机名别名 |

  **设别名时**（`lwa alias set` / 管理页）：对 **shared-static 与 docker-compose** 实例均跑守卫；若能拉到入口 HTML 且检出绝对路径资源，会**硬失败**并提示 `--base=/<alias>/`、Router `BASE_URL`、API 派生、同步构建产物、hostPort 兜底等改造步骤（IMP-023 / IMP-055）；探不到入口时不拦截但提示「未验证入口 HTML」。

  **IMP-055 收敛 BUG-465 回退**：此前曾为 docker-compose 实例追加全局 `/assets`/`favicon` 回退路由作为临时方案，现**默认关闭**（多实例争抢 `/assets`、管不住 `/api` 与 Router）。旧回退片段在下次 `alias set`/rebuild 别名时自动消失。逃生舱可通过 config 显式开启，但不作为长期方案。

  `lwa access review` 除静态子资源外，仅对 **container** 实例抽样绝对 `/api/...` 与「带别名前缀 API」对照（IMP-055 / IMP-070）：`shared-static` 没有同源后端，不执行 API 对照；未从入口 HTML/JS bundle 发现路径时的默认兜底 `/api/`、`/api/v1/`，以及带前缀只返回 `text/html`（SPA 回退）的情况，都只记 `ℹ`，不计错位、不降 overall。页面明确写出的 `/api/` 仍会对照。只有确实发现的绝对 API 路径、入口根 404/空 200（或只拿到带正文的 2xx `text/html` 回退）、且带前缀到达真实路由（非 404、非空 200、不是带正文的 2xx HTML 回退；401/405/422 等即使返回 HTML 也算路由存在，204 等无正文成功码同理）时才判错位。容器会额外尝试 `/<alias>/openapi.json`（不跟随 3xx，失败再试实例直连口 `/openapi.json`）读取 method：响应须为 2xx、JSON、正文不超过 1 MiB，且是带 `openapi: "3.x.y"` 或 `swagger: "2.0"` 版本字段、操作对象为 object 的规范（Swagger 2 的 `basePath` 并入路径前缀，含 `{param}` 的模板路径不参与匹配），路径按 URL path 精确匹配（去掉 query、保留尾斜杠）。对页面写出的路径，OpenAPI 标明该 path 不含 GET 且两端实际 404 时，记为「预期」`ℹ` 而不再标不确定。OpenAPI 关闭、401/403、HTML 回退、普通 JSON、重定向到其他应用或非 FastAPI 栈都静默忽略，不承诺能枚举所有后端，也不会把规范里未在页面出现的 path 升为 WARN。瞬时连接失败（TIMEOUT/REFUSED）不计 IMP-023。**深层路由抽样未覆盖**（055.12）：`access review` 不对 `/<alias>/` 下每条子路由逐一刷新验证 SPA fallback 行为，仅检测入口 HTML 与已知 API 模式；深层路由问题需人工浏览确认。

* **浏览量统计**：Caddy 模式下别名入口与无别名静态站点的直连端口均可计入（IMP-028 按 `request.host` 端口归属；探测请求 `__lwa_probe` 排除）；builtin 解析各实例 `gateway.log`；有别名的容器优先走 Caddy 日志（IMP-027），无别名容器仍为 docker logs 尽力解析（近似）。游标为路径无关稳定 key（工作区改名不致重复计入）。**V0.6.13** 起 Caddy `-size.log.gz` 多轮转/旧游标迁移/归档暂时不可读时的补读逻辑已加固（避免双计或永久漏计）。
* **工作区迁移（IMP-042）**：`lwa workspace relocate` **仅同卷**原子改名（macOS / Linux / WSL Linux 盘）；跨盘 / 跨机不自动，见 [工作区迁移手册](workspace-rename.md)。勿只做 `mv`。**V0.6.12** 起代码侧加固裸 mv 残留（gateway 启动前写主配置、SQLite mount 漂移 fail-safe、派生路径回写、doctor `workspace_path_consistency`），**V0.6.13** 起容器查询失败禁止绕过挂载 fail-safe、registry 不可读时一致性检查 SKIP，但仍不能替代正式 relocate 事务。
* **一致性巡检的生成物比对边界（S3-02 / CHK-402）**：`doctor state_consistency` 的生成物比对以「部署基线 configHash + mtime」判定，不按 manifest 重渲染（渲染需读 `app_current` 源码，离线重渲染会失真）。「先手改 `docker/compose.yaml` 等生成物、之后又执行过 `lwa configure`」的情形会被 mtime 判为待生效而不报告；该场景由配置收敛在下一次 `start`/`restart` 时按 manifest 覆盖并告警兜底。挂载一致性检查（目标路径、宿主源路径与 ro/rw）只在 `lwa doctor` 执行，daemon 周期巡检不做 Docker 探测；无主锁文件按锁机制设计属正常状态，不判漂移。
* **Flask/Django WSGI 入口推断边界（V0.9.6 / IMP-066）**：无显式启动命令时按「唯一可证明」推断 WSGI 入口并生成 Gunicorn；多候选入口、`manage.py` 缺失或多个 `wsgi.py` 时不猜测，回退框架开发服务器（不阻断导入；扫描备注 / manifest `preflightSummary` / doctor `dev_server_fallback` 同源警告）。存量实例仅在 `rebuild` / 源码更新后重生成时应用。前端预构建产物的时效性检查同理只分级告警（疑似 / 无法判断）；`hostBuild` / `preSync` 已支持显式宿主预构建，但「确证」所需的构建期源码指纹尚未接入时效性检查。
* **文件夹源导入（IMP-047）**：`lwa import --from-dir` 从本机文件夹**复制**进工作区（非就地运行）；关联目录是只读源，LWA 不会监听其变更，需手动执行 `--from-dir --update <id>`、`lwa rebuild --sync <id>`（V0.8.5，先同步源码再重建）或管理页「从源更新」同步；`lwa rebuild` 与 `lwa doctor`（`source_freshness` 检查，WARN 级纯离线）会提示源码已漂移的实例。源目录被删除 / 移动后 update 会报错（不回退到 mount 模式）。folder 源更换关联目录用 `--allow-source-change`（V0.9.1，保留 id / 端口 / 别名 / data/；相对路径先解析，写回绝对路径）。`sourceKind=zip`/`git` 的实例可用 `--from-dir <目录> --update <id>` **原地切换为文件夹源**（issue #28，「换源不换实例」：保留实例 id / hostPort / 路径别名 / data/，仅覆盖 current/ 并登记新源身份）；不带目录的 `--from-dir --update` 仍仅对 folder 源有效（`rebuild --sync` 同样仅支持 folder/git 源）。请选项目根或 `dist/`，不要只选 `src/`。静态实例 rebuild 在本站点仍监听原端口时复用该端口（V0.9.1）。
* **GitHub 源导入的锁语义（IMP-065 / CHK-239）**：git 导入/更新在
  `import_activity` 全局锁内完成探测（ls-remote ≤30s）与克隆（≤180s）——设计取舍：
  并发导入按既有闸门排队、staging 互不干扰。窗口内其它导入（zip/文件夹）会等待；
  `lwa update` 重启 manager/daemon 前等待导入空闲（约 180s），若克隆恰在此时进行，
  超时后跳过重启并提示 doctor 复核（不会打断导入）。长克隆期间管理页「克隆中…」属预期。
* **GitHub 源导入（IMP-065）**：仅支持 `https://github.com`（精确 host、仅 443；MVP 不放开 GitHub Enterprise / Gitea / GitLab，常量预留）。一次性浅克隆（`--depth 1`）不做仓库缓存与增量 fetch；实例内不保留 `.git`；不递归 submodule；Git LFS 对象只保留指针文件（`GIT_LFS_SKIP_SMUDGE=1`）。克隆超 180s 或源码 >2 GiB 拒绝导入。凭据与代理零托管：私有仓靠 LWA 宿主机的 credential helper，代理靠 `https_proxy` / git `http.proxy`；从 LAN 浏览器导入私有仓失败属预期。git 源实例不能用 zip `--update` 覆盖更新（会切断内容与远端身份的关联），但可用 `--from-dir <目录> --update` 原地切换为文件夹源（issue #28）；`--from-git --update` 传入的仓库必须与实例记录一致，zip/folder 源实例传 `--from-git <url> --update` 则**原地切换为 git 源**（换源不换实例：保留 id / hostPort / 路径别名 / data/，仅覆盖 current/ 并登记新 git 身份；可用 `--ref` 钉分支/标签/完整 commit SHA）。已有 git 实例改 ref/子目录须加 `--allow-source-change`，避免静默换版本。git 导入/更新全程持全局导入锁（含约 30s 探测 + 最长 180s 克隆的网络等待），期间 `lwa update` 会等待导入空闲（最多 180s）。webhook / 定时拉取 / PR preview / GitHub App / `git push` receive-pack 一律不做。
* **选择文件夹（IMP-051 / V0.7.1）**：管理页原生目录对话框仅 **loopback** 可用；局域网即使持有 token 也不能远程弹窗，须手输宿主机绝对路径。
* **升级与导入互斥（V0.7.1）**：`lwa update` 重启 manager/daemon 前会等待导入空闲（约 180s）；超时跳过重启，避免打断进行中的导入。
* **多工作区（IMP-053）**：默认端口（`managerPort=17800` / `staticGatewayPort` / `portPool`）按**一机一工作区**设计。`lwa init` 在默认端口已有其它工作区管理页运行时，会输出黄色软提示建议复用既有工作区（不阻断）。确需第二工作区，须改全三段端口，否则会抢同一端口、实例列表分裂。
* **实证校验降级（IMP-058 Gate-C）**：`lwa start` 对首次部署的 docker-compose 实例执行实证校验状态机（VERIFYING → RUNNING / FAILED）。必选存活探针超时 → FAILED（不假报 running）；可选探针失败 → DEGRADED。**证据驱动探针语义**（§6.5）：只有 `source="declared"` 或 `source="discovered"` 的探针可设为必选门槛；`source="guessed"` 的通用探针（如猜测的 `/health`、`/`）仅产生诊断，不通过不判失败。**V0.7.9**：discovered 探针仅来自源码 GET/HEAD 健康类路径（忽略 POST、注释与文档字符串）；探针 2xx/3xx 视为成功；无声明/发现探针时 `servesApi` 不得由 guessed 探针证明，整体 DEGRADED。**能力推断**：后端容器存活（HTTP 2xx）即视为 API / 数据库 / 迁移能力已就绪——大多数 Web 框架在启动时连接数据库并执行迁移，连接失败会 crash 而非返回 200。top-1 候选 build/start 失败时按 ``fallback_policy`` 策略降级：默认 ``confirm`` 需用户确认（非交互调用返回 ``FallbackConfirmationRequired``）；``auto-equivalent`` 仅在能力契约等价且回滚成功时自动降级（最多 3 个等价候选）；``disabled`` 不降级。**能力守恒**（§6.1.1）：后端候选不得降级到静态/前端候选。**回滚边界**（§6.5）：``rollback_succeeded`` 只表示基础设施已回滚；若 attempt 执行了数据库迁移或外部写入，``automatic_fallback_safe`` 保持 False，不自动降级。全部失败时输出 Layer 4 诊断报告（每个候选失败在哪一步、回滚结果、能力差异）写入 lastError + registry 事件。健康检查增强 API 路径探测（`/health`、`/api/`、`/api/v1/`、`/api/health`、`/healthz`），用于 Gate-C 实证校验的 API 可用性判定——通用猜测探针仅产生诊断，不单独判定部署失败。**V0.7.9 识别边界**：`frontend/` / `server/` 子目录按候选 kind 识别；Poetry 依赖纳入扫描；`sourceSubdir` 限制在 `current/` 内（绝对路径、`..`、符号链接逃逸拒绝）；预检 REJECTED 置 pending。**V0.7.10/11 状态边界**：Node 脚本声明的端口非法（越出 1..65535）置 pending 不再静默兜底（BUG-509）；健康检查只写 `last_error`、不覆盖 registry status，状态由进程观测判定（BUG-521/525，start 成功后旧 `lastError` 被清空）。**V0.8.6（第二批 CHK-252）三层探针语义与状态分离**：① 可达性＝收到任意 HTTP 状态码即存活（401/404/5xx 均算进程活着）；② 就绪门槛只来自用户显式声明（`lwa probe set` 写入 manifest 顶层 `verificationOverrides`，rebuild/重扫不覆盖；`lwa probe auto off` 关闭自动探针）；③ discovered 探针降为可选证据（含旧 manifest 中 isMandatory=True 的历史数据，验证时自动降级）；guessed 404 中性、401/403 记「受保护」备注、5xx 告警；能力证据未覆盖只告警不判失败；验证结论（degraded）在后端不覆盖进程观测态，管理页状态列将其统一归并为单一状态「降级运行」展示（不再叠加双徽标），明细在 `verificationSummary`（新增 `probeNotes`）。

## 管理页与 API

* **鉴权**：单一 API token；**每 168h（可配 `managerTokenRotateHours`）自动轮换**（IMP-046），旧 token 立即失效；本机 loopback 仅读请求免 token（WSL NAT 例外），任何回环写请求以及 LAN/Tailscale 请求均须带有效 token。查询/取新 token：`lwa manager token`（含 `--json`）。不做多 token 宽限期、无角色分级。多用户场景不适用。
* **构建钩子与 .dockerignore 口径（V0.8.5 / issue #6·#7）**：manifest 可声明 `buildHooks`（镜像构建期 RUN 层）与 `preStart`（启动前命令，CMD 走 `sh -c "<preStart> && exec <start>"`），仍受 `audit_dockerfile` 把关（如 `curl|sh` 拒绝）。生成 `.dockerignore` **只排除构建上下文根级的 `current/dist`、`current/build`**（BUG-581 收窄），应用自带的嵌套产物目录（如 `dist/skills`）会进入上下文并可用--此前全局 `**/dist` 排除曾致 home-bookshelf skills zip 404。
* **rebuild 源码陈旧检测（V0.8.5 / issue #8）**：`lwa rebuild` 前自动检测（folder 比对内容指纹、git 短超时 `ls-remote`；检出打印警告并写 `source_stale` 事件，不阻断；git 离线静默）。管理页 rebuild API 响应已带 `sourceStaleWarnings`，但**前端暂未消费展示**，目前仅 CLI 可见。
* **别名转发头（V0.8.5 / issue #9）**：Caddy 别名片段显式注入 `X-Real-IP {remote_host}`（XFF 系为 Caddy 默认）；**存量运行中实例需重新 `alias set`（或 rebuild 别名）才生效**。转发头仅用于来源展示，不可作鉴权依据（无 HMAC 签名头）。
* **实例显示名（IMP-043）**：导入优先显式 `--name`，其次主页 `<title>`（含托管入口 `dist/`/`build/`/`out/` 等产物目录的 `index.html`；HTML 实体按浏览器语义解码），否则 slug 美化；管理页名称列随内容自然分配宽度（V0.6.9 `table-layout: auto`，名称最多两行省略）。旧 slug 美化名会在拉列表时一次性回填（不会覆盖用户手工名；**V0.6.13** 起回填持实例锁并重读 manifest，避免覆盖并发 start/stop 状态）。
* **`?token=` 查询参数**：有意保留以便新标签带入鉴权；会进入浏览器历史 / Referer / 反代 access log。日常 API 请优先用 Header。详见 [管理页](manager-page.md#鉴权)。
* **并发写入**：registry 用 SQLite WAL + 连接级锁，适合单机管理页并发；
  不适合多进程/多机水平扩展。
* **实时推送**：无 WebSocket / SSE，前端通过轮询刷新状态。
* **国际化**：前端仅中文。

## 安全

* **多租户隔离**：不支持。所有实例共享同一 Docker daemon 与主机内核。
* **网络隔离**：默认 bridge 网络，实例间默认可通信（V1 未启用自定义网络隔离）。
* **镜像签名**：基线镜像来自 Docker Hub，不做签名/校验和验证。
* **审计日志留存**：安全发现写入事件表与日志，无独立审计后台或告警通道。
* **资源限额强度**：Docker 的 memory/cpu 限制为软约束（cgroup），不防恶意 fork bomb 级别的滥用。

## 数据与备份

* **自动备份**：不提供。备份需用户自行打包工作区（见 [FAQ](faq.md#如何备份)）。
* **registry 迁移**：SQLite 单文件，可整体复制；但跨架构/跨 Docker 版本时不保证容器配置兼容。
* **历史版本与回滚（S3-01 / DEV-157，V0.9.4 起）**：源码目录一个实例一份 `current/`；容器实例支持保留构建镜像与生成配置留档（`lwa versions <id>` / `lwa rollback <id>` / 管理页「版本」面板），但**不回滚 `data/` 业务数据**（如 SQLite），也不支持跨实例多版本并行共存。静态实例无容器镜像留档。

## CLI 与自动化

* **批量操作**：无通用批量 start/stop；需借助 shell 循环或管理页 API。**例外**：`lwa remove --redundant` 与管理页「批量删除冗余」可按 zip 指纹批量清理冗余实例（IMP-012 / IMP-019）。携带独立配置（路径别名 / buildEnv）的冗余实例默认跳过，需 `--allow-config-loss` 才会删除（issue #31）。
* **更新停机时间**：不支持多实例蓝绿部署或零停机滚动发布。运行中容器的 `rebuild` 默认采用「先建后换」（构建并验证新容器通过后再停用并替换旧版本，失败时提供恢复与补偿），但切换瞬间仍有短暂连接中断；静态实例重建在端口复用时同样存在服务短暂交接。
* **CI/CD 集成**：无原生 webhook 触发器；可通过 inbox/ + daemon 或 API 自行实现。

## 大模型 Skills

* 当前内置的 **20** 个 SKILL.md 覆盖常见场景，但**不保证**特定 AI 工具能正确消费；
  Skills 是提示工程资产，效果取决于模型与上下文窗口。
* Skills 不会自动执行带副作用的操作，所有变更需人工确认。
* Full Profile / 宿主机装配排障优先走 [`lwa-setup-host-environment`](../src/local_webpage_access/skills/lwa-setup-host-environment/SKILL.md) 与 FAQ。
* Skills 总览见 [`skills/README.md`](../src/local_webpage_access/skills/README.md)。

## 升级路径

* **旧工作区升级到 visibility v1（schema v8 → v9）**：提供整套迁移工具，但不会自动迁移旧工作区。先备份工作区并执行只读 `lwa workspace visibility-migrate-preview --json`，核对项目清单、阻断项与替代入口，再用 `lwa workspace visibility-migrate-apply --preview-digest <digest> --backup-confirmed --json` 整套切换；存在旧别名/外部代理依赖或来源身份未知时需按提示人工核实后追加对应条件确认参数；中断/失败用 `visibility-migrate-restore --confirm-old-ports-reopen` 整套恢复（先停新版服务，两代服务不混跑）。
* **备份与降级限制**：升级后 SQLite 已升至 v9，旧版 LWA 不能读取；降级必须恢复升级前备份，不能只切回旧代码。迁移工具不托管外部代理配置，也不验证外部映射是否清理；恢复旧快照会重新打开旧端口，须在维护窗口确认外部可达性。

## 一键更新通道（IMP-063 / V0.8.0）

* **仅 fast-forward**：`lwa update` 的源码阶段只做 `git merge --ff-only <固定候选 OID>`。tracked 文件有本地修改、与远端分叉、仓库状态无法读取（`git_status_unknown`，含 git status 超时/非零或 HEAD 读取失败）、detached HEAD、浅克隆历史不足时**拒绝快进**（工作树零改动，结构化 `errorKind` + 下一步指引）；上述源码拒绝会在 `pip install` 与 Runtime 重启**之前**整体失败返回（不会出现「被拒后仍安装/重启」），只有明确的网络拉取失败才降级 warning 并继续本地刷新，显式 `--no-pull` 仍保留纯本地刷新能力；不做 merge/rebase/reset/stash 代操作，无 `--force` 类破坏性旗标。
* **`--ref` 仅接受远端分支**（MVP）：不接受 tag / 任意 commit；tag 化发布体系成熟后再议。
* **无 upstream 时须显式给全目标**：必须同时提供 `--remote <name>` 与 `--ref <branch>`，只给其一报 `target_incomplete`。
* **`--skip-pip` 门禁**：检测到落后（behind）又传 `--skip-pip` 会在快进前拒绝（`skip_pip_conflict`，报告保留 pip skipped 步骤且不进入 Runtime）；`--no-pull --skip-pip`、已是最新 + `--skip-pip`、fetch warning + `--skip-pip` 保留旧语义。
* **fetch 失败是降级不是故障**：断网/代理/凭据问题 → `sourceUpdate warning`，以本地代码完成 Runtime 刷新（离线可用）；本地检查失败（dirty/diverged/`git_status_unknown`）不是网络降级，会立即失败且不执行 pip/Runtime；代理与凭据沿用 git 自身机制（`https_proxy` / credential helper / SSH remote），lwa 不内置代理配置、不存 token。
* **非 git 克隆安装**（如 release zip 解包）：`sourceUpdate skipped` 并提示迁移到 clone + `pip install -e .`，不会自动 clone。
* **并发互斥**：可变更的 update 全程持 repo（git common-dir）+ workspace 双锁（固定顺序）；两个 update 并发时后者 fail-fast 报「更新锁被占用」。会 fetch 的 `--check` 也取 repo 锁；`--dry-run` 严格零写入（不联网、不 fetch、不取锁，数据标 `fresh=false`）。
* **不自动回滚**：快进后 pip/接力失败只在报告中给人工恢复链（`git status` 复查 → 干净时 `git reset --keep <oldHead>` → 重跑 `lwa update`）。缺 pip 模块时须先用同一解释器 `-m ensurepip --upgrade`，再 `-m pip install -e <仓库路径>`，最后才重跑 `lwa update`（避免新源码启动期依赖缺失导致 CLI 无法启动）。
* **服务拉起边界（IMP-059）**：仅当 `run/*.json` 持久化 `enabled=true`（含 config 交叉校验）的自有服务会被 update 拉起；`--no-reconcile` 回到纯观察态。裸进程模式（无自启单元）重启后仍不会自动恢复——靠 `lwa doctor` 的 `restart_resilience` WARN（IMP-060）与 IMP-061 引导收敛。

## 服务意图与启动失败观测（IMP-064 / V0.8.9）

* **存量污染不自动翻回**：IMP-064 之前失败路径写下的 `run/*.json enabled=false`（无
  `last_start_error`）与真·用户 off 无法区分，读侧按 disabled 处理，不自动改回 true；
  恢复靠用户 `lwa <svc> on`。禁止用「有 pid 残留就当失败」的启发式翻意图。
* **熔断只拦 update 自动拉起**：连续 ≥3 次失败/24h 内跳过 reconcile 拉起；手动
  `lwa <svc> on` 不受限（失败照常计数）；不约束监督器 KeepAlive / JobRestart。
* **联动启动需显式意图**：`lwa init` / `lwa manager on` 不再联动拉起从未表达过意图的
  Caddy 网关（`run/gateway.json` 缺失或 enabled=false 均跳过）；首次启用需
  `lwa gateway on` 或安装自启单元。
* **schema 兼容**：`last_start_error` / `consecutive_start_failures` 为增量字段，旧状态
  文件读默认值（None/0），无迁移步骤。

## pip 构建源链（V0.8.9 / issue #18）

* **`||` 切源只覆盖硬故障**：主源慢但能通时（如镜像对大包限速）pip 会在主源上
  耗完重试与下载，不会切走——需换主源（`buildMirrors.pip`）或走代理；
  `pipRetries` / `pipTimeout` 只封死连接假死窗口，不限制单包总耗时。
* **镜像源缓存未命中**：实测国内镜像的响应头使 pip HTTP 缓存不落盘，requirements
  任何变更都会全量重新下载（BuildKit `/root/.cache/pip` 挂载在位也不改变该行为）。
* uv / pipenv 项目同样走源链（`UV_DEFAULT_INDEX` / `PIPENV_PYPI_MIRROR` 逐源 `||`）。

## apt 构建源链（issue #34 / #35）

* **`||` 切源默认只覆盖硬故障**：主源慢但能通时不会切走；`aptRetries` / `aptTimeout`
  只缩短假死窗口。阿里云个别大包（如 `libllvm19`）connection failed 时依赖 fallback。
* **`aptBudget`（可选，默认关闭）**：给每个源候选一个 update + 下载的总时间预算，到点终止该源并
  切下一个。预算过小会把「慢但正常」的下载也判死，所有源都超时则构建失败；它不限制随后离线执行的
  dpkg 安装。需要容器内有 coreutils `timeout`（Debian 系 Python 镜像自带）。
* **Docker Desktop VM 内存**：长 apt 下载 + 解包会把构建容器顶到 OOM；这不是宿主
  `lwa doctor` 内存检查能单独覆盖的，需在 Desktop 设置里加内存，并保持 `buildConcurrency: 1`。
* **`buildHooks` 含 apt-get**：钩子原样写入 Dockerfile，**不会**自动注入 apt 镜像。
  系统包请迁到 `systemDeps`（`lwa configure <id> --system-deps ffmpeg`），以便切源、
  重试与层缓存命中。旧 hook 示例：删掉 `apt-get install … ffmpeg`，改配 `systemDeps: [ffmpeg]`。
* **旧版产物拷贝钩子**（issue #141）：V0.9.2 起模板把前端产物落到后端 `static/` 且不
  `rm -rf`。issue #47 文档化的 `rm -rf /app/static && … cp frontend/dist` 仍会按原样执行，
  从而删掉后端自有 static 文件。重建前会拒绝并提示
  `lwa configure <id> --clear-build-hooks`；`lwa doctor` 的 `build_hooks_artifact_conflict`
  同样告警。确认风险后可用 `lwa rebuild --force`。LWA 不自动清空用户钩子。
* **Node / Alpine 的 `systemDeps`**：以 `apk add --no-cache` 插在依赖安装层之前，
  没有 apt 切源、重试和 cache mount。`buildHooks` 在 npm 安装之后，不能用来补安装期缺失的编译工具。

* **导入预览（#30）**：`lwa import --dry-run` 仅支持带 `--update <id>` 的原地更新。全新 zip、folder、git 导入传该选项会在打开工作区/下载前以退出码 2 拒绝，不会静默执行真实导入。
* **构建环境**：`buildEnv` / `buildBaseFromAlias` 用于宿主前端安装/构建命令，容器实例则经 Docker `ARG`/`ENV` 与 Compose `build.args` **字面值**注入（issue #39；不写入 `docker/.env`，也不能用 `HOST_PORT` 等管理键覆盖 LWA 分配的端口）。这不是容器**运行期**环境（运行期仍用 `docker/.env` / `.env.local`）。Vite 项目须主动读取 `VITE_BASE`；Python 模板不执行 `entry.build`，非 Django 的预编译 `backend/static` 需在含 `frontend/` 的源码上用 `hostBuild` 或 `buildHooks` 显式构建。别名跟随仅在下次构建生效，不会自动重构建或改写源码。手改 `entry.build --base` 不属于重扫保留清单，请优先使用 `lwa configure` 的持久配置。`buildBaseFromAlias` 同时注入 `VITE_BASE` / `BASE_URL` / `PUBLIC_URL` 三个同值键：Vite 版本间默认读取的键不同（如 IT-Tools 读 `BASE_URL`），只读其中任一键的项目都能生效，三键同值不冲突（BUG-985）。宿主 Node 安装按 lockfile 选择 npm/pnpm/yarn/bun，缓存在工作区 `run/pkg-cache/`（不随 `current/` 重建丢失）。`hostBuildTimeout` 默认 1800 秒（monorepo 首次 install 下限同样 1800）。构建日志按 attempt 分段追加，不截断已有轮转。bun monorepo 若被判 pending/STATIC，失败原因是工具链/形态缺口，不是 Dockerfile 语法。
* **Django 静态资源自动配方（BUG-997 / #149）**：Python 容器仅在契约完整时自动执行前端构建与静态收集——根构建目录有 `manage.py`、根 `package.json` 含非空 `build` 脚本、使用 npm（`package-lock.json` / `npm-shrinkwrap.json`，不自动支持 pnpm/yarn）、所选 `DJANGO_SETTINGS_MODULE` 经 `from … import *` 链可达的文件声明了 `STATIC_ROOT`、且能唯一推断 `wsgi.py`。满足时镜像执行 `npm run build` → `python manage.py collectstatic --noinput`（uv 项目依赖装在项目 venv，此步改经 `uv run --no-sync --no-dev` 进入同一 venv，与 CMD 口径一致），Gunicorn 目标改为平台生成的 `lwa_static_wsgi:application`（只读服务 `STATIC_ROOT`，路径做 realpath 包含校验，拒绝目录穿越与符号链接逃逸；运行期 `STATIC_ROOT` 为空或相对路径时静态托管整体停用、请求交回 Django，不会退化成服务应用目录，BUG-1001），随后 `npm prune --omit=dev --no-audit --no-fund`（不发起在线 audit）；迁移、preStart 与其余启动链不变。契约不全（含 `wsgi.py` 多候选或缺失，BUG-1002）**整体跳过**——不执行 `npm run build` 与 collectstatic，只在 Dockerfile 留注释，不冒险执行任意脚本——请用 `buildHooks` 或 `hostBuild` 显式处理。`STATIC_URL` 为空白、根路径或外部/CDN URL 时不启用本地拦截，动态请求交回 Django。helper 仅在安全审计通过后写入，并纳入生成物快照、版本恢复及构建指纹；不含 helper 的历史快照仍兼容。该包装只服务 Django `STATIC_ROOT`；Linkding 等把用户上传图标放在 `data/favicons` 的额外静态映射不在自动范围内。
* **宿主预构建（DEV-170 / #61 阶段二）**：`hostBuild` 或同义字段 `preSync`（两者互斥，仅 docker-compose 容器实例；拒绝换行/NUL）配置的是**宿主 shell 命令**，在显式 `lwa rebuild --sync`、`lwa import --update` 或管理 API / Agent 源码更新触发的重建时，容器镜像构建之前，于 `apps/<id>/current/`（同步后的源码根，不是 `sourceSubdir`）执行一次。命令继承宿主环境，并叠加工作区 `buildProxy`、实例 `buildEnv`、别名跟随生成的 `VITE_BASE`/`BASE_URL`/`PUBLIC_URL` 与工作区包缓存；超时用 `hostBuildTimeout`，日志写入实例 `logs/build.log`。命令失败或超时发生在旧容器停止之前，因此旧服务继续运行（失败保旧）；没有待处理标记的普通 `rebuild` 不会执行命令；有标记时，手动 `start` / `rebuild`（含管理页重建）会先执行预构建。`restart` 遇到标记时提示先 start/rebuild；daemon 自愈既不执行命令，也不部署尚缺预构建的产物。**重试**（BUG-1003）：有预构建配置的源码更新会与新源码哈希一起在 manifest 记 `hostBuildPending`（即使导入后尚未进入重建就中断，同包仍能重试）；显式预构建入口也会在执行前补记，写盘失败即中止，预构建或随后的镜像构建失败时标记保留——zip 实例用**同一 zip** 重新 `lwa import --update` 即可完整重试（不再被「zip 未变化」短路），folder/git 也可重试同一更新入口；手动 start/rebuild 可继续 STOPPED 实例或 `--no-restart` 更新留下的任务。设置或变更生效命令会置待处理标记，清空命令会清标记，相同命令不重复置位；只有预构建与容器重建都成功才清除执行中的标记。这是管理员显式授权的本地命令执行能力，不从 ZIP 或源码推导。
* **宿主预构建与路径别名**：已配置 `hostBuild` / `preSync` 的容器，若启用别名 base 跟随（或显式设置对应 `buildEnv`），且新源码可确认是 Vite 源入口，更新不会再把 `/src/main.*` 误当成生产资源而拒绝；构建完成后仍检查实际别名入口。此豁免不适用于包含 `/assets/` 绝对路径的预构建产物、混合加载路径或无法确认的源码。确知构建会修正这些路径时，可显式用 `rebuild --sync --ignore-alias-guard` 同时跳过同步前与重建后的守卫；该选项记录审计，默认不启用。
* **宿主备选 Node 工具链（DEV-171 / #153）**：`local-web.yml` 的 `nodeFallbackPaths` 接受 Node **可执行文件绝对路径**列表，文件名必须为 `node`，例如 `/usr/local/opt/node@22/bin/node`。默认 Node 已满足项目 `engines.node` 时不切换；失配时逐个执行候选 `node --version`，选择最高兼容版本，并把其父目录前置到该项目安装、宿主前端 build 与 `hostBuild`/`preSync` 的 `PATH`，不改变系统默认 Node 或其他项目。候选不存在、不可执行、版本不可读或均不兼容时不静默忽略，已知默认 Node 失配时，前端构建与 `hostBuild`/`preSync` 均在执行前阻断，只有显式 `nodeEnginesIgnore: true` 才允许继续；该开关不覆盖已找到的兼容备选，自定义预构建命令保持原样，不自动拼接包管理器忽略参数。LWA 不自动安装 Node，也不修改 nvm/fnm 的全局版本；容器镜像选择保持独立。
* **Node 容器镜像选择**：pnpm 安装命令按版本感知生成——`packageManager` 声明优先（剥离 corepack `+sha512` 后缀），无声明时按 `pnpm-lock.yaml` 的 `lockfileVersion` 精确映射生成该锁的 pnpm 世代末版：5.0~5.3 钉 pnpm 6（`6.35.1`）、5.4 钉 pnpm 7（`7.33.7`）、6.0 钉 pnpm 8（`8.15.9`）；`>=9`（corepack 默认 pnpm 可读）、不可读或 `<5`（无可靠映射）保持现状不钉。统一钉 8 对 5.3/5.4 锁会报 `ERR_PNPM_FROZEN_LOCKFILE_WITH_OUTDATED_LOCKFILE`（BUG-966/CHK-485）；钉版形式始终带 `corepack enable &&` 前缀以保证镜像内生成 pnpm shim（BUG-984）。`engines.node` 判定用真实完整版本与区间交集：默认镜像精确版本（如 24.22.1）不满足但与默认 major 线或 22/20/18 线有交集时自动选镜像——交集在线内有上界钉次版本标签（`>=24.0.0 <24.10.0` → `node:24.9-alpine`），延伸到线尾用 moving tag（`>=22.12.0 <23` → `node:22-alpine`）；均无交集保持默认镜像并告警，容器内 engines 校验如实失败（BUG-967）。**宿主构建的 engines 失配默认明确阻断**（不默认忽略）：报错提示兼容 Node 版本，或显式在 `local-web.yml` 设 `nodeEnginesIgnore: true` 后才受控忽略（yarn 1 追加 `--ignore-engines`；pnpm 解除项目 `engine-strict=true`；过旧 Node 缺真实 API 的风险自担）；容器构建不受该开关影响。**Yarn berry（≥2，存在 `.yarn/releases/` 或 yarn.lock 含 `__metadata`）项目在 Node 24 镜像内 fetch 阶段存在上游确定性崩溃**（`The onCancel handler was attached after the promise settled`，yarn/Node24 兼容问题，同源码同锁在 node:22 下通过）：engines 未排除 22 时自动改用 `node:22-alpine`（BUG-987）；若项目 engines 显式排除 22（如 `>=24`），构建仍会失败，需等待上游修复或放宽 engines。依赖中含原生编译包（`sqlite3`、`bcrypt`、`node-sass`、`canvas`、`grpc` 等 node-gyp 类）时自动在镜像依赖层补 `python3`/`make`/`g++`（BUG-986）；识别基于包名边界匹配，`sqlite3-cli` 这类名称相近但非原生编译的包不误判。alpine 的 apk 层默认把仓库主机替换为 `buildMirrors.apkMirror`（china 预置 = 阿里云，`preset: none`/`enabled: false` 不替换；非法主机名不注入）——官方 dl-cdn 在慢网络宿主上确定性撞构建超时（BUG-988）；容器构建超时默认 1800 秒，可用 `local-web.yml` 的 `buildTimeout`（60~21600）调高，与 `hostBuildTimeout` 解耦。
* **冗余清理**：运行中、期望运行、构建/排队/验证/取消中等过渡态以及配置不可读的实例始终跳过，`allowConfigLoss` 和 `force` 不绕过这条保护。请先停止，或明确选择单实例删除；`redundancyAcknowledged` 实例不会进入冗余候选。

## 可见范围首版已知限制

- **builtin 受限**：`builtin` 仅本机回环静态预览，不支持路径别名、内部 HTTPS、LAN/Tailscale 或公网专用入口；需要远程/公网入口请安装并启用 Caddy。
- **管理面无公网选项**：管理面只支持 `local` / `lan` / `tailscale`，不提供 `public` 管理路由。
- **不检测上层代理**：LWA 不探测、不登记代理/域名/隧道/凭据，也不验证外部网络可达性；`loopback` 回源地址不是互联网链接，`direct` 监听不代表公网必达。
- **无自动公网 DNS/证书**：不接管 80/443、DNS、防火墙、SSH 或 Tailscale 策略；公开前自检中的未知项保持 `unknown`，不会默认通过。
- **IPv6 与双栈**：授权 IPv4 LAN 不会隐式增加 IPv6 监听；实际双栈环境仍按显式地址族设置。
- **Tailscale 证据**：无法确认本机路径/地址归属或处于离线/地址变化时按失败关闭处理，不回退为全网开放；受限平台/用户态环境可能无法启用。
- **WSL/Windows 跨边界**：经 NAT/转发后来源不可确认时不会获得本机豁免，也不会新增全网转发；相关实机验证需按环境矩阵单独留证。
- **旧工作区迁移**：不会自动迁移旧工作区；迁移前需只读预览、备份确认；整体恢复需明确确认重开旧端口且不自动启动旧服务。
- **外部代理/隧道/公网观察点**：项目不修改外部基础设施；真实 LAN 设备、独立 Tailscale 设备、VPS、外部 Caddy、隧道与公网观察点需在受控验收环境单独复核，未验平台不视为已支持。

### 可见范围首版支持范围与确认延期（2026-12-20）

本次可见范围首版只把已取得本地自动化与真实/隔离环境证据的路径列入支持范围；其余能力与平台**明确确认为延期**，不作为首版已支持声明，也不得在发布说明中互相代签。

- **支持的平台与路径**：macOS 14+（本机 macOS 27.4 arm64 实测）支持管理面 `local`/`lan`/`tailscale`（远程为内部 HTTPS + 受信 CA + token）、实例私网 `lan`/`tailscale`、公网 `loopback` + 运维外部代理、Docker 端口映射残留检查；Ubuntu 24.04 LTS 支持 Tailscale 路径（平台实采证据见 `tests/fixtures/visibility_samples/tailscale-platforms.json`）；其他 Linux 发行版（如 Debian 13、Fedora、Ubuntu 非 24.04）及 Windows/WSL2 未取得对应可见范围实机平台报告，不作为首版支持平台。
- **公网接入方式**：首版实机签收范围为 `loopback` 专用回源 + 上层代理（如外部 Caddy，可独立域名/路径映射）；`direct` 模式已实现并通过本地/隔离网关测试，但真实公网直连外部正向观察因测试环境无公网入站端口而**确认延期**，首版不宣称“公网 direct 已实机验收”。第三方隧道（如 Funnel/自备隧道）另立候选，**确认延期**，不宣称支持任何隧道平台。
- **明确确认延期的能力（共 18 项场景）**：真实宿主机重启/自启复核、冷启动/断网/自动更新后清理、双栈 IPv4/IPv6 LAN 与 Docker 双栈/失败注入、真实 Tailscale 离线/恢复/地址漂移、Windows/WSL2、Tailscale user-space/容器及其他发行版、公网 direct 真实外部正向、第三方隧道、跨盘/跨机迁移与恢复（IMP-042.b）、第二台独立未授权 LAN 子网设备、真实网关重载失败浏览器提示、受控上传超限/限速样本、一次性干净主机安装器、含真实 Docker/外部代理的旧工作区整体升级演练、真实容器回滚/在途长连接/外部缓存观察，以及跨平台实机报告矩阵。
- **仍按失败关闭处理的边界**：未验证的 Tailscale 平台/路径（WSL2、user-space、容器、非 Ubuntu 24.04 Linux）继续拒绝；管理面无 `public`；`builtin` 仍仅本机受限预览；`staticRateLimit` 默认关闭，不宣称已限速或外部代理已鉴权；IPv4 LAN 授权不隐式增加 IPv6 监听；LWA 不清理外部代理、CDN、浏览器缓存或终止既有长连接。
- **复评方式**：延期项取得独立真实证据后，须同步更新 `tests/fixtures/visibility_samples/first-release-scope.json`、本文件与发布/验收清单；不同平台、不同隧道不得互相代签。
