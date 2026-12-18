# LWA Agent 部署闭环指南

> 适用版本：V0.10.10。面向通过 `/api/agent/v1/*`（或 `lwa mcp` 适配器）操作 LWA 的 Agent。
> 前置阅读：`quickstart.md`（三条底线与工作区确认）。

## 1. 部署是一个两段式闭环：plan → apply → 轮询 operation

**不要**期待一次调用完成部署。正确顺序：

1. `lwa_plan_deployment`（`POST /api/agent/v1/plans`）——预检并生成计划：
   - `intent: "create"`：新建实例；**不得**携带 `targetInstanceId` / `expectedRevision`。
   - `intent: "update"`：更新既有实例；**必须**携带 `targetInstanceId` 与
     `expectedRevision`（用 `lwa_get_instance` 读到的当前 `revision`）；不接受 `displayName`。
   - 返回 `PlanRecord`：`planId`、`risks`（保留数据 / 入口变更 / 可能停机 / 能力缺口）、
     `requiredCapabilities`、`expiresAt`（计划有效期 30 分钟，过期须重新 plan）。
2. **先把 `risks` 呈现给用户**（尤其 `possibleDowntime` / `capabilityGaps`），确认后再 apply。
3. `lwa_apply_deployment`（`POST /api/agent/v1/deployments`）——受理部署，返回
   `OperationAccepted{operationId, status}`。受理 ≠ 完成。
4. `lwa_get_operation` 轮询，直到 `status` 进入终态：
   - `succeeded`：完成，`result` 里有实例信息；用 `lwa_get_access_urls` 取访问地址。
   - `failed` / `interrupted`：读 `error`（见 troubleshooting.md），修复后用**新的 plan**
     重试，不要裸重放。
   - `needs_input`：操作暂停等待人工；只能 `lwa_cancel_operation` 取消，然后用新计划重来。

## 2. 幂等键规则（写操作必带）

- `apply` 与所有生命周期工具（start/stop/restart/rebuild）都要求 `idempotencyKey`。
- 同一 `idempotencyKey` + 相同请求内容 → 返回**同一个** operation（安全重试）。
- 同一 `idempotencyKey` + **不同**请求内容 → `idempotency_conflict`（409）。
- 建议：`uuid4` 生成一次，本次部署的重试全程复用；换意图必须换键。
- 生命周期工具还带 `expectedRevision`：先 `lwa_get_instance` 读 `revision` 再提交；
  过期会得 `revision_conflict`，重新读取后再试。

## 3. 来源（source）限制

| 类型 | 形状 | 限制 |
| --- | --- | --- |
| `server_directory` | `{type, path}` | LWA **服务器**上的绝对路径，须落在管理员配置的 `allowedSourceRoots` 内 |
| `git` | `{type, url, ref?, subdir?}` | 仅 HTTPS `github.com`；clone 超时 180s |
| `artifact` | `{type, artifactId}` | M2 才可用，当前会失败 |

## 4. 部署后

- `lwa_get_access_urls` 返回的是**当前可见范围模型下**授权的入口（`localhost`/`lan`/`tailscale`/`public`，可用 `perspective` 过滤；条目含 `routeScope`/`accessMode`/`listenHost`/`listenPort`/`effective`）；`clientReachability=unknown` 只是提示，请自行验证客户端可达性。已撤回/未授权的 LAN 历史地址会被过滤并标记 `filteredHistoricalLanUrl`。
- `lwa_get_instance` 的 `visibility` 与 Capabilities 返回的 `visibility`/`visibilitySnapshot` 是脱敏只读快照；`GET /api/agent/v1/visibility` 与 `POST /api/agent/v1/visibility/preview` 分别提供只读快照与预览。Agent 没有可见范围写入权限；需要修改时把预览（含确认摘要/阻断原因）交给维护者在管理页或 CLI 确认。
- 部署 operation 成功结果包含 `visibility`（含路由元数据与脱敏快照）；Agent 临时 zip 传输不会改变实例真实来源身份（folder/git 身份仍写回 manifest 与可见范围记录）。
- 服务器运行在 WSL2 NAT 模式时，`lan` 条目仅 Windows 宿主可达，须以 `GET /api/instances` 的 `lanReachability` / `hostLanUrl` 或 `lwa doctor` 的 `wsl_lan_exposure` 判断真实局域网入口。
- `lwa_get_logs`（`instanceId` 或 `operationId` 二选一）排查运行问题。
