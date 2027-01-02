# 测试运行指南

本文档说明 `lwa`（Local Webpage Access）的测试体系、运行方式与跳过条件。

## 快速开始

```bash
# 安装开发依赖
pip install -e ".[dev]"

# 统一检查入口：Ruff + pytest + Git 差异检查
bash tests/gate.sh

# 运行全部非 Docker 测试
python3 -m pytest

# 查看详细输出
python3 -m pytest -ra -v

# 运行单个模块
python3 -m pytest tests/scripts/test_security.py
python3 -m pytest tests/scripts/test_doctor.py
```

`tests/gate.sh` 自动定位仓库根目录，依次运行 `ruff check src tests`、pytest、串行验收阶段（无额外过滤参数时自动以 `-p no:xdist` 补跑嵌套验收用例）以及工作区与暂存区的 `git diff --check`，汇总结果；任一步失败则返回非零退出码。pytest 参数可以直接透传，例如 `bash tests/gate.sh -k alias -x`。pytest 默认经 pytest-xdist 并行（默认 **5** 个 worker：`-n 5 --dist loadgroup`，可通过 `LWA_GATE_JOBS` 调整，`LWA_GATE_JOBS=auto` 可用满全部核；占用固定测试端口池的文件固定同组串行，其余按文件分组；`tests/scripts/conftest.py` 的 `_REAL_PORT_FILES` 是手工清单——新增会真实占用固定测试端口的测试文件时必须把文件名加进去，否则并行时可能出现间歇性端口冲突）；调试 `-s` / `--pdb` 或排查可疑并行问题时用 `LWA_GATE_JOBS=1 bash tests/gate.sh` 强制串行，未安装 xdist 时自动退回串行。Caddy 语义测试在缺少 Caddy 时跳过；真实浏览器回归默认在缺 Playwright 时跳过，设 `LWA_GATE_REQUIRE_PLAYWRIGHT=1`（或用 `LWA_GATE_PYTHON=python3` 指向含 Playwright 的解释器）可强制执行；真实 Docker 测试（含耗时约 35s 的 `test_agent_m1_acceptance.py::test_container_operation_reaches_terminal_state`）默认跳过，设置 `LWA_RUN_DOCKER_TESTS=1` 才启用；真实 Caddy TLS 握手端到端（`test_https_first_delivery.py` 中 2 个标记为 TLS E2E 的用例，会拉起临时 Caddy 进程）默认跳过，设置 `LWA_RUN_CADDY_TLS_E2E=1` 才启用。

GitHub Actions（`.github/workflows/ci.yml`）在 `ubuntu-latest` 上复现同一道门禁：安装固定版本 Caddy、`uv sync --extra dev --extra mcp`，并在 uv 虚拟环境中安装 `pip`。`mcp` 是门禁会导入的可选依赖；uv 创建的解释器默认没有 `pip` 模块，而 `lwa update` 会在快进前做 pip 预检。`report` job 安装同一套 Caddy 后记录 mypy 与覆盖率，不阻断合并。

`tests/scripts/` 保存自动化测试，`tests/evals/` 保存真实应用部署评测的本地源码；后者按 pytest 配置排除自动收集。

## 测试分层

| 层 | 说明 | 是否需要 Docker | 典型文件 |
| --- | --- | --- | --- |
| 单元测试 | 纯逻辑，无 IO | 否 | `test_config.py`、`test_paths.py`、`test_models.py`、`test_registry.py`、`test_ports.py`、`test_scanner.py` |
| 模块集成 | 模块间串联，mock 外部进程 | 否 | `test_importer.py`、`test_folder_source.py`（IMP-047）、`test_compose.py`、`test_daemon.py`（含 daemon→manager API）、`test_manager_api.py`、`test_security.py`（含 generate_compose 审计）、`test_doctor.py`、`test_lifecycle.py`（mock DockerRuntime）、`test_hosting.py`、`test_container_identity.py`（issue #20 非 root 身份：UID/GID 对齐、预检、migrate-user）、`test_pageviews.py`、`test_build_queue.py`、`test_zip_processor.py`、`test_manager_static_app.py` |
| 样例夹具 | 验证 6 个样例识别正确 | 否 | `test_fixtures.py`、`tests/fixtures/` |
| 真实 Docker | 端到端容器构建与运行（含 issue #20 非 root 验证：`id -u` 非 0、`/app/data` 与 RUNTIME_ROOT 布局非 root 写 SQLite） | **是** | `test_docker_integration.py` |

## Docker 测试跳过条件

`tests/scripts/test_docker_integration.py` 使用双重守卫，默认跳过：

1. `requires_docker` —— PATH 中存在 `docker` 命令（`shutil.which`）。
2. `LWA_RUN_DOCKER_TESTS=1` —— 显式环境变量，避免在仅安装 docker
   但守护进程未运行时误触发。

启用方式：

```bash
# 正式支持平台：Linux / macOS / WSL2（不要在 Windows 原生跑）
export LWA_RUN_DOCKER_TESTS=1
python3 -m pytest tests/scripts/test_docker_integration.py
```

绝大多数 `docker_runtime` / `lifecycle` 测试通过 monkeypatch 模拟
`docker` 命令（见 `test_docker_runtime.py`、`test_lifecycle.py`），
不依赖真实 Docker，可在任何环境稳定执行。

## 模块覆盖对照

| WBS | 测试文件 | 覆盖点 |
| --- | --- | --- |
| 28.01 测试运行命令 | `pyproject.toml` `[tool.pytest.ini_options]` | testpaths / pythonpath / addopts |
| 28.02 配置加载 | `test_config.py` | 默认值、自定义、校验 |
| 28.03 路径解析 | `test_paths.py` | Workspace、slug 校验（BUG-025） |
| 28.04 schema 校验 | `test_models.py` | pydantic v2 模型 |
| 28.05 registry DAO | `test_registry.py` | CRUD、事件、构建记录 |
| 28.06 端口分配 | `test_ports.py` | 分配、释放、并发（BUG-017） |
| 28.07 zip 导入 | `test_importer.py` | 解压、zip slip、slug 冲突 |
| — 文件夹源（IMP-047） | `test_folder_source.py` | 绝对路径校验、打包/指纹、import/update、scan 保元数据、CLI 路径一致性、隔离红线 |
| — 选择文件夹 / 导入护栏（IMP-051） | `test_directory_picker.py`、`test_import_activity.py`、`test_manager_static_app.py` | 原生选目录、导入活动锁、`lwa update` 等空闲、管理页提示与错误前缀 |
| 28.08 项目识别 | `test_scanner.py` | static / node / python / pending |
| 28.09 静态配置 | `test_static_gateway.py` | 网关路由、端口、启动后健康检查等待与子进程提前退出时快速失败 |
| 28.10 Dockerfile | `test_dockerfile_templates.py`、`test_security.py`（生成门禁） | 模板渲染；`audit_dockerfile` critical 拒绝写出 |
| 28.11 Compose | `test_compose.py`、`test_security.py` | 模板、env、安全审计 |
| 28.12 生命周期 | `test_lifecycle.py`、`test_hosting.py`、`test_s3_01_rollback.py` | start/stop/restart/rebuild/remove、版本留档与有限回滚、冗余清理 |
| 28.13 资源统计 | `test_stats.py` | 磁盘、内存解析 |
| 28.14 管理页 API | `test_manager_api.py`、`test_manager_service.py`、`test_manager_static_app.py` | token、全部端点（含 pageviews / redundant / remove / path-alias / visibility / timeline / buildProxy）与前端状态机 |
| 28.15 Docker 跳过 | `conftest.py`、`test_docker_integration.py`、`test_docker_rebuild_txn_integration.py`、`test_docker_apt_budget_integration.py` | `requires_docker` / `LWA_RUN_DOCKER_TESTS` |
| — 浏览量（IMP-024～028） | `test_pageviews.py` | page 判定、IP 聚合、`uniqueIpList`、别名容器 Caddy 源、无别名静态直连端口归属、CLF/JSON 解析与摄入游标 |
| — 能力 / 平台 / 引导（IMP-033/036/068） | `test_capability.py`、`test_platform_support.py`、`test_platform_detect.py`、`test_version_requirements.py` | CapabilityReport、setup `--full`/`--resume`/`--script`、Windows 原生 hard fail、发行版感知 Python 3.13/uv 引导 |
| — 网关服务与切换（IMP-037） | `test_gateway_service.py`、`test_gateway_start_race.py`、`test_gateway_switch.py`、`test_builtin_static_server.py`、`test_caddy_semantics.py` | 原子切换事务、单 master 启动锁、builtin SPA 回退、Caddy 语义校验 |
| — 访问复核与别名守卫（IMP-038/040/070） | `test_access.py`、`test_access_workflow.py`、`test_lan_policy.py`、`test_alias_fragment_rewrite.py`、`test_path_alias_spa_guard.py` | refresh/review、OpenAPI 对照、LAN 多网卡选址与手工策略、别名片段重写与 SPA 守卫 |
| — 取消构建与诊断（IMP-039） | `test_build_process.py`、`test_build_queue.py`、`test_build_diagnostics.py`、`test_build_proxy.py` | cancel / cancelling、`CrossProcessBuildGate`、构建失败归因、构建代理与宿主网络 |
| — 自启与服务韧性（IMP-030/059/060/061） | `test_autostart.py`、`test_autostart_defaults.py`、`test_service_intent.py`、`test_doctor.py` | install/check/linger、三态缺省、服务期望态 reconcile、doctor 全项检查 |
| — 实证校验与容器构建（IMP-058/066） | `test_gate_c_verification.py`、`test_gate_c_degradation.py`、`test_dockerfile_templates.py`、`test_host_container.py`、`test_flask_first_start_rescue.py`、`test_node_security_baseline.py`、`test_static_helper_audit_url.py`、`test_static_helper_generated_transaction.py` | Gate-C 探针与降级、Flask/Django Gunicorn 与静态配方、Node 工具链与原生依赖、静态 helper 审计与事务 |
| — 宿主预构建与源重试（DEV-170/171） | `test_host_build_pending_sources.py`、`test_pending_host_build_lifecycle.py`、`test_frontend_artifact_dest.py`、`test_eval_deploy_convergence.py` | hostBuild/preSync 队列与重试、项目级备选 Node、Eval 部署收敛 |
| — 一键更新与源码同步（IMP-063/065） | `test_update_source.py`、`test_updater.py`、`test_git_source.py`、`test_source_staleness.py`、`test_workspace_migrate.py` | 离线 bare remote 更新通道、Git 导入/更新、源码陈旧检测、工作区迁移与恢复 |
| — HTTPS / TLS 与 WSL 网络 | `test_https_first_delivery.py`、`test_wsl_network.py`、`test_tailscale_network.py` | 内部 CA、多 SAN 入口证书与事务恢复、`LWA_RUN_CADDY_TLS_E2E=1` 真实握手、WSL NAT/mirrored 快照、Tailscale 平台证据与双栈刷新 |
| — CLI 与 Agent/MCP 契约 | `test_cli_contracts.py`、`test_cli_workspace_selection.py`、`test_agent_api.py`、`test_agent_auth.py`、`test_agent_contracts.py`、`test_agent_mcp_contracts.py`、`test_agent_operations.py`、`test_agent_plan.py`、`test_agent_recovery.py`、`test_agent_service.py`、`test_mcp_stdio.py` | CLI 全子命令契约、工作区选择、Agent M1 鉴权/幂等/乐观锁/worker/MCP stdio 桥接 |
| — 网络可见范围与逐实例发布（V0.10.6+） | `test_visibility_policy.py`、`test_visibility_gateway.py`、`test_visibility_private.py`、`test_visibility_public.py`、`test_visibility_manager.py`、`test_visibility_status.py`、`test_visibility_migration.py`、`test_visibility_acceptance.py`、`test_visibility_w12_evidence.py`、`test_w12_audit_fixes.py` | 新模型策略与 schema v9+（当前 v11，含 `expected_route_version` 与旧库缺列容错）、管理面/私网/公网（direct & loopback）生命周期、真实隔离 Caddy 与双层外部 Caddy 隔离、撤回与保留释放、旧工作区迁移/恢复、真实 Chrome 管理页回归、47 场景（104 节点）验收矩阵与支持范围/确认延期校验 |
| — 后端审计整改与独立复核（V0.11.12+） | `test_audit_baseline.py`、`test_audit_batch1_config_atomic.py`、`test_audit_review_fixes.py`、`test_audit_batch2_regressions.py` | W00 基线、W01–W05 文件/配置/回滚保护、W06–W12 跨文件一致性、可见性、Agent、管理接口、构建状态、游标事务及 R01–R13/后续复核回归 |

## 常见问题

### 端口池耗尽（PortError）

症状：`[PORT_ERROR] 端口池 [21000, 21050] 已耗尽`。

原因：测试用的静态托管服务器在异常退出时未释放端口，残留进程占用
21000-21050。

解决（macOS / Linux / WSL2）：

```bash
# 查看占用端口的进程
lsof -nP -iTCP:21000-21050 -sTCP:LISTEN
# 或：ss -lptn 'sport >= :21000 and sport <= :21050'

# 结束残留（把 PID 换成上一步结果）
kill <PID>
```

### 验收标准

* 非 Docker 单测在本机稳定执行。✓
* Docker 集成测试在具备 Docker 环境时可执行。✓
* 核心路径有覆盖，失败路径有基本覆盖。✓
