<a id="english"></a>
<h1>
  <img src="src/local_webpage_access/manager_static/logo.svg" alt="LWA" width="48" height="48" align="absmiddle">
  Local Webpage Access (<code>lwa</code>)
</h1>

**Deploy local web projects safely: loopback by default, with opt-in LAN, Tailscale, or public entries.**

Import a zip, a local folder, or a GitHub repository. LWA detects the project, prepares its runtime, assigns a port, and gives you a local URL. Each app stays loopback-only until you explicitly grant a private (LAN/Tailscale) or public visibility scope. Designed for home servers, personal tools, and demos on 4–8 GB hosts; resource needs depend on the application.

**English** · [中文](#中文文档)

[Projects](#supported-projects) · [Features](#features) · [Quick start](#quick-start) · [Documentation](#documentation)

![LWA Web Manager](docs/images/lwa-manager.png)

## Supported projects

| Project | How LWA runs it |
| --- | --- |
| Static HTML | Serve through Caddy or the built-in static server |
| Frontend projects such as Vite, React, Vue, Svelte, and Astro | Install dependencies, build, and serve the output |
| Node.js / Python backends and SQLite full-stack apps | Generate a Dockerfile and Compose configuration, then run in containers |

Projects LWA cannot identify remain `pending` until you confirm or correct their configuration. Backend hosting requires Docker; network databases and complex multi-service deployments need project-specific setup. See [supported layouts and limits](docs/known-limitations.md).

## Features

- **Import and update in place.** Copy from zip, folder, or GitHub sources without running inside your original source tree. Updates retain the instance ID, registered port, alias, and persistent data directory.
- **Choose how to access each app.** Apps listen on loopback by default. Grant LAN or Tailscale per instance (Caddy path alias or dedicated restricted gateway port), and explicitly authorize public `direct` or `loopback` entries per app with preview and confirmation. Optional internal HTTPS uses Caddy's internal CA and requires clients to trust the CA root certificate.
- **Control builds and releases.** Queue or cancel builds, customize build variables and hooks, and retain container image versions for rollback. Running container rebuilds default to building before stopping the old version, with failure recovery.
- **Keep application data separate.** Managed data mounts preserve files across rebuilds, including detected Flask instance SQLite directories. Container image rollback does not restore database contents.
- **Manage from one place.** Use the CLI or web manager for lifecycle actions, logs, resource usage, pageviews, and operation history. The inbox daemon handles zip imports and recovery; systemd / launchd support autostart.
- **Connect local AI assistants.** Authenticated HTTP APIs and a stdio MCP server support deployment plans, operation tracking, and lifecycle control. Agent access currently requires loopback and a valid token.

## Quick start

### 1. Install LWA

LWA needs **Python 3.13+**, which many systems do not ship (Ubuntu 22.04 has 3.10, Debian 12 has 3.11). Install an isolated CPython with [uv](https://docs.astral.sh/uv/) instead of touching the system Python. From a local checkout:

```bash
# 1. uv (Astral's official installer; downloading and reviewing it first works too)
curl -LsSf https://astral.sh/uv/install.sh | sh
#    The installer drops uv in ~/.local/bin. If this shell cannot find `uv`, run
#    `source "$HOME/.local/bin/env"` (or call ~/.local/bin/uv directly).

# 2. Isolated CPython 3.13 + venv. --python pins the version (a .python-version file
#    or a newer system interpreter would otherwise win); --seed is required, because
#    without it the venv has no pip module
uv python install 3.13
uv venv --seed --python 3.13 .venv

# 3. Prove the pip chain inside the venv
.venv/bin/python --version
.venv/bin/python -m pip --version

# 4. Install LWA through the venv's absolute entry (never assume PATH was refreshed)
.venv/bin/python -m pip install -e .
.venv/bin/lwa setup

# 5. Keep lwa on PATH after changing to the workspace directory
source .venv/bin/activate
```

`--python 3.13` keeps the venv on the interpreter you asked for; `--seed` matters for upgrades: `lwa update` installs the new version with the running interpreter's `-m pip`, so a venv without pip breaks the update halfway. Keep this venv activated for the commands below; in a new shell, run `source /absolute/path/to/repository/.venv/bin/activate` first (autostart units and `lwa update` resolve the same interpreter).

If your distribution's own `python3` is already ≥ 3.13 (Ubuntu 24.10+, Debian 13+, Fedora 41+), skip uv entirely: `sudo apt install python3-venv python3-pip` (or `sudo dnf install python3-pip`), then `python3 -V` and `python3 -m venv .venv`. The advice never names a minor version, because each release ships a different default — Ubuntu 24.04 has 3.12, 26.04 has 3.14. On distros older than that (Ubuntu 22.04/24.04, Debian 12, Fedora 40) the repos simply cannot provide 3.13, so `apt/dnf install python3.13` fails there.

`lwa setup` checks host tools and reports missing dependencies. Containers require **Docker 29.0.0+** and **Compose 2.40.2+**; Caddy **2.10.0+** enables path aliases and HTTPS (secure version **2.11.9+** recommended). Frontend builds also need the project's Node.js/package-manager toolchain.

Supported hosts: **Ubuntu LTS 22.04 / 24.04 / 26.04, Debian 12 / 13, Fedora 43 / 44, WSL2 with supported Linux distributions, and macOS 14+**. Native Windows and WSL1 are unsupported. See [platform requirements and WSL2 preparation](docs/known-limitations.md).

### 2. Create a workspace

```bash
lwa init --workspace ~/lwa-workspace
cd ~/lwa-workspace
```

The workspace holds imported projects, configuration, data, and logs. Keep it on the Linux filesystem when using WSL2. For automated Docker/Caddy installation and readiness checks, run `lwa setup --full --yes` inside this initialized workspace; see the [setup guide](docs/operations-playbook.md).

### 3. Import and start a project

```bash
lwa import /absolute/path/my-site.zip --name my-site
lwa start my-site
lwa status my-site
```

Replace the zip path with your file. Use the instance ID printed by import if it differs from `my-site`. A new workspace defaults to loopback-only management and an empty application private scope, so importing/starting a project does **not** authorize LAN access: the address printed by `lwa start` is the local application backend, not a LAN gateway entry. To share an app on the LAN, explicitly grant a private scope and check the effective gateway entry, for example preview `lwa access set my-site --private lan --lan-network 192.168.1.0/24 --preview --json`, confirm with the same target parameters plus `--preview-digest <digest> --confirm`, then inspect `lwa access show my-site --json` (a working Caddy gateway is required; run `lwa gateway on` if needed). Under WSL2 NAT mode the LAN address is only reachable from the Windows host until port forwarding is configured on Windows. Firewall and WSL2 networking guidance is in the [access checklist](docs/known-limitations.md#lan-访问与防火墙).

Other import sources:

```bash
lwa import --from-dir /absolute/path/my-project
lwa import --from-git https://github.com/owner/repo
```

### 4. Open the web manager

```bash
lwa manager on
```

With default new-workspace settings, the manager listens only on host loopback **http://127.0.0.1:17800/** (read-only loopback requests do not require a token; all write API requests require the current token via `lwa manager token`). Remote LAN or Tailscale access requires explicitly authorizing the management scope, enabling internal HTTPS, and presenting the token. See [manager access and authentication](docs/manager-page.md).

## Everyday operations

Run these inside the workspace, or prefix a command with `lwa --workspace /absolute/path/to/workspace`.

| Task | Command |
| --- | --- |
| List apps / inspect one app | `lwa list` / `lwa status my-site` |
| Stop / start / restart | `lwa stop my-site` / `lwa start my-site` / `lwa restart my-site` |
| Update a zip-based app | `lwa import /absolute/path/new.zip --update my-site` |
| Sync a linked folder/GitHub source and rebuild | `lwa rebuild my-site --sync` |
| Inspect or change the LAN address policy | `lwa access lan show` / `lwa access lan set <IP>` / `lwa access lan auto` |
| Read logs / diagnose problems | `lwa logs my-site` / `lwa doctor my-site` |
| Review retained container versions / roll back | `lwa versions my-site` / `lwa rollback my-site` |
| Watch the workspace inbox / install autostart | `lwa daemon on` / `lwa autostart install` |

Use `lwa <command> --help` for options. The [CLI reference](docs/cli-reference.md) covers aliases, instance settings, probes, gateway control, workspace moves, and LWA updates.

## Configuration and boundaries

Workspace settings live in `local-web.yml`; per-app settings live in `apps/<id>/local-web.json` and can be managed with `lwa configure`. Store databases and uploads in persistent mounts: files elsewhere in a container can disappear when it is replaced. See [workspace and data layout](docs/runtime-workspace.md).

Only deploy projects you trust. Import checks and generated Docker/Compose audits catch risky patterns; they are not a sandbox for untrusted code. Management and app backends are loopback-only by default. The management plane has no `public` scope; only an app instance can be explicitly authorized for a public `direct` listener or a `loopback` origin entry. LWA does not manage external proxies, DNS, certificates, or firewalls. The Agent/MCP channel is local loopback only; remote or public Agent access is not provided. See [security boundaries](docs/security-boundary.md), [known limitations](docs/known-limitations.md), and [HTTPS setup](docs/https.md).

## Documentation

| Topic | Guide |
| --- | --- |
| Commands and instance configuration | [CLI reference](docs/cli-reference.md) |
| Setup and daily operation | [Operations playbook](docs/operations-playbook.md) · [Autostart](docs/autostart.md) |
| Troubleshooting and supported deployments | [FAQ](docs/faq.md) · [Known limitations](docs/known-limitations.md) |
| Workspace, data, and relocation | [Workspace layout](docs/runtime-workspace.md) · [Relocation](docs/workspace-rename.md) |
| Manager and AI assistants | [Manager/API](docs/manager-page.md) · [Agent/MCP guide](docs/agent-guide.md) · [Skills](src/local_webpage_access/skills/README.md) |
| Access protection | [Security boundaries](docs/security-boundary.md) · [HTTPS](docs/https.md) |
| Testing and release | [Testing](docs/testing.md) · [Release checklist](docs/release-checklist.md) · [Acceptance checklist](docs/acceptance-checklist.md) |

## Development

From the repository root, with the virtual environment active:

```bash
python -m pip install -e ".[dev,mcp]"
bash tests/gate.sh
```

Code lives in `src/local_webpage_access/`, tests in `tests/`. Real Docker integration tests require `LWA_RUN_DOCKER_TESTS=1`; see [testing](docs/testing.md). Maintainer work is tracked in [task-list.md](task-list.md).

## License

[MIT](LICENSE).

---

# 中文文档

**把本地网页项目安全部署到本机；默认仅回环，按需显式开放局域网、Tailscale 或公网入口。**

导入 zip、本机文件夹或 GitHub 仓库，LWA 自动识别项目、准备运行环境、分配端口，并提供本机访问地址。应用默认仅回环可访问；只有显式授权后才会开放私网（LAN/Tailscale）或公网入口。适合 4–8 GB 家庭服务器上的个人工具和演示项目，实际资源需求取决于应用。

[English](#english) · **中文**

[支持的项目](#支持的项目) · [核心功能](#核心功能) · [快速开始](#快速开始) · [文档导航](#文档导航)

![LWA 管理页](docs/images/lwa-manager.png)

## 支持的项目

| 项目类型 | 托管方式 |
| --- | --- |
| 纯静态 HTML | 通过 Caddy 或内置静态服务直接托管 |
| Vite、React、Vue、Svelte、Astro 等前端项目 | 安装依赖、构建，再托管产物 |
| Node.js / Python 后端、含 SQLite 的全栈应用 | 自动生成 Dockerfile 与 Compose 配置，在容器中运行 |

无法识别的项目保持 `pending`，需要确认或修正配置后再启动。后端托管依赖 Docker；网络数据库和复杂多服务部署需要按项目配置。详见[项目布局与限制](docs/known-limitations.md)。

## 核心功能

- **导入与原地更新。** 支持 zip、文件夹和 GitHub 源，复制到工作区运行，不在原始源码目录中就地部署。更新保留实例 ID、登记端口、别名和持久化数据目录。
- **按实例控制访问范围。** 应用默认仅回环监听；可逐实例显式授权 LAN 或 Tailscale（Caddy 路径别名或专用受限网关端口），公网入口须显式选择 `direct` 监听或 `loopback` 回源并经预览确认。可选内部 HTTPS 使用 Caddy 内部 CA，客户端需要信任 CA 根证书。
- **构建与版本管理。** 支持构建排队、取消、自定义构建变量和钩子，以及容器镜像留档与回滚。运行中的容器默认先构建再停旧版本，并提供失败恢复。
- **应用数据独立保存。** 托管数据挂载在重建时保留文件，也覆盖识别到的 Flask instance SQLite 目录。容器镜像回滚不会回退数据库内容。
- **集中管理与运维。** CLI 和管理页提供启停、日志、资源、浏览量与操作历史。inbox 守护进程负责 zip 自动导入与恢复，支持 systemd / launchd 开机自启。
- **本机 AI 助手接入。** 通过鉴权 HTTP API 和 stdio MCP 服务创建部署计划、跟踪操作、管理实例生命周期。当前 Agent 通道仅允许本机回环访问，并要求有效 token。

## 快速开始

### 1. 安装 LWA

需要 **Python 3.13+**，但不少系统的自带版本更低（Ubuntu 22.04 是 3.10、Debian 12 是 3.11）。这时用 [uv](https://docs.astral.sh/uv/) 装一个**独立的** CPython，不要动系统 Python。在已克隆的本仓库根目录运行：

```bash
# 1. 安装 uv（Astral 官方 installer；也可以先下载审阅再执行）
curl -LsSf https://astral.sh/uv/install.sh | sh
#    installer 默认装到 ~/.local/bin；当前 shell 敲 `uv` 提示找不到时，先执行
#    `source "$HOME/.local/bin/env"`，或直接用 ~/.local/bin/uv

# 2. 装独立 CPython 3.13 并建 venv。--python 钉住版本（否则宿主的 .python-version
#    或更新的系统解释器会抢走选择）；--seed 必带，否则 venv 内没有 pip 模块
uv python install 3.13
uv venv --seed --python 3.13 .venv

# 3. 自证 venv 内的 pip 链
.venv/bin/python --version
.venv/bin/python -m pip --version

# 4. 用 venv 内的绝对入口安装，别假设新 shell 已刷新 PATH
.venv/bin/python -m pip install -e .
.venv/bin/lwa setup

# 5. 激活环境，切换到工作区目录后仍能直接调用 lwa
source .venv/bin/activate
```

`--seed` 关系到后续升级：`lwa update` 用当前解释器的 `-m pip` 装新版，venv 里没有 pip 会让升级停在「代码已快进、环境没跟上」。后续命令请保持这个 venv 处于激活状态；新开 shell 后先执行 `source /absolute/path/to/repository/.venv/bin/activate`（autostart 单元与 `lwa update` 解析的是同一个解释器）。

如果发行版自带的 `python3` 已是 3.13 或更高（Ubuntu 24.10+ / Debian 13+ / Fedora 41+），可以完全跳过 uv：先 `sudo apt install python3-venv python3-pip`（Fedora 是 `sudo dnf install python3-pip`），再 `python3 -V`、`python3 -m venv .venv`。这些命令**不点名具体小版本**，因为每个发行版自带的默认版本不同——Ubuntu 24.04 是 3.12、26.04 是 3.14。更老的发行版（Ubuntu 22.04/24.04、Debian 12、Fedora 40）仓库里拿不到 3.13，`apt/dnf install python3.13` 在那些机器上装不上。

`lwa setup` 检测宿主工具并提示缺失依赖。容器需要 **Docker 29.0.0+**、**Compose 2.40.2+**；路径别名与 HTTPS 需要 **Caddy 2.10.0+**（建议安全版本 **2.11.9+**）。前端构建还需要项目对应的 Node.js 和包管理器工具链。

支持 **Ubuntu LTS 22.04 / 24.04 / 26.04、Debian 12 / 13、Fedora 43 / 44、运行受支持 Linux 发行版的 WSL2，以及 macOS 14+**。不支持 Windows 原生进程和 WSL1。详见[平台要求与 WSL2 准备](docs/known-limitations.md)。

### 2. 创建工作区

```bash
lwa init --workspace ~/lwa-workspace
cd ~/lwa-workspace
```

工作区保存导入的项目、配置、数据和日志。WSL2 下请放在 Linux 文件系统。若需自动安装 Docker/Caddy 并检查运行能力，在这个已初始化的工作区执行 `lwa setup --full --yes`；详见[装配指南](docs/operations-playbook.md)。

### 3. 导入并启动项目

```bash
lwa import /absolute/path/my-site.zip --name my-site
lwa start my-site
lwa status my-site
```

把 zip 路径换成实际文件。若导入结果中的实例 ID 不是 `my-site`，后续命令使用实际 ID。新工作区默认管理面仅本机回环、应用默认私有范围为空，导入并启动不会自动获得 LAN 授权：`lwa start` 输出的本机/后端端口不是局域网网关入口，另一台设备无法直接打开。需要局域网分享时，先显式授权私网范围并核对生效入口，例如先执行 `lwa access set my-site --private lan --lan-network 192.168.1.0/24 --preview --json`，再用同一组目标参数加 `--preview-digest <digest> --confirm` 确认，并用 `lwa access show my-site --json` 查看实际生效入口（需要可用的 Caddy 网关，必要时先执行 `lwa gateway on`）。WSL2 NAT 模式下局域网地址仅 Windows 宿主可达，需先在 Windows 侧配置端口转发。防火墙与 WSL2 网络配置见[访问检查说明](docs/known-limitations.md#lan-访问与防火墙)。

也可从其他来源导入：

```bash
lwa import --from-dir /absolute/path/my-project
lwa import --from-git https://github.com/owner/repo
```

### 4. 打开管理页

```bash
lwa manager on
```

新工作区默认仅在本机回环监听 **http://127.0.0.1:17800/**（本机回环只读免 token，所有写接口仍须携带当前 token，可执行 `lwa manager token` 查看）。如需从局域网或 Tailscale 远程访问管理页，须先显式授权管理面范围并启用内部 HTTPS，且访问时携带当前 token。详见[管理页访问与鉴权](docs/manager-page.md)。

## 常用操作

在工作区内执行以下命令；也可在命令前使用 `lwa --workspace /absolute/path/to/workspace` 指定工作区。

| 任务 | 命令 |
| --- | --- |
| 列出应用 / 查看单个应用 | `lwa list` / `lwa status my-site` |
| 停止 / 启动 / 重启 | `lwa stop my-site` / `lwa start my-site` / `lwa restart my-site` |
| 更新 zip 源应用 | `lwa import /absolute/path/new.zip --update my-site` |
| 同步关联文件夹或 GitHub 源并重建 | `lwa rebuild my-site --sync` |
| 查看或切换 LAN 地址策略 | `lwa access lan show` / `lwa access lan set <IP>` / `lwa access lan auto` |
| 查看日志 / 诊断问题 | `lwa logs my-site` / `lwa doctor my-site` |
| 查看留档容器版本 / 回滚 | `lwa versions my-site` / `lwa rollback my-site` |
| 监听工作区 inbox / 安装自启 | `lwa daemon on` / `lwa autostart install` |

选项说明使用 `lwa <command> --help` 查询。[命令参考](docs/cli-reference.md)覆盖别名、实例配置、探针、网关、工作区迁移和 LWA 自身升级。

## 配置与边界

工作区配置保存在 `local-web.yml`；应用配置保存在 `apps/<id>/local-web.json`，可通过 `lwa configure` 管理。数据库和上传文件应放入持久化挂载，容器内其他位置的文件可能在替换容器时丢失。详见[工作区与数据布局](docs/runtime-workspace.md)。

请只部署可信项目。导入检查和 Docker/Compose 生成审计用于拦截高危模式，不是运行不可信代码的沙箱。管理与应用后端默认仅回环。管理面不提供 `public` 范围；只有应用实例可经显式授权使用公网 `direct` 监听或 `loopback` 回源入口。LWA 不托管外部代理、DNS、证书或防火墙。Agent/MCP 通道仅限本机回环，不提供远程或公网 Agent 接入。详见[安全边界](docs/security-boundary.md)、[已知限制](docs/known-limitations.md)与 [HTTPS 配置](docs/https.md)。

## 文档导航

| 主题 | 文档 |
| --- | --- |
| 命令与实例配置 | [命令参考](docs/cli-reference.md) |
| 装配与日常运维 | [运维手册](docs/operations-playbook.md) · [开机自启](docs/autostart.md) |
| 排障与部署范围 | [FAQ](docs/faq.md) · [已知限制](docs/known-limitations.md) |
| 工作区、数据与迁移 | [工作区布局](docs/runtime-workspace.md) · [迁移手册](docs/workspace-rename.md) |
| 管理页与 AI 助手 | [管理页/API](docs/manager-page.md) · [Agent/MCP 指南](docs/agent-guide.md) · [Skills](src/local_webpage_access/skills/README.md) |
| 访问保护 | [安全边界](docs/security-boundary.md) · [HTTPS](docs/https.md) |
| 测试与发布 | [测试指南](docs/testing.md) · [发布检查](docs/release-checklist.md) · [验收检查](docs/acceptance-checklist.md) |

## 开发

在仓库根目录、已激活虚拟环境的终端运行：

```bash
python -m pip install -e ".[dev,mcp]"
bash tests/gate.sh
```

代码位于 `src/local_webpage_access/`，测试位于 `tests/`。真实 Docker 集成测试需设置 `LWA_RUN_DOCKER_TESTS=1`，详见[测试指南](docs/testing.md)。维护工作记录在 [task-list.md](task-list.md)。

## 许可

[MIT](LICENSE)。

## 网络可见范围（visibility v1）

新建工作区默认仅本机回环可访问（管理面 `local`、应用默认无远程私有范围、公网出口关闭）。
首次安装推荐 Caddy：它提供受工作区隔离的专用网关与内部 HTTPS；`builtin` 仅用于本机回环静态预览，不支持路径别名、内部 HTTPS、LAN/Tailscale 或公网专用入口。缺少 Caddy 时可按安装提示补装，或显式 `--static-gateway builtin` 使用受限备用模式。

- 初始化：`lwa init --management-scope local|lan|tailscale [--management-network 192.168.1.0/24 ...] [--application-default lan --application-default tailscale]`
- 导入：`lwa import app.zip --visibility local|lan|tailscale|lan+tailscale`（拒绝 `public`）
- 管理面：`lwa manager visibility show|set ...` 与 `lwa access show|status|set|revoke|outlet ...`
- 管理页：管理面、应用默认值、公网出口、实例私网、实例公网五处配置均可预览后确认，另有只读风险、复核/受保护恢复与保留释放支持区（第 6 节）。本机读免 token，本机写请求与管理 API 均须携带当前管理 token。

详细命令见 [docs/cli-reference.md](docs/cli-reference.md)，安全边界与限制见 [docs/security-boundary.md](docs/security-boundary.md) 与 [docs/known-limitations.md](docs/known-limitations.md)。
