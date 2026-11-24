# 新增功能点计划（2610期 / 202610）— 承接既有延期项

## 当前剩余范围核对（2026-10-27）

整表继续保留。IMP-066生产模板与doctor核心已由DEV-162交付，但066.05/066.f的管理页显著fallback告警/横幅仍在“后续UI批次”；preflightSummary详情API透出不能替代UI展示，不能概括为066全部范围无余项。IMP-067与调整口径后的IMP-063.13不重复开发/验收。

IMP-068/068.01～068.07尚缺Ubuntu22.04完整安装前bootstrap、发行版感知setup/doctor/文档、升级/pip、自启/新登录和干净系统实测；PLN-048已完成的是方案，不是整包功能。IMP-029/048/049/050继续由PLN-044/031/032/033按真实需求触发，其中048正向CLI已实现，剩反向转ZIP和管理页。


> **归属复核（2026-10-22）**：继续保留为活动规划。PLN-031/032/033/044 的候选与剩余范围仍未闭环；IMP-068 尚未找到完整实施交付证据。IMP-066/067 已由 DEV-162/163 于 2026-10-15 落地；IMP-063.13 已有 CHK-285 运维记录，CHK-401 将 E 项按“0 失败 + WARN 逐条定性”调整口径收口。已完成部分不再列为待实施；以下旧日期保留其历史基线。

> **历史状态（2026-09-02）**：本期承接 2608 未完成内容共五项：IMP-029、IMP-048、IMP-049、IMP-050 与 IMP-063.13。前四项均为需求触发后重新论证的设计候选，不为清空规划而开发；IMP-063.13 是已完成 IMP-063 主路径的实机运维验收。另外，IMP-066～068 当时已完成产品与实施边界拍板，状态为「规划完成、待后续开 DEV 实施」。
>
> **历史来源**：上期主账已归档至 [`../2-achievement/local-webpage-access-新增功能点2608.md`](../2-achievement/local-webpage-access-新增功能点2608.md)。IMP-029 原始记录见 [`../2-achievement/待改进功能点记录-20260706.md`](../2-achievement/待改进功能点记录-20260706.md)；IMP-049/050 源自 [`../2-achievement/local-webpage-access-实施计划合集-20260804.md`](../2-achievement/local-webpage-access-实施计划合集-20260804.md) Task 11；IMP-063.13 的执行清单以 [`../../docs/acceptance-checklist.md`](../../docs/acceptance-checklist.md) 为真相源。
>
> **范围**：§0 核对 2608 收口与迁入项；§1～§4 分别记录 IMP-029、048、049、050 的需求、决策门槛、WBS、验收与台账映射；§5 记录 IMP-063.13 实机验收；§6～§8 记录 2026-09-02 安全评审复核后追加的中期改善项（IMP-066～068）；§9 记录 IMP-069 已确认的局域网/Tailscale 地址切换需求、WBS及交付证据；§10 提供新增功能模板；§11 维护编号与归档约定。日常状态以 `task-list.md` 为准。

## 2026-09-01 迁入项实施分级

| 分级 | 条目 | 当前决策与启动条件 |
| --- | --- | --- |
| **需求触发后重新论证** | IMP-029 | 出现持续的资源观测或内存趋势需求后，先确认采集归属、频率、保留窗口和性能预算 |
| **剩余范围收窄** | IMP-048 | 正向（zip/git → folder/git）已随 V0.8.12 / issue #28 落地；剩反向（→ zip）与管理页入口，需求出现后再论证 |
| **需求触发后重新论证** | IMP-049 | 绝对路径残留或 relocate/rebind 成本形成持续痛点后，先核定相对化字段与旧数据迁移 |
| **需求触发后重新论证** | IMP-050 | 多工作区或正式部署对安装解耦形成持续需求后，先核定安装布局、autostart 和兼容迁移 |
| **直接实机验收** | IMP-063.13 | 具备落后至少两个版本、真实远端、真实代理和可执行新解释器 handoff 的环境时按 A～F 清单验收 |

## 当前风险与边界

| 项 | 风险 | 本期约束 |
| --- | --- | --- |
| 候选项误开工 | 仅因“上期未完成”而直接开发，缺少真实收益与迁移边界 | IMP-029/048/049/050 未通过各自立项门槛前只维护候选，不开 DEV |
| 063.13 被误当开发欠账 | 自动化 41 例已覆盖逻辑，但无法替代真实代理与跨版本升级环境 | 只做实机验收与证据记录；发现缺陷时另开 BUG，不在验收项内顺手改语义 |
| 多真相源漂移 | 月度表、task-list 与 acceptance checklist 状态可能不一致 | task-list 负责状态，acceptance checklist 负责步骤，本文件负责范围和决策背景 |

---

## 0. 上期（2608）收口核对

### 0.1 已完成主路径

| 范围 | 状态 | 证据入口 |
| --- | --- | --- |
| IMP-044～047、051～055 | 已落地 | DEV-092～099、路径别名复盘及对应 BUG/DOC |
| IMP-056/057 MVP、IMP-058 Gate-A/B/C + A.R01 + C.R01～C.R07 | 已落地 | DEV-106～117、Scanner/预检设计与真实 Docker 门控 |
| IMP-059～064 主路径 | 已落地 | DEV-118/119/127～129；063.13 仅剩实机验收 |
| IMP-065 | 已落地且公共仓静态 E2E 已验收 | DEV-120、CHK-279；容器路径由 12 项真实 Docker 集成回归覆盖 |

### 0.2 迁入 2609 的内容

| 条目 | 2608 结论 | 2609 入口 |
| --- | --- | --- |
| IMP-029 | P2 候选，尚未证明持续资源观测痛点 | §1 / PLN-044 |
| IMP-048 | 正向切换已落地（V0.8.12 / issue #28）；剩反向与管理页入口 | §2 / PLN-031 |
| IMP-049 | 路径相对化价值存在，但尚无足够频繁的 rebind 痛点 | §3 / PLN-032 |
| IMP-050 | 安装解耦价值依赖多工作区/正式部署场景 | §4 / PLN-033 |
| IMP-063.13 | 主路径代码完成，真实代理跨版本 handoff 尚待实机证据 | §5 / CHK-285 |

### 0.3 不随本期迁入

- IMP-042.b 跨盘/跨机迁移仍明确暂不开发，不以 2609 候选重新打开。
- 033.13、035.06、036.08 等历史实机清单继续只在 `docs/acceptance-checklist.md` 跟踪。
- 2608 已完成 WBS 和历史变更日志保留在归档文档，不复制到本期。

### 0.4 Inbox 自动发布产品拍板（2026-09-02）

> **决策：保持既有设计，不增加 SPA/容器显式确认。** Inbox 是内部受信任部署入口，产品优先级仍是家庭服务器与内部项目的「放入即用」效率。

| 范围 | 拍板结论 |
| --- | --- |
| 自动启动对象 | 识别结果确定、`pending=false`、资源档位为 `tiny/small` 的实例继续自动启动；不按纯静态、构建后 SPA 或容器形态再分叉 |
| 人工介入对象 | `medium/heavy` 或识别不确定的实例继续保持 pending/stopped，由人工或 skill 介入 |
| 交互与配置 | 不新增 SPA/容器确认弹窗，不新增默认关闭开关，不改变 daemon 现有 WBS-21.08 语义 |
| 安全边界 | ZIP、依赖/构建命令、Dockerfile、Compose、资源档位、Docker capability 与 pending 门禁继续 fail-closed；不因追求便利而拆掉 |
| 运维前提 | `inbox/` 的写权限属于受信任边界；若由 Samba/同步盘接入，应由管理员保证仅可信主体能写入，不把 Inbox 暴露为非受信任上传面 |

本项是对已有产品策略的再确认，不新建 IMP/DEV；实现真相源仍为 `daemon.AUTO_START_PROFILES={tiny,small}` 与 `try_auto_start_after_import()`。

---

## 1. IMP-029 — 资源采集接入周期任务：补资源列与内存趋势监控

> **状态**：需求触发后重新论证（P2，PLN-044）。`stats.collect_and_store()` 与 `resources` 表已有基础，但尚未证明家庭服务器场景需要持续采样与趋势存储。

### 1.1 需求

- 为 running 的容器实例周期采集 CPU 与内存并写入已有 `resources` 表。
- 管理页资源列读取最近一次采样；可选提供近 N 次内存趋势供泄漏排查。
- shared-static 由 Caddy 统一伺服、无独立进程，资源列保持 `—`。

### 1.2 关键决策（立项前必须拍板）

| 编号 | 决策点 | 待确认内容 |
| --- | --- | --- |
| **029.a** | 真实需求 | 明确哪些实例、哪类事故需要长期资源趋势，而不是一次性 `docker stats`/`ps` |
| **029.b** | 采集进程归属 | daemon 主循环、manager 后台任务或独立调度；不得形成两个采集者 |
| **029.c** | 频率与预算 | 默认间隔、单轮超时、实例数上限及对低性能家庭服务器的 CPU/IO 预算 |
| **029.d** | 数据保留 | 保留窗口、聚合/清理策略、数据库增长上限 |
| **029.e** | 展示边界 | 仅最近值，还是详情页/CLI 趋势；不在本项内扩张成完整 APM |

### 1.3 现状触点

| 触点 | 现状 |
| --- | --- |
| `stats.collect_and_store()` | 已能采集实例 CPU/内存并写入 registry `resources` 表，但没有周期调用者 |
| 管理页资源列 | 已读取 `lastMemoryBytes/lastCpuPercent`，有数据后可直接展示 |
| 容器采集 | 可复用 `docker stats`；超时或容器不存在时应跳过单实例 |
| shared-static | 无独立进程，不采集实例级 CPU/内存 |

### 1.4 WBS（立项门槛后执行）

| ID | 工作包 | 交付物 | 完成标准 |
| --- | --- | --- | --- |
| **029.01** | 场景与性能基线 | 目标实例、事故样本、采集成本实测 | 有明确用户问题和可接受性能预算 |
| **029.02** | 调度与配置设计 | 唯一采集者、enabled/interval/timeout 配置 | 重启、双进程和禁用语义明确 |
| **029.03** | 周期采集实现 | running 容器逐实例采集，失败隔离 | 单实例失败不阻断 daemon/manager 主循环 |
| **029.04** | 保留与清理 | 历史窗口、聚合或过期清理 | 长期运行数据库体积有上限 |
| **029.05** | 展示与诊断 | 最近值及经批准的趋势入口 | shared-static 显示 `—`，陈旧值可识别 |
| **029.06** | 回归与实机验收 | 单测、性能测试、真实容器观察 | 采样递增、展示更新、长期运行无明显额外负担 |

### 1.5 验收标准

- docker 实例资源值按配置周期更新；采集异常不污染旧值、不影响主循环。
- `resources` 历史数据按已拍板窗口保留并可清理。
- shared-static 不冒充有独立进程资源。
- 实机性能成本在家庭服务器预算内，且真实排障价值高于维护成本。

### 1.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-029` | 本功能点 |
| `PLN-044` | 需求触发型规划记录 |

---

## 2. IMP-048 — ZIP 包模式 ↔ 文件夹源模式自由转换

> **状态**（2026-09-11 更新）：**正向转换已随 V0.8.12 / issue #28 落地**——zip/git 实例可
> `--from-dir <目录> --update` / `--from-git <url> --update` 原地切换（换源不换实例，保留
> id / hostPort / 路径别名 / data/；含内容一致仍完成身份切换，BUG-629）。剩余范围收窄为：
> **反向转换**（folder/git → zip）与**管理页入口/UI**；CLI 主路径已可用，PLN-031 继续跟踪剩余项。

### 2.1 需求

- ZIP 源实例可显式绑定本机文件夹，之后使用文件夹更新。
- 文件夹源实例可显式解除源目录依赖，回到 ZIP/inbox 更新路径。
- 不做自动双向同步，不与既有导入/更新管线混淆。

### 2.2 关键决策（立项前必须拍板）

1. 转换是否完整保留 `data/`、别名、端口、desiredState 与 git/folder 身份字段。
2. 转换后“更新”入口、CLI 参数和管理页操作如何切换且不误导。
3. 源目录消失时是否允许自动降级；默认倾向 fail-closed 并要求用户确认。
4. 转换事务如何快照、失败回滚及恢复旧来源身份。

### 2.3 现状触点

- IMP-047 已提供 folder 导入/更新；既有 ZIP 管线继续独立存在。
- manifest 已有 `sourceKind` 等身份基础，CLI 正向转换已落地；反向转换与管理页转换 UI 仍是候选范围。
- 正向转换已覆盖 zip/git 到 folder/git；本 IMP 剩余规划聚焦 folder/git 回到 zip 及管理页入口。

### 2.4 WBS（立项门槛后执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **048.01** | 真实场景与身份状态机 | 给出正反例、允许转换矩阵和明确禁区 |
| **048.02** | 迁移/回滚契约 | 来源身份、数据、别名、端口和事件链均可恢复 |
| **048.03** | importer 原子转换 API | dry-run、锁、快照、失败恢复闭环 |
| **048.04** | CLI/API/管理页入口 | 转换需显式确认，更新入口与新身份一致 |
| **048.05** | 回归与实机验收 | 双向转换、失败注入、源丢失与并发矩阵全绿 |

### 2.5 验收标准

- 转换前后数据、入口地址和运行意图保持一致。
- 失败时恢复旧来源身份和更新能力，不留下混合状态。
- 用户能明确理解转换的不可逆边界和后续更新来源。

### 2.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-048` | 本功能点 |
| `PLN-031` | 需求触发型规划记录 |

---

## 3. IMP-049 — 工作区派生路径相对化写入

> **状态**：需求触发后重新论证（PLN-032；原合集 Task 11/P2）。出现频繁绝对路径残留或 relocate/rebind 成本后再立项。

### 3.1 需求

manifest、registry 与生成配置尽可能保存相对工作区根的路径或可重算字段，减少 `workspace relocate` 与裸 `mv` 后的 rebind 面。

### 3.2 关键决策（待拍板）

| 编号 | 决策点 | 倾向 |
| --- | --- | --- |
| **049.a** | 相对化字段 | 优先 `appPath`、compose、Dockerfile、gateway 片段内可生成路径；外部源路径可保持绝对 |
| **049.b** | 与 IMP-045 的关系 | 相对化负责治本；doctor/漂移自愈继续作为诊断与兼容层 |
| **049.c** | 存量迁移 | 读取旧绝对路径兼容，只有成功重算并验证后才逐步写回 |
| **049.d** | 安全边界 | 相对路径解析后必须仍位于对应受控根，防止穿越与符号链接逃逸 |

### 3.3 现状触点

- `workspace relocate` 已能事务迁移和 rebind，但仍需改写若干绝对路径。
- IMP-045 doctor/启动自愈能发现漂移，不代表存储模型已经相对化。

### 3.4 WBS（立项门槛后执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **049.01** | 绝对路径清单与痛点实证 | 列出所有事实来源、读取者和真实失败样本 |
| **049.02** | 路径模型与兼容读取 | 新旧格式可区分、路径解析 fail-closed |
| **049.03** | 渐进写回/迁移 | 无法证明等价时不改写，迁移可回滚 |
| **049.04** | 生成物与 relocate 联动 | 同卷 relocate 后改写项显著减少且验证通过 |
| **049.05** | 安全与回归 | 穿越、符号链接、旧 manifest、跨平台路径矩阵全绿 |

### 3.5 验收标准

- 新实例关键派生路径可相对工作区根安全重算。
- 旧实例无需一次性 schema 迁移即可继续读取。
- relocate 后需要重写的绝对路径条目显著减少，功能与安全边界不退化。

### 3.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-049` | 本功能点 |
| `PLN-032` | 需求触发型规划记录 |

---

## 4. IMP-050 — 生产 CLI 与工作区解耦安装

> **状态**：需求触发后重新论证（PLN-033；原合集 Task 11/P2）。多工作区或正式部署形成持续需求后再立项。

### 4.1 需求

安装和升级 `lwa` CLI 的 Python/venv/入口脚本与具体工作区目录解耦，避免 editable 安装或解释器路径钉死旧工作区，导致 relocate 后 CLI、自启和 update 难以恢复。

### 4.2 关键决策（待拍板）

| 编号 | 决策点 | 倾向 |
| --- | --- | --- |
| **050.a** | 推荐布局 | 用户级或全局 venv + `lwa --workspace`/环境变量指向工作区 |
| **050.b** | 与 autostart | 单元固定 CLI 解释器，工作区仅作为显式参数或环境变量 |
| **050.c** | 与开发模式 | 开发机保留 editable；生产安装、升级与回滚采用稳定通道 |
| **050.d** | 多工作区 | 明确默认工作区选择、并发操作和状态隔离，不自动合并实例列表 |

### 4.3 现状触点

- 当前 clone + editable 安装与工作区目录耦合，简单单工作区场景成本最低。
- autostart 单元和 update continuation 都依赖稳定解释器及明确工作区。
- `workspace relocate` 可修复工作区数据，但不等价于迁移 CLI 安装本身。

### 4.4 WBS（立项门槛后执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **050.01** | 使用场景与安装模型 | 单/多工作区、开发/生产、升级/回滚矩阵拍板 |
| **050.02** | CLI 工作区解析 | 参数、环境变量、默认值优先级无歧义且 fail-closed |
| **050.03** | 安装/升级工具链 | venv、入口脚本、版本切换和恢复路径可重复执行 |
| **050.04** | autostart/update 适配 | 单元与 continuation 使用稳定解释器，不钉死旧工作区 |
| **050.05** | relocate 与多工作区回归 | 移动工作区无需重装 CLI；不同工作区状态不串扰 |

### 4.5 验收标准

- 按生产文档安装后，移动同卷工作区无需重装 CLI。
- `autostart repair` 仅需更新工作区参数/生成配置。
- 多工作区选择显式、可诊断，不改变现有单工作区默认体验。

### 4.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-050` | 本功能点 |
| `PLN-033` | 需求触发型规划记录 |

---

## 5. IMP-063.13 — 一键 GitHub 更新通道实机验收

> **状态（2026-10-15 复核）**：CHK-285 已有真实远端、代理及升级记录，CHK-401 已按“0 失败 + WARN 逐条定性”收口 E 项；本节清单保留原验收基线，调整后的完成结论与遗留误报（BUG-843）见台账，不将 WARN 写成全绿。IMP-063 的 063.01～12 与 DEV-119 已完成，本节不重复实现功能。

### 5.1 验收目标

在事故形态环境中证明一条 `lwa update` 能完成远端探测、安全快进、pip、新解释器 continuation、Runtime 后半段和服务恢复，并验证离线降级及并发锁语义。

### 5.2 环境前提

- clone/editable 安装，当前版本落后远端至少两个版本。
- 真实 GitHub 远端；`https_proxy` 指向 mihomo 等真实代理。
- 可观察父进程与 continuation 使用的新解释器版本及最终报告。
- 使用隔离工作区或可恢复的非关键机器，先记录当前 HEAD、服务状态和配置备份。

### 5.3 实机清单

| 项 | 手工步骤 | 通过标准 |
| --- | --- | --- |
| A | 代理环境执行一条 `lwa update` | `sourceUpdate ok`；无人工 git；Runtime 由 continuation 完成且版本一致 |
| B | 已是最新时再次执行 | `sourceUpdate skipped（已是最新）`，其余 Runtime 步骤照旧 |
| C | 断开代理/网络后执行 | `sourceUpdate warning`，本地代码继续完成 Runtime，退出码 0 |
| D | 未 init 工作区目录执行 `lwa update --check` | 输出 SourceCheckReport；不改工作树与 Runtime；退出码 0/1/2 语义正确 |
| E | kill 一个 enabled 服务后执行 update | 报告标明意外未运行并恢复，accessReview 转绿 |
| F | 两个 update 并发 | 后者 fail-fast 报更新锁占用，不触碰 pip、进程和 registry |

### 5.4 证据记录

- 验收日期、主机/系统、代理形态、oldHead/newHead 与版本跨度。
- `sourceUpdate`、continuation、Runtime、服务 reconcile 和最终退出码摘要。
- A～F 每项结果；失败时记录日志路径、残余状态和恢复操作。
- 将最终证据回填 `docs/acceptance-checklist.md` 与 CHK-285。

### 5.5 失败处理

- 任一失败先停止验收，不自动 reset/rebase/stash；按 update 报告恢复链处理。
- 若发现代码缺陷，另开 BUG 并保留复现证据；CHK-285 保持待办或进行中。
- 环境不满足版本跨度或真实代理条件时不得以本地 bare remote/直连结果替代。

### 5.6 验收标准

- A～F 均有可审计证据且全部通过。
- 新进程版本、source report 与 Runtime 报告一致。
- 失败/离线/并发路径不产生未声明写入或服务状态污染。

### 5.7 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-063.13` | 本实机验收项 |
| `CHK-285` | 验收状态与证据记录 |
| `DEV-119` | 已完成的 IMP-063 主路径实现 |

---

## 6. IMP-066 — Flask/Django 后端使用生产服务器模板

> **状态（2026-10-22 核对）**：已落地（DEV-162，2026-10-15 完成）。已实现唯一 WSGI 入口推断、生成 Gunicorn 生产命令、平台分层补装依赖与 fallback 告警。以下需求与 WBS 保留原方案；PLN-046 是规划交付，DEV-162 是实施交付。本项来源为 2026-09-02 安全评审复核第 9 条。

### 6.1 需求

- 用户显式声明的启动命令（manifest/entry.start 或已识别的项目启动约定）优先，LWA 不用自动模板覆盖。
- 没有显式命令时，Flask/Django 若能唯一推断 WSGI 入口，由生成模板在镜像内补齐 Gunicorn 并以其启动；不要求用户项目事先把 Gunicorn 写入 requirements/pyproject。
- LWA 不修改用户源码中的依赖文件；平台补齐的生产服务器属于生成 Dockerfile 的运行时依赖，并在 manifest/生成记录中可追溯。
- WSGI 入口无法唯一证明时保留 `flask run` / `manage.py runserver` fallback，不阻断导入，但在 manifest、管理页与 doctor 显著警告。
- 本项仅处理 WSGI 默认模板；项目已显式使用 Uvicorn/Hypercorn 等 ASGI 服务器时保留原命令，不自动改写为 Gunicorn。

### 6.2 关键决策（已拍板）

| 编号 | 决策点 | 倾向 |
| --- | --- | --- |
| **066.a** | 命令优先级 | 用户显式命令 > 已声明生产服务器 > LWA 可证明的 WSGI 生成命令 > 开发服务器 fallback |
| **066.b** | 生产依赖归属 | 当 LWA 生成 WSGI 命令时，在 Dockerfile 内单独安装平台选定的 Gunicorn 版本范围；不回写用户 requirements/pyproject |
| **066.c** | Flask 入口推断 | 优先复用现有 `app.py` / 包布局摘要，只接受唯一可证明的 `module:app` 或应用工厂入口；多候选不猜 |
| **066.d** | Django 入口推断 | 以 `manage.py` 所在根与唯一 `*/wsgi.py` 生成 `<project>.wsgi:application`；多个 wsgi.py 时 fallback 并警告 |
| **066.e** | 低配参数 | 默认单 worker、小线程数，绑定 `0.0.0.0:<internalPort>`；不根据宿主 CPU 盲目放大 worker |
| **066.f** | fallback 警告 | manifest 诊断字段 + 管理页 + doctor 同源展示；警告不阻断内部快速部署 |
| **066.g** | 存量实例 | 仅在 `rebuild`/源码更新后重生成时应用新规则；不在升级时静默改写已运行容器 |

### 6.3 现状触点

- `scanner.py::_python_start_command()` 对 Flask/Django 固定返回开发服务器；当 `flask+gunicorn` 同时匹配时，现有框架优先级仍选 Flask。
- `scanner.py` 已有 FastAPI/ASGI 模块推断先例，可复用「只对可证明的目标自动生成」的模式。
- `dockerfile_templates.py` 会把 scanner 的 `entry.start` 转为容器 `CMD`，需同时处理 Gunicorn 运行时依赖，不能只换命令。
- `models.py`/扫描结果诊断、管理页 helpers 与 doctor 尚无「开发服务器 fallback」的同源警告。

### 6.4 WBS（后续 DEV 执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **066.01** | 先写命令优先级失败测试 | `tests/test_scanner.py`：显式命令不覆盖、Flask/Django 生产依赖、无依赖可推断入口、多入口 fallback |
| **066.02** | 实现 WSGI 入口推断 | 修改 `scanner.py` 及文件摘要；Flask/Django 候选必须唯一才生成 Gunicorn 目标 |
| **066.03** | 先写生成镜像失败测试 | `tests/test_dockerfile_templates.py`：Gunicorn 被安装、JSON CMD/安全转义、端口一致、用户依赖文件未被改写 |
| **066.04** | 实现生产模板 | 修改 `dockerfile_templates.py`；平台依赖与项目依赖分层安装，Gunicorn 绑定 manifest `internalPort` |
| **066.05** | fallback 诊断与存量兼容 | 修改扫描结果/manifest 诊断、manager helpers 与 doctor；仅 rebuild 重生成，不静默改存量实例 |
| **066.06** | 回归与实 Docker 验收 | Flask 直接 app/工厂、Django 单 wsgi、多入口 fallback、显式 ASGI 保留；构建后访问健康且进程命令为生产服务器 |
| **066.07** | 文档与 skill 对齐 | 更新 `docs/known-limitations.md`、`docs/operations-playbook.md` 与 `lwa-dockerize-python-app/SKILL.md`，不再把开发服务器当默认正常路径 |

### 6.5 验收标准

- 用户显式启动命令始终保留；自动模板仅在没有显式命令时介入。
- 可唯一推断 WSGI 入口的 Flask/Django 实例，即使项目未声明 Gunicorn，构建后也以生产服务器运行。
- 多入口/无法推断的实例仍能导入启动，但 manifest、管理页、doctor 均展示开发服务器警告。
- 存量实例仅在显式 rebuild/更新后重生成；升级 LWA 本身不停服、不改 CMD。
- 真实 Flask/Django 镜像在 `tiny/small` 资源档位下可构建、启动、健康探测与停止，不因 worker 默认值超出家庭服务器预算。

### 6.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-066` | 本功能点 |
| `PLN-046` | 规划跟踪 |

---

## 7. IMP-067 — 收敛 nginx 网关入口为兼容读取

> **状态（2026-10-22 核对）**：已落地（DEV-163，2026-10-15 完成）。新写入仅接受 Caddy/builtin；旧 nginx 配置兼容读取，updater 负责备份后原子迁移。以下需求与 WBS 保留原方案；PLN-047 是规划交付，DEV-163 是实施交付。本项来源为安全评审复核第 13 条。

### 7.1 需求

- 所有新写入通道（CLI/init/setup、配置生成器、管理 API、示例模板）仅接受 `caddy | builtin`；输入 nginx 时明确报错并给出迁移指引。
- 旧 `local-web.yml` 的 nginx 值由 `load_config` 的预校验兼容层映射为 builtin，保证新版 CLI/update 能先启动；严格 `Config` 模型和新建配置本身不再接受 nginx。
- 兼容读取不在普通加载时静默改文件；`lwa update` 的配置迁移阶段负责备份、原子改写为 builtin 并记录迁移结果。
- 存量文件尚未持久迁移时，警告只承诺「单进程一次」；不误写成跨重启一次性警告。

### 7.2 关键决策（已拍板）

| 编号 | 决策点 | 倾向 |
| --- | --- | --- |
| **067.a** | 新写入契约 | `Config(staticGateway="nginx")`、CLI Choice、init/setup 参数与所有生成器均拒绝；允许值集唯一定义为 caddy/builtin |
| **067.b** | 旧读取契约 | `load_config()` 在 Pydantic 严格校验前识别旧 nginx 字面值并以 builtin 继续；其它非法值仍 fail-closed |
| **067.c** | 持久迁移 | 只由 updater 迁移阶段在备份后原子写回 builtin；失败保留原文件并让 update 报告显式失败 |
| **067.d** | 警告语义 | 迁移前 load/doctor 单进程提示；迁移后不再警告；文案说明 nginx 从未实现 |
| **067.e** | 用户选择 | 优先引导改为 caddy；仅需端口直访、不用路径别名时可选 builtin |
| **067.f** | 清理范围 | README/FAQ/known-limitations、示例 YAML、CLI help、setup 输出、内置 skills 与测试全部移除「nginx 是合法新选项」表述 |

### 7.3 现状触点

- `config.py` 的 validator 允许 nginx；示例 YAML 仍写 `caddy | nginx | builtin`。
- `cli/__init__.py` 的 `click.Choice` 仍将 nginx 作为 init 合法值。
- `static_gateway.py`/gateway 路径对 nginx 做未实现降级；Full profile 另行拒绝，形成多套分支语义。
- `tests/test_config.py`、`tests/test_pageviews.py` 等仍把 `Config(staticGateway="nginx")` 当可构造输入，需区分「旧 YAML 兼容读」与「新模型值」。

### 7.4 WBS（后续 DEV 执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **067.01** | 先写新写入拒绝测试 | `tests/test_config.py` / `tests/test_cli_validation.py`：严格 Config、init/setup/CLI 均拒绝 nginx 且提示 caddy/builtin |
| **067.02** | 先写旧 YAML 兼容测试 | 真实 `local-web.yml` 含 nginx 时 `load_config()` 返回 builtin，单进程只警告一次，不在 load 阶段改文件 |
| **067.03** | 实现读写分层 | 收敛 `Config` validator 与 CLI Choice；在 `load_config()` 原始映射进入严格模型前做唯一 legacy 适配 |
| **067.04** | 先写 updater 迁移失败测试 | `tests/test_updater.py`：备份、原子写回、失败保留原文件、重跑幂等，update 报告迁移结果 |
| **067.05** | 实现持久迁移与运行时清理 | 修改 updater/config/static gateway 相关分支；迁移后运行时不再需要 nginx 后端特判 |
| **067.06** | 文档、模板与 skills 对齐 | 清理 `README.md`、`docs/`、`templates/local-web.yml.example`、配置内置示例与 gateway 生成 skill |
| **067.07** | 全链回归 | 新建 caddy/builtin、旧 nginx 直接启动、update 迁移、Full 升级与 gateway switch 测试全绿 |

### 7.5 验收标准

- 新写入的配置不可能再出现 nginx；旧 nginx YAML 在未迁移前也能以 builtin 启动新版 CLI。
- `lwa update` 能将旧值可审计、可重跑地改写为 builtin；迁移失败不损坏原配置。
- 迁移后 doctor/Full/gateway 不再出现 nginx 特殊降级语义。
- 全仓仅允许历史记录和 legacy 迁移测试出现 nginx 配置字面值；用户文档、示例与 skill 不再宣称它是可选网关。

### 7.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-067` | 本功能点 |
| `PLN-047` | 规划跟踪 |

---

## 8. IMP-068 — Ubuntu 22.04 的 Python 3.13 可执行安装路径

> **状态**：**已完成（2026-11-17）**。产品侧 `068.01–068.05`（`DEV-178`）与实机验收 `068.06`/`068.07`（`CHK-551`）均已落地：amd64 在 `yi14-wsl-u2204`（Ubuntu 22.04.5，系统 Python 3.10.12）验证通过，arm64 与纯默认安装的干净 22.04 **NOT_RUN**。验收记录见 [2026-11-17-IMP068-Ubuntu22.04首次安装验收](../2-achievement/2026-11-17-IMP068-Ubuntu22.04首次安装验收.md)。
> 历史：方案 B 已拍板，规划完成（PLN-048），待实施时另开 DEV。来源：安全评审复核第 14 条。Python 3.13 版本基线（OPS-001/IMP-036）保持不变；本项只补齐 Ubuntu 22.04 在首次安装 LWA **之前**的可执行 bootstrap 路径。

### 8.1 需求

- 为 Ubuntu 22.04 x86_64/arm64 提供一条不替换 `/usr/bin/python3` 的主推路径：官方 uv standalone → uv-managed Python 3.13 → 带 pip 的专用 venv → editable 安装 LWA。
- bootstrap 必须出现在 README/安装文档的 `pip install -e .` 和首次 `lwa setup` **之前**；不把唯一指引放在尚无法用 Python 3.10 安装/启动的 LWA CLI 里。
- 标准命令链使用 `uv python install 3.13`、`uv venv --python 3.13 --seed .venv`、`.venv/bin/python -m pip install -e .`、`.venv/bin/lwa setup`；`--seed` 是与 issue #27 升级恢复链兼容的硬要求。
- `lwa setup`/doctor 中的指引作为已能运行 CLI 后的二次诊断；应按 distro/version 输出具体建议，不再给 Ubuntu 22.04 显示不存在的 `apt install python3.13`。
- pyenv 作为需要源码编译的备选；PPA 仅作明确标注信任与架构限制的第三方选项，不作默认官方路径。

### 8.2 关键决策（已拍板）

| 编号 | 决策点 | 倾向 |
| --- | --- | --- |
| **068.a** | 主推路径 | uv standalone + uv-managed CPython 3.13 + 项目专用 `.venv`；不改系统 Python 链接与 apt 依赖 |
| **068.b** | uv 安装信任 | 只引用 Astral 官方 installer/发布物；文档同时提供「先下载审阅再执行」路径，不依赖未验证的第三方镜像脚本 |
| **068.c** | venv 与 pip | 必须 `uv venv --seed`，并以 `.venv/bin/python -m pip` 验证；不以 `uv pip` 可用代替「venv 内存在 pip 模块」 |
| **068.d** | CLI/服务解释器 | 文档、autostart 与 update 统一使用该 venv 的绝对入口；不假设 shell 已刷新 PATH |
| **068.e** | 自动化范围 | 本项不内置自动替换系统 Python；`setup --script` 输出可审阅的参考步骤，真正执行仍需用户确认 |
| **068.f** | 备选与网络 | pyenv 说明编译依赖/时间成本；PPA 标记第三方信任边界；代理、系统证书与下载缓存按 uv 官方能力给出排障，不编造镜像地址 |

### 8.3 现状触点

- Ubuntu 22.04 官方 `python3` 为 3.10，但 `setup.py::_python_install_hint()` 仅接收粗粒度 `linux`，输出「apt/dnf 安装 python3.13」的泛化建议。
- `_SCRIPT_LINUX` 直接示例 `sudo apt install python3.13 python3.13-venv python3-pip`，在干净 Ubuntu 22.04 不可执行。
- LWA 包要求 Python 3.13+；因此「先运行 `lwa setup` 再看 Python 建议」无法作为 22.04 首次安装的唯一入口。
- issue #27 的 `lwa update` 使用当前解释器的 `-m pip`；uv 创建 venv 时若不 seed pip，初装虽可能借 `uv pip` 完成，后续 update 仍会断链。

### 8.4 WBS（后续 DEV 执行）

| ID | 工作包 | 完成标准 |
| --- | --- | --- |
| **068.01** | 先写发行版指引失败测试 | setup 测试覆盖 Ubuntu 22.04/24.04、Debian、Fedora；22.04 输出不得再包含 `apt install python3.13` |
| **068.02** | 实现 distro-aware 建议 | 让 `setup.py` 的 Python hint 消费 platform report 中的 distro/version；保留其他已支持系统的正确包管理建议 |
| **068.03** | 补安装前 bootstrap 文档 | 更新 `README.md`、安装/运维手册与 setup-host skill；在首次 pip/lwa 前给出 uv 安装、Python 3.13、`--seed` venv 和绝对入口验证 |
| **068.04** | 修正参考脚本 | `_SCRIPT_LINUX` 对 Ubuntu 22.04 输出可审阅的 uv 路径，删除不可用 apt 命令；不自动执行 installer |
| **068.05** | pip/update 闭环回归 | 静态断言命令链含 `--seed` 和 `.venv/bin/python -m pip`；已创建 venv 能通过 `pip --version` 预检 |
| **068.06** | Ubuntu 22.04 实机验收 | amd64 必测、arm64 在可用主机上测；从系统 Python 3.10 开始，完成安装、`lwa setup`、`lwa doctor`、`lwa update --no-pull` |
| **068.07** | autostart/重登录验收 | 新 shell 未依赖临时 PATH 仍能通过绝对 venv 入口运行；autostart 单元指向稳定解释器 |

### 8.5 验收标准

- 在只有系统 Python 3.10 的干净 Ubuntu 22.04 上，用户无需先运行 LWA，按文档即可创建 Python 3.13 + pip 专用 venv 并安装 LWA。
- `.venv/bin/python -m pip --version`、`.venv/bin/lwa setup`、`lwa doctor` 与 `lwa update --no-pull` 均通过，证明初装与后续升级使用同一条解释器/pip 链。
- `/usr/bin/python3`、apt 依赖与系统管理工具不被替换或污染。
- README、setup 参考脚本、doctor/setup hint 与内置 setup-host skill 不再包含 Ubuntu 22.04 不可执行的 Python 3.13 apt 指引。

### 8.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-068` | 本功能点 |
| `PLN-048` | 规划跟踪 |

---

## 9. IMP-069 — 管理页局域网 / Tailscale 访问地址切换

> **记录日期**：2026-10-29。**状态**：**初步开发完成（2026-10-30 用户确认）**。DEV-173 功能、文档与本轮 UI 微调已交付，Mac 本地管理服务已重启生效；CHK-520 跨节点实机验收单独保留待办。
> **来源**：用户提供的 V0.9.18 管理页截图及本次需求。面向维护者，归属内部规划。
> **期号说明**：按用户要求将本文件标题调整为 2610 期；保留原文件名与既有引用，旧条目的 2609 日期和结论作为历史记录保留。

### 9.1 用户明确需求

- 在截图红框位置，即实例表头“访问地址”右侧、同一单元格内新增浅色、低对比度 toggle，默认显示“局域网”，点击切换为“tailscale”，再次点击返回“局域网”。一个开关作用于当前列表全部实例。
- **2026-10-30 用户补充**：局域网（左侧选中）使用现有 `--green-bg` 浅绿底与 `--green` 绿色文字；Tailscale（右侧选中）使用现有 `--blue-bg` 浅蓝底与 `--primary` 蓝色文字。轨道跟随当前文字颜色，悬停保留选中态底色，沿用页面浅色/深色主题色值。已实现并通过真实页面两种主题、两种状态与悬停检查。
- **2026-10-30 用户补充**：开关按Tailscale文本宽度固定为85px，两种模式文字起点一致并左对齐。实机浏览器4轮往返切换及每轮15秒轮询后，全部39个LAN链接（含本机链接）与初始列表完全一致；Tailscale模式全部链接使用本机组网IP。用户截图的10.180开头地址经本机路由/API核对属于局域网，100.85开头才是本机Tailscale地址，未复现LAN残留Tailscale链接。
- **2026-10-30 用户补充**：开关整体向右移动自身宽度的20%，即85px × 20% = 17px；左边距由5px调整为22px，保持固定宽度和文字左对齐。已通过真实页面两种状态检查。
- “局域网”模式的显示内容与现有行为一致。
- “tailscale”模式将实例端口访问链接、路径别名链接的地址前缀改为 **LWA 运行环境所在机器**的 Tailscale 地址。
- 本地未发现 Tailscale 组网时，点击开关无法切换；在点击鼠标位置上方弹出 toast，完整文案为 **“lwa的运行环境中未发现tailscale组网”**，显示 **3 秒**。
- LWA 初始化时检查本地 Tailscale 组网信息；点击 toggle 使用初始化取得且由后台维护的缓存更新前端，不在点击时重新执行系统探测。
- 后台需跟踪运行中开启、临时关闭 Tailscale 等变化，具体频率由本方案评估。

### 9.2 补充行为（已确认）

| 决策点 | 推荐方案 |
| --- | --- |
| 初始化时机 | 管理服务每次启动，在 lifespan 启动独立后台探测；页面首次加载读取快照。不是只在一次性的 `lwa init` 命令中探测，避免长期过期；首次探测完成前视为不可切换，不阻塞管理页启动 |
| 默认与持久化 | 每次页面加载默认“局域网”，同一页面轮询、筛选不重置已选模式；不跨页面保存选择 |
| 地址选择 | 使用本机自身的 Tailscale IP，IPv4 优先，仅有 IPv6 时正确添加方括号；不选 peer 地址，不由浏览器所在设备推断，不从整个 100.64.0.0/10 网段猜测 |
| URL 更新 | 使用 URL 解析器只替换端口链接与别名链接的 hostname；保留各自协议、端口、路径及查询参数。示例：`http://192.168.1.10:18002/` → `http://100.101.102.103:18002/`；`http://192.168.1.10:8080/home-bookshelf/` → `http://100.101.102.103:8080/home-bookshelf/` |
| 展示边界 | 保留现有“端口”“/别名/”短标签，更新实际 href 与悬浮完整地址；Tailscale 模式隐藏“本机”链接；切回局域网恢复回环链接。端口数字列与映射说明保持原值；原本缺失的端口或别名入口不凭空生成 |
| 运行中失效 | 选中 tailscale 后探测到关闭、注销、无 IP 或异常，自动回到“局域网”，在开关上方提示一次；避免每轮刷新重复弹出。恢复后允许再次手动切换，不自动切回 |
| 地址变化 | tailscale 模式下探测到本机 IP 改变，下一次前端同步后更新所有目标链接；局域网模式只更新缓存 |
| 详情与前台恢复补修 | 详情抽屉的打开路径入口与列表共用地址模式，切换/IP变化时直接重绘缓存详情；后台恢复先读取新快照，缓存过期或请求失败不冒充未组网，新快照确认不可用时才回退并提示 |
| 无法切换 | 开关保留可点击能力以呈现指定 toast，不使用原生 disabled 吞掉事件；连续点击只保留一条提示并重置 3 秒计时 |
| 开关视觉与布局 | 局域网为现有浅绿底/绿色文字，Tailscale为现有浅蓝底/蓝色文字；固定85px宽，文字统一左对齐且起点不变，整体相对初版右移17px（左边距22px），两种状态及悬停不改变尺寸 |
| 提示定位 | 鼠标点击时用 clientX/clientY 在光标上方定位并约束视口边界；键盘触发时锚定开关上方；支持 Enter/Space、焦点可见及状态朗读。浅色背景和边框保持低视觉权重，文字仍可读 |
| 作用范围 | 只更新当前管理页展示链接，不写回实例的 LAN 地址、不修改网关或监听配置，不启动/关闭 Tailscale；组网状态可用不等于每个应用已通过远程可达验证 |
| 平台边界 | 探测 LWA 进程所在环境；WSL/容器不可直接把 Windows/宿主机探测结果冒充本环境结果。兼顾 macOS GUI 安装的 CLI 路径以及 Linux/Windows 常规 CLI 路径；无法访问本机 CLI/服务时按不可用处理 |
| HTTPS | 保留原协议，不自动降级 HTTP；替换为 IP 后证书可能不匹配，需在实机验收记录限制，不在本项内自动申请证书或引入 Serve/Funnel |

### 9.3 探测频率评估与推荐

| 方案 | 收益 | 代价与结论 |
| --- | --- | --- |
| **启动立即探测 + 每 30 秒后台刷新（推荐）** | 不依赖浏览器是否打开；运行中开关 Tailscale 可自动发现；所有页面共享缓存 | 每个管理服务进程每分钟约 2 次本地轻量探测，时间间隔可预测；前端沿用现有 15 秒轮询读取缓存 |
| 每 5 秒后台刷新 | 状态变化更快可见 | 每分钟约 12 次探测，对家庭服务器此入口的收益有限 |
| 订阅本地状态事件 | 状态变化能更快推送，减少定时进程 | 引入常驻订阅、断线重连及平台差异处理；当前范围暂不采用 |

推荐实现约束：

1. 单次以 `tailscale status --json` 读取本机状态与自身 IP，超时上限 **2 秒**；校验 JSON、运行状态、自身地址及可用性，不能仅凭可执行文件存在或残留 IP 判断已组网。失败和未知状态不可继续提供旧的可切换结果。具体兼容字段按支持的客户端版本用样例测试固定。
2. 首次探测结束后按 **30 秒**间隔继续探测，未安装/已关闭也继续检查，从而自动发现后续安装或启用。探测不重叠、不在请求或逐实例循环中执行；服务关闭时停止并回收后台任务。
3. 快照建议字段：`available`、`state`、`ipv4`、`ipv6`、`selectedIp`、`checkedAt`、`reason`；放在进程内缓存，鉴权 API 只返回本机必要字段，不返回 peer/用户/完整原始状态。
4. 建议新增 `GET /api/network-context` 只读缓存，接入页面首载及现有 **15 秒**刷新周期；缓存未就绪直接返回 unknown，不在 GET 内补跑探测。多标签页不能增加系统探测次数。
5. 正常前台页面、API 成功返回时，按“轮次完成后等待 30 秒 + 单轮最多 2 秒 + 前端最多 15 秒”，状态变化约 **47 秒内**反映；这不是后台休眠标签页或网络中断时的时限保证。
6. 缓存超过 **60 秒**未成功更新即视为过期、不可切换；前端 API 失败同样不能无限保留旧 available，按快照时效自动回退。页面从后台恢复时立即读取缓存。

参考：[Tailscale 官方 CLI 文档](https://tailscale.com/docs/reference/tailscale-cli)说明 `status --json` 提供机器可读状态；自身 IP 与状态字段定义见 [官方 ipnstate 源码](https://github.com/tailscale/tailscale/blob/main/ipn/ipnstate/ipnstate.go)。30 秒周期、2 秒超时及回退方式是本项目的设计建议，并非官方推荐参数。

### 9.4 现状触点

| 触点 | 当前行为与拟改范围 |
| --- | --- |
| `ports.py::_tailscale_ips()` | 已用于本机 IP 识别，执行 `tailscale ip -4/-6`，不能完整判断组网在线状态；新状态探测不要破坏浏览量本机识别语义 |
| `manager_api.py::create_app()` / lifespan | 已有能力检查后台生命周期，新增独立的轻量 Tailscale 缓存任务，不复用完整 Docker/网关能力扫描作为 30 秒任务 |
| `manager_static/app.js` | `POLL_MS=15000`；表头为模板字符串，实例列表通过 `tbodyHtml` 渲染；新增模式与快照状态，使轮询和切换都能重新渲染 |
| `manager_static/helpers.js::LWA.urlHtml()` | 当前输出 `lanUrl`、可选 WSL `hostLanUrl`、`localhostUrl` 与 `routeUrl`；保持局域网分支原样，单独派生 Tailscale 模式链接 |
| `manager_static/style.css` / toast | 新增低视觉权重开关与定位 toast；现有通用 toast 不直接承担鼠标位置锚定，避免影响其它提示 |

### 9.5 WBS（已确认，代码交付）

| ID | 工作包 | 依赖 | 交付物与完成标准 |
| --- | --- | --- | --- |
| **069.01** | 确认交互与边界 | 无 | 确认 §9.2～9.3；固定默认模式、失效回退、链接展示、运行环境边界和检测预算 |
| **069.02** | 本机 Tailscale 状态探测 | 069.01 | 独立探测模块和样例测试：未安装、已安装未登录、关闭、Running、自身 IP 缺失、双栈/IPv6、权限不足、异常 JSON、超时；macOS GUI 安装路径可发现 |
| **069.03** | 初始化、缓存及后台生命周期 | 069.02 | 启动首探、30 秒调度、单飞与2秒超时、原子替换快照、60 秒过期、退出回收；不阻塞事件循环，不影响现有能力任务 |
| **069.04** | 鉴权缓存 API 与页面同步 | 069.03 | 首载、15 秒轮询、页面恢复读取缓存；API 不触发系统探测，未就绪/失败/过期语义一致，多标签复用后端结果 |
| **069.05** | URL 派生与列表模式 | 069.04 | 纯函数生成目标 URL，正确保留协议/两类端口/别名路径/查询参数/IPv6；只变更当前页面链接，局域网回归不变，筛选与轮询维持选择 |
| **069.06** | 表头 toggle 与定位 toast | 069.05 | 红框位置浅色开关、绿/蓝选中态、固定85px宽、文字统一左对齐、右移17px；当前模式文字与鼠标上方精确文案 3 秒、视口约束、连续点击重置、键盘可用；断开自动回退且只提示一次 |
| **069.07** | 集成回归及真实组网验收 | 069.02～069.06 | 用可控时钟验证周期/过期/切换；真实节点验证端口与别名各一例，运行中开关/变更IP、无Tailscale、后台恢复、现有LAN/WSL/回环/HTTPS限制有证据 |
| **069.08** | 用户说明与交付记录 | 069.07 | 更新 `docs/manager-page.md` 的入口、默认行为、检测延迟和适用限制；实施时分配台账编号并填入代码/测试/实机结果，才将状态改为已落地 |

### 9.6 验收标准

- [x] 首次打开默认“局域网”，访问地址的原有链接、别名徽标与布局通过回归。
- [x] 目标位置有浅色开关，绿/蓝两种选中态、固定85px宽、统一文字左对齐及右移17px均已验证，可双向切换；所有实例的端口/别名实际 href 与选中模式一致，Tailscale 模式隐藏“本机”、局域网模式恢复，数字端口不变。
- [x] 无可用 Tailscale 时保持局域网，点击位置上方显示指定文案且 3 秒后消失；重复点击无提示堆叠。
- [x] 点击只读取已同步缓存，系统探测调用计数不随点击、实例数量或页面数量增加。
- [ ] 服务运行中启用、关闭、注销和IP变化可被后台发现；正常前台页面约47秒内同步，关闭后自动回退、恢复后手动切换。
- [x] 超时、服务错误、缓存/API失效不会无限保留可用状态；页面恢复立即同步，退出无残留后台任务。
- [ ] IPv4/IPv6、不同网关端口、无别名实例、WSL及HTTPS限制均有对应测试或实机记录；不把组网状态或原有 passed 徽标解释为尾网远程可达证明。

### 9.7 台账映射与实施边界

| ID | 关系 |
| --- | --- |
| `IMP-069` | 本功能规划编号 |
| `DOC-232` | 标题调整、需求与建议 WBS 记录已完成 |
| `PLN-055` | 用户已确认方案与 WBS，追加 Tailscale 模式隐藏本机链接；规划确认已完成 |
| `DEV-173` | 本机状态探测、缓存/API、模式切换、定位toast和用户说明已交付 |
| `CHK-520` | 另一 Tailscale 节点实际端口/别名访问、HTTPS与平台边界待实机验收 |
| `OPS-227` | Mac旧管理后端重启后，新API与前端同步生效，真实组网探测和页面切换通过 |
| `ADJ-057`～`ADJ-059` | 绿/蓝配色、固定85px宽与文字左对齐、整体右移17px均已完成 |

### 9.8 实施计划与结果（2026-10-29）

**目标**：交付已确认的地址切换，Tailscale 模式隐藏本机链接。
**架构**：独立本机状态探测模块维护进程内快照，FastAPI 生命周期启停工作线程；鉴权只读 API 提供缓存。Vue 复用15秒轮询，纯函数派生链接，独立定位提示不影响其它toast。
**技术栈**：Python 3.13 / FastAPI / threading / 原生 JavaScript / Vue 3 / pytest / Node。

1. 新增 `tests/scripts/test_tailscale_network.py`：状态解析、异常与超时、地址选择、受控时钟过期和后台回收；先观察失败，再实现 `src/local_webpage_access/tailscale_network.py`。命令：`.venv/bin/python -m pytest tests/scripts/test_tailscale_network.py`。
2. 在 `tests/scripts/test_manager_api.py` 增加鉴权、只读缓存和生命周期测试；先失败，再修改 `manager_api.py` 接入缓存和 `/api/network-context`。
3. 在 `tests/scripts/test_manager_static_app.py` 增加URL派生、隐藏本机、双向切换、3秒鼠标定位提示、失效回退/过期与乱序测试；先失败，再修改 `manager_static/helpers.js`、`app.js` 和 `style.css`。
4. 更新 `docs/manager-page.md` 用户说明；执行相关回归、浏览器真实Vue交互检查与全量 `bash tests/gate.sh`；独立审查并修复实质问题。真实tailnet端到端连接仅在具备另一节点的环境下登记实测，不以模拟代替。
5. 更新本规划与根台账，分别记录代码交付和真实组网验收证据，保留尚未具备的实机限制。

**实施结果**：069.01～069.06代码交付，069.07自动化与浏览器部分通过、真实跨节点部分待CHK-520；069.08用户说明与交付记录已更新。相关228项回归通过；全量门禁4751 passed / 23 skipped，Ruff及diff-check通过；真实Vue浏览器11类交互通过，本机真实CLI探测通过，独立审查无阻断问题。运行中开关组网与IP变化使用受控状态测试，未操作真实组网。完整证据与样例截图见[验收记录](../5-checkpoints/2026-10-29-IMP-069/验收记录.md)。2026-10-29交付时未发布、未重启；2026-10-30已按OPS-227重启Mac本地管理服务使功能生效，未修改组网配置或操作实例。


### 9.9 UI 微调与初步交付确认（2026-10-30）

| 范围 | 最终结果 | 状态与验证 |
| --- | --- | --- |
| 局域网选中态 | 浅绿底 `--green-bg`，绿色文字 `--green` | ADJ-057已完成，浅色/深色及悬停通过 |
| Tailscale选中态 | 浅蓝底 `--blue-bg`，蓝色文字 `--primary` | ADJ-057已完成，复用现有页面色值 |
| 固定宽度与对齐 | 固定85px宽；标签左对齐，两种模式文字相对按钮左边的起点均为34px | ADJ-058已完成；切换不改变按钮宽度 |
| 整体右移 | 按自身宽度20%右移17px，左边距5px→22px | ADJ-059已完成，两种模式尺寸和对齐保持一致 |
| 切回局域网 | 恢复原有端口、别名及本机链接 | 真实页面4轮往返及每轮15秒轮询后，39个LAN链接与初始href完全一致；未复现地址残留 |
| Mac本地运行 | 旧管理进程重启后API正常探测本机组网 | OPS-227已完成；真实页面Tailscale模式26个链接正确，13个本机链接按模式隐藏/恢复，13实例保持运行 |

**用户确认**：本功能初步开发完成；本轮UI微调已同步到本表。既有全量门禁4751通过/23跳过为2026-10-29功能交付基线；2026-10-30布局调整后38项前端测试及真实浏览器检查通过，未将旧全量结果冒充UI调整后的全量复跑。另一节点实际连通、HTTPS和平台边界仍按CHK-520验收，不因初步开发完成而标为已通过。


---

## 10. 其它候选与追加模板

### 10.1 新候选进入规则

- 新功能先给出真实场景、用户价值、兼容边界、迁移/回滚和完成证据，再分配新 IMP 编号。
- 不把 GitHub Issue、一次性运维异常或历史“不做”项直接升级为功能。
- 需求触发型候选在未满足启动条件时保持待办，不为清空月度表而开发或关闭。

### 10.2 追加模板

```markdown
## N. IMP-0XX — <一句话标题>

> **状态**：待规划 / 规划中 / 开发中 / 已落地（DEV-0xx）。

### N.1 需求
### N.2 关键决策
### N.3 现状触点
### N.4 WBS（可执行）
### N.5 验收标准
### N.6 task-list 映射
```

---

## 11. 编号与文档约定

| 约定 | 说明 |
| --- | --- |
| 月度文件 | 进行中统一放 `design/3-plans/lwa-新增功能表-YYMM期.md`；收口后迁入 `design/2-achievement/` |
| IMP 号 | 全局递增不复用；本期承接既有 IMP-029/048/049/050 与子项 063.13，不为迁月重编号 |
| 与 task-list | 规划用 `PLN-`，开发用 `DEV-`，验收/检查用 `CHK-`，文档用 `DOC-` |
| 候选状态 | IMP-029/048/049/050 的权威状态分别见 PLN-044/031/032/033 |
| 实机验收 | IMP-063.13 的步骤真相源为 `docs/acceptance-checklist.md`，状态真相源为 CHK-285 |
| 归档条件 | 已完成项有代码/测试证据；未实施候选已关闭或迁入后续真相源；相对链接与 task-list 校验通过 |

---

## 12. IMP-070 — IMP-055 API 对照收敛：范围门控与证据分级（OpenAPI 二期）

> **记录日期**：2026-11-17。**状态**：一期已完成（DEV-176 / CHK-545）；二期已完成（PLN-056 / DEV-177）。
> **来源**：本机 `lwa access review` 的 5 条 WARN 复核。5 条均为既有 IMP-055，其中 3 条 shared-static 实例由默认兜底路径叠加 SPA 回退 HTML 误报，2 条容器实例为真实 API 路径错位。

### 12.1 现象与根因

| 实例 | serving_mode | 命中路径 | 带前缀响应 | 判定 |
| --- | --- | --- | --- | --- |
| voiceprint-v3-demo | shared-static | `/api/`、`/api/v1/` | 200 `text/html`，与 `public/index.html` 同字节数 | 误报 |
| multidevices-arbitration-simulator | shared-static | `/api/`、`/api/v1/` | 200 `text/html`，与 `public/index.html` 同字节数 | 误报 |
| v2 | shared-static | `/api/`、`/api/v1/` | 200 `text/html`，与 `public/index.html` 同字节数 | 误报 |
| prd-review-v035 | container | `/api/auth/me`、`/api/chat/models` | 401 `application/json` | 真实 |
| funasr-workbench | container | `/api/auth/me`、`/api/projects` | 401 `application/json` | 真实 |

根因有三层：

1. `_check_api_paths` 对所有实例执行，而 `shared-static` 没有同源后端，API 对照没有判定对象。
2. 没有从 HTML/JS bundle 发现路径时使用默认 `/api/`、`/api/v1/` 兜底；默认路径本身证据不足，却仍可把实例升为 WARN。
3. `prefixed_route_exists` 只排除 404/空 200，未排除 `text/html`；共享静态服务器的 SPA 回退被当成“API 路由存在”。

### 12.2 已确认决策（2026-11-17）

| 编号 | 决策 | 结论 |
| --- | --- | --- |
| **070.a** | 检查范围 | `serving_mode=shared-static` 不跑 API 对照；仍保留 IMP-023 子资源与端口直达白屏检查 |
| **070.b** | 默认兜底 | 未从页面/JS 发现的路径最多输出 ℹ（`notes`），不判 mismatch、不升 WARN |
| **070.c** | 证据硬化 | 带前缀返回 `text/html` 不算“路由存在”；与 `_fetch_javascript` 的 Content-Type 纪律一致 |
| **070.d** | FastAPI / 数据库 | 技术栈与 `hasDatabase` 只作为“值得查”的正信号，不直接决定告警 |
| **070.e** | OpenAPI | 二期用 `/<alias>/openapi.json` 解释已探测路径的 method（仅 POST 的双 404 改为预期 ℹ）；不把 OpenAPI 独有 path 升 WARN |

### 12.3 一期 WBS（分两步交付）

| 步骤 | ID | 工作包 | 交付物 | 完成标准 |
| --- | --- | --- | --- | --- |
| 1 | **070.01** | 范围门控与告警分级 | `access.review_instance` 跳过 shared-static；`_check_api_paths` 将默认兜底命中改记 `notes` | shared-static 不再产生 `apiFindings`；默认兜底不再升 WARN |
| 2 | **070.02** | 证据硬化与文档 | 新增 HTML Content-Type 判定；带前缀 HTML 回退不计路由；更新 `docs/known-limitations.md` | 3 条静态 WARN 消失、2 条容器 WARN 保留；回归覆盖 HTML 回退与 JSON 真实路由 |

**一期结果（2026-11-17）**：两步均已落地。真实 `lwa access review --json` 由 5 WARN 降为 2 WARN（仅 `prd-review-v035`、`funasr-workbench`），11 个 shared-static 实例均无 `apiFindings`；全量门禁 4979 passed / 23 skipped，ruff 与双 diff-check 全绿。首轮门禁的 `test_hosting` 失败经单独复跑通过，判定为与并行测试的 real-port 争用。证据见 CHK-545。

### 12.4 二期（OpenAPI method 解释，已落地）

| ID | 工作包 | 说明 | 状态 |
| --- | --- | --- | --- |
| **070.03** | FastAPI OpenAPI 发现 | 容器实例尝试 `/<alias>/openapi.json`，失败再试直连口 `/openapi.json`；提取具体 path 的 HTTP method（跳过 `{param}` 模板） | 已落地 |
| **070.04** | 不确定项收敛 | 已探测路径在 OpenAPI 中不含 GET 时，双 GET 404 改为「预期」ℹ，不再标不确定；含 GET 的双 404 仍不确定 | 已落地 |
| **070.05** | 验收与文档 | 覆盖 OpenAPI 开启、关闭/HTML、401 拦截；文档不承诺所有后端都可枚举 | 已落地 |

二期不改一期 WARN 边界：OpenAPI **只解释 method**，不把规范里未在入口 HTML/JS 出现的 path 并入 `discovered`，因此不会让正确使用 `BASE_URL` 的容器误升 WARN。关闭、401/403、HTML 回退、非法 JSON、非 FastAPI 均静默回退一期逻辑。`hasDatabase` / stack 标签不决定告警（070.d）。实施计划见 `design/3-plans/2026-11-17-IMP-070-二期-OpenAPI发现.md`。

边界修复（2026-11-17，BUG-1032～1036）：页面明确写出的 `/api/` 视为发现路径；OpenAPI 须带 `openapi`/`swagger` 且操作对象为 object；拉取不跟随 3xx；仅两端实际 404 才解释为 GET 预期（204 视为路由存在）；查规范时去掉 query、不折叠尾斜杠。

### 12.5 验收标准

- `lwa access review --json` 在现有 runtime 上：shared-static 实例无 `apiFindings`，原有 3 条 WARN 消失；`prd-review-v035`、`funasr-workbench` 保持 WARN。
- 带前缀 `text/html` 不构成 mismatch；带前缀非 404 的 JSON（401/405/422 等）仍可判错位。
- 默认兜底路径最多出现在 `notes`，不进入 `findings`、不改变实例状态。
- IMP-023 子资源与 `portDirectBlank` 行为不变。
- 相关回归与全量门禁通过；文档口径与实现一致。
- 二期：页面发现的仅 POST 路径在 OpenAPI 标明无 GET 时不再标不确定；OpenAPI 不可用时一期 uncertain 不变；OpenAPI 独有 path 不升 WARN。

### 12.6 task-list 映射

| ID | 关系 |
| --- | --- |
| `IMP-070` | 本功能规划编号 |
| `DEV-176` | 一期两步实施 |
| `CHK-545` | 回归与真实 runtime 复核 |
| `DOC-246` | 设计文档与 known-limitations 更新 |
| `PLN-056` | 二期 OpenAPI（已完成） |
| `DEV-177` | 二期 OpenAPI method 解释实施 |
| `CHK-546` | 二期回归与 runtime 复核 |
| `DOC-247` | 二期 known-limitations / FAQ / 技能口径 |
| `BUG-1032`～`BUG-1036` | 二期边界：`/api/` 漏报、假 OpenAPI、跨别名重定向、204 误解释、路径匹配 |
| `CHK-548` | 边界修复回归与 runtime 复核 |
| `DOC-249` | 边界口径同步 known-limitations / FAQ |

---

## 变更日志

| 日期 | 变更 |
| --- | --- |
| 2026-11-17 | IMP-070 二期边界修复：页面 `/api/` 可发现并升 WARN；OpenAPI 须带规范标识且操作对象为 object；拉取不跟随 3xx；仅两端实际 404 才解释 GET 预期；路径去 query、不折叠尾斜杠。台账：BUG-1032～1036 / CHK-548 / DOC-249。 |
| 2026-11-17 | IMP-070 二期落地：OpenAPI method 解释双 GET 404（仅 POST 改为预期 ℹ），不把 OpenAPI 独有 path 升 WARN；关闭/401/HTML 静默回退。台账：DEV-177 / CHK-546 / DOC-247，PLN-056 完成。 |
| 2026-11-17 | 新增 IMP-070：IMP-055 API 对照收敛。一期分两步——shared-static 跳过 API 对照、默认兜底降 ℹ、带前缀 text/html 不算路由；二期规划 FastAPI OpenAPI 发现。来源为本机 5 条 WARN 中 3 条静态实例误报复核。台账：DEV-176 / CHK-545 / DOC-246 / PLN-056。 |
| 2026-10-30 | 用户确认IMP-069初步开发完成；同步ADJ-057～059最终UI：绿/蓝选中态、85px固定宽、统一左对齐、整体右移17px（左边距22px）。补充OPS-227 Mac重启生效及真实切换验证，CHK-520跨节点实机继续待办。 |
| 2026-10-29 | 用户确认IMP-069方案与WBS并追加Tailscale模式隐藏本机链接。DEV-173代码交付；全门禁4751通过/23跳过、浏览器11类交互通过、独立审查无阻断。跨节点实机验收单独保留CHK-520待办。 |
| 2026-10-29 | 标题调整为2610期，保留文件名和历史记录；新增IMP-069管理页局域网/Tailscale地址切换，记录用户需求、30秒后台检测建议、缓存/API与交互边界、8项待确认WBS及验收标准；模板和编号约定顺延为§10/§11。 |
| 2026-09-01 | 建档：按用户确认的方案 A，从已归档 2608 主账迁入 IMP-029、IMP-048～050 与 IMP-063.13；补全五项需求、决策门槛、WBS、验收和 task-list 映射。新增 PLN-044 跟踪 IMP-029，新增 CHK-285 跟踪 063.13；PLN-031～033 继续跟踪 048～050。 |
| 2026-09-02 | 追加安全评审复核中期改善三项：IMP-066（Flask/Django 生产服务器模板）、IMP-067（nginx 入口收敛为兼容读取）、IMP-068（Ubuntu 22.04 Python 3.13 可执行安装路径）；新增 PLN-046～048 跟踪。来源为 20 项安全评审复核结论的第 9/13/14 条；第 1/2/3 条维持现有产品设计与已验证结论，不改行为。原 §6/§7 顺延为 §9/§10。 |
| 2026-09-11 | IMP-048 范围更新：正向源类型切换（zip→folder/git、zip/folder→git，`--from-dir/--from-git --update` 换源不换实例）已随 V0.8.12 / GitHub issue #28 落地（含 BUG-629 内容一致仍切换身份的补漏）；剩余范围为反向转换与管理页入口，PLN-031 继续跟踪。 |
| 2026-09-02 | 用户确认方案 B：补记 Inbox 继续对可确定 `tiny/small` 纯静态、SPA 与容器实例自动启动，不增显式确认；将 IMP-066～068 从粗粒度候选补全为已拍板实施规划，明确 Gunicorn 平台补齐与 WSGI 推断、nginx 新写入/旧读取/updater 迁移分层、Ubuntu 22.04 uv + `--seed` venv + issue #27 update 闭环；PLN-046～048 规划可收口，后续实施另开 DEV。 |
