---
name: lwa-review-access-urls
description: >-
  Refresh and review the real availability of lwa loopback, LAN, and path-alias URLs after upgrades, network changes, or gateway switches. Use when links stop opening, lwa doctor reports lan_url_stale, a path alias is blank while the port URL works, or a rebuild may be needed for SPA base-path issue IMP-023.
---

# lwa-review-access-urls

> 升级、换网或网关切换后，复核各实例声明访问地址的**真实可用性**，并在必要时安全触发重建。

## 何时触发

- 刚执行 `lwa update` / `lwa gateway switch` / `lwa gateway on`，或换 Wi-Fi / DHCP 后管理页「端口」打不开。
- `lwa doctor` 报 `lan_url_stale` WARN，或 `doctor --access` / `access review` 标出 IMP-023，或报告出现「API 路径错位（IMP-055）」与 ℹ 提示。
- 用户问：「局域网链接失效」「别名白屏但端口正常」「升级后地址对不对」。

## 输入

1. `lwa access review --json` 或 `lwa doctor --access --json` 的报告。
2. 实例 `local-web.json` 中的 `lanUrl`、`routeUrl`、hostPort 与路径别名。
3. 当前 LAN IP、网关后端（`caddy` / `builtin`）与最近的 update / 换网 / switch 操作。
4. 用户是否明确同意对 IMP-023 命中实例执行 rebuild。

## 可见范围新模型（visibility v1）口径

新版工作区默认 `management.scope=local`、`managerHost/instanceBindHost=127.0.0.1`，实例访问地址以 `lwa access show [id] --json` / `lwa access status --json` 的授权与路由核实结果为准（`recommendedUrls` 区分 `loopback`/`private-lan`/`private-tailscale`/`public-*`）：
- 不要仅凭 manifest 里的旧 `lanUrl` 判断可用性；LAN/Tailscale/公网未授权或已撤回时 `lwa access show` 会给出 `addressWarnings` 与状态原因，`lwa access review` 的旧式 LAN/别名探活不替代可见范围授权。
- 公网入口必须先启用 `lwa access outlet --enable` 并逐实例 `lwa access set <id> public --mode direct|loopback --listen-host <ip> --listen-port <port>` 预览确认；`loopback` 只是回环回源（不是互联网链接），`direct` 实际协议为 http，不宣称 TLS/外部可达。
- 管理面默认仅本机，`lwa manager on` / `status` 不再输出虚假 LAN 入口；需要 LAN 管理时由维护者用 `lwa manager visibility set lan --network <CIDR>` 预览确认。
- 旧工作区（无 `visibility` 段）先提示 `lwa workspace visibility-migrate-preview --json`，不要用 `lwa init --force` 覆盖或显式 `--visibility` 强行升级。

## 安全边界（默认只读）

| 操作 | 默认 | 说明 |
| --- | --- | --- |
| `lwa access lan show` | **只读** | 查看当前选中的 LAN IP、策略和候选网卡 |
| `lwa access lan set <IP>` / `lwa access lan auto` | 写盘 | 按用户要求固定工作区 LAN IP 或恢复自动，随后刷新入口 |
| `lwa access refresh` | 写盘 | 重写 `lanUrl`/`routeUrl`；`gatewayTls: internal` 且 Caddy 已在线时，还会重载仍绑旧 IP 的 8443/9443。不 rebuild、不改业务代码。关掉的网关不会被拉起 |
| `lwa access review` | **只读** | HTTP 探活 + SPA 别名资源错位检测（IMP-023：空 200 / 404 / 错误 MIME）+ container 实例的绝对 API 路径对照（IMP-055）；会对实例入口发不带凭据的 GET 探针（带 `__lwa_probe=1`）；不改文件 |
| `lwa doctor --access` | 只读复核 | 复用同一套 `review_access()`，不另写探测 |
| `--rebuild-if-needed` | **显式才写** | 仅对 IMP-023 命中实例 rebuild；**必须**经用户确认 |

多网卡下先运行 `lwa access lan show`。自动策略优先有线、其次 Wi-Fi，同类按接口顺序。用户指定地址时用 `lwa access lan set <IP>`，恢复默认用 `lwa access lan auto`。接口枚举不可用时，UDP 源地址仅供诊断，不能作为自动 LAN 地址；「无候选」与「来源未验证」都不会清空旧链接或重载在线 Caddy。`lanUrl` 与 `routeUrl` 必须一起核查，本机 HTTP 200 不代表独立 LAN 客户端可达。

禁止把 DHCP / LAN IP 漂移解读为必须 rebuild。只有 IMP-023（绝对路径子资源相对带前缀错位：空 200 / 404 / 错误 MIME）才建议重建。

## 推荐流程

```bash
# 1. 用当前 LAN IP 刷新落盘地址（换网 / update 后）
lwa access refresh

# 2. 轻量复核（回环 + lanUrl + routeUrl + SPA 子资源 + container 实例 API 路径）
lwa access review --json

# 或与 doctor 合并：
lwa doctor --access --json

# 3. 仅当报告明确 IMP-023 / needsRebuild 时，经确认后：
lwa access review --rebuild-if-needed
# 或对单个实例：
lwa rebuild <id>

# 4. 有独立 LAN 设备的实测结果时（可选，DEV-168）：记录外部观测，
#    仅协议/端口/路径与当前入口一致且网络指纹未变才升格「已从其他设备验证」
lwa access record-observation <id> --vantage lan-client --protocol http \
    --evidence content-match --status 200
```

升级路径（IMP-038）：`lwa update` 在重启 manager/daemon **之后**固定 refresh，默认轻量 review；
可用 `--no-review-access` 跳过复核。`--dry-run` 不探测、不写盘。

常驻自愈（IMP-040）：管理页列表读时合成当前 `lanUrl`；漂移后节流落盘。仍可用本 skill 做显式复核。

## 错误分层

1. **安装/升级失败**（pip、配置迁移）→ 查 `lwa update --json` 的 `pip` / `migrateConfig` 步骤。
2. **地址漂移**（`lan_url_stale` / `lanUrlStale`）→ `access refresh`；不必 rebuild。
3. **服务未起**（回环探活失败）→ `lwa start` / 查 run 日志；与 LAN 无关。
4. **`[SKIP] desiredState=stopped`**（BUG-301）→ 用户主动停止的实例，属预期，不计入 FAIL；需复核时先 `lwa start`。
5. **IMP-023 别名资源错位**（空 200 / 404 / 错误 MIME）→ 修前端 `base` 后显式 `--rebuild-if-needed` 或 `lwa rebuild`。
6. **端口双开 / 后端不一致 / 网关残留** → 优先 `lwa gateway switch <caddy|builtin>`（IMP-037）；仅启停 master 用 `lwa gateway on/off`；并用 `doctor` 的 `backend_handoff` 核对。
7. **IMP-055 API 路径错位**（仅 container 实例；`apiFindings[].mismatch=true`，文末「API 路径错位（IMP-055）」段列出实例）→ 前端写死了绝对 API 路径，需应用侧改造（API 客户端从 `BASE_URL` 派生）。`--rebuild-if-needed` 只处理 IMP-023，修不了它，不要据此 rebuild。
8. **ℹ 提示**（实例的 `notes`，不升 WARN、不影响 overall）→「API 路径仅以 GET 探测无法判定…不确定，不计错位」「OpenAPI 标明…GET 404 为预期」「默认兜底路径…仅提示、不计错位」「带前缀探测只得到 HTML 回退」「端口直达…会白屏」等：如实转述，不当故障、不据此 rebuild。

## 输出

- 向用户返回：当前 LAN IP、漂移实例、复核 overall、是否需要 rebuild，以及 API 路径错位（需应用侧改造）与 ℹ 提示的转述。
- **不**自动删除实例、**不**改 `data/`、**不**在未确认时 rebuild。

## 禁止事项

- 不把 LAN IP 漂移当成必须 rebuild；先用 `lwa access refresh` 更新地址。
- 不在用户未确认时传 `--rebuild-if-needed`，也不批量重启与 IMP-023 无关的实例。
- 不通过删除实例、清空 `data/` 或手写主 `Caddyfile` 修复访问地址。
- 不将内部探针请求计为真实访问量。

## 示例对话

> 用户：换 Wi-Fi 后局域网链接都打不开，别名也白屏。
> Agent：先执行 `lwa access refresh`，再用 `lwa access review --json` 区分地址漂移、服务未起与 IMP-023。只有报告标记 `needsRebuild` 且你确认后，才会执行 `--rebuild-if-needed`。
