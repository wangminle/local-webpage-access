# HTTPS 传输加密（gatewayTls）

> 适用版本：V0.10.13（HTTPS 自 V0.9.0 起；V0.9.1 起 LAN IP 漂移会重载在线 Caddy 的 TLS 站点绑定）。
> 目标：为已授权的私网入口提供 HTTPS。公网专用入口的协议和加密方式见文末。

## 1. 支持矩阵

| 网关 | gatewayTls=internal | 说明 |
| --- | --- | --- |
| caddy | ✅ | Caddy 内嵌 CA（internal CA）自动签发，证书 SAN 覆盖 `127.0.0.1` 与当前 LAN IP；WSL NAT 下另含 Windows 物理网卡 IP（guest 不绑定该地址），此时三个地址落在**同一张**由工作区 CA 根直签的证书上（见 §7，需 guest 内有 `openssl`） |
| builtin | ❌ | `http.server` 无 TLS 能力；配置校验直接拒绝 `builtin + gatewayTls=internal` |
| nginx | — | 已收敛（IMP-067）：不再是合法新值；旧配置加载时按 builtin 兼容，`lwa update` 自动迁移 |

TLS 失败（证书损坏、TLS 协议错误、端口连接被拒、唯一入口不可达）时 `lwa gateway on` **显式报错，绝不静默回退明文**。仅当同一入口组（如同一实例或管理面）已存在至少一个验证通过的健康 HTTPS 入口（例如 Tailscale IPv4 正常），且仅 Tailscale IPv6 自连探针遭遇超时或网络不可达时，`gateway on` 才将其降级为非阻断告警并在 `lwa doctor` 的 `gateway_tls` 中标为 `WARN`（未验证通过的 IPv6 地址不列入“验证通过”清单）。

> **新模型边界**：新工作区模板（`lwa init` / `new_workspace_config_text()`）默认 `managerHost: 127.0.0.1` 与 `instanceBindHost: 127.0.0.1`，要求实例后端始终只监听回环。旧配置中的 `instanceBindHost: 0.0.0.0`（以及 manager 通配监听）仅适用于旧模型/旧工作区；新模型管理面与实例均不开放全网直连，不要为 LAN 访问改回 `0.0.0.0`，应使用可见范围私网授权、管理面范围与受限网关路由（见 §5 与[安全边界](security-boundary.md)）。

## 2. 开启步骤

`local-web.yml`：

```yaml
staticGateway: caddy      # 前置条件
gatewayTls: internal      # off（现状，明文）| internal
gatewayTlsPort: 8443      # HTTPS 别名入口
managerTlsPort: 9443      # 管理面独立 HTTPS origin（不是同源 /manager/ 路径）
# gatewayPlainPort: 8080  # 可选保留明文入口——非安全边界，默认不设（关闭）
# 新工作区模板固定为 127.0.0.1；仅旧模型在确需实例直连时才使用 0.0.0.0
instanceBindHost: 127.0.0.1
```

然后：

```bash
lwa gateway on            # 首次启动会初始化 internal CA 并签发证书
lwa manager on            # 启动本机管理服务，远程管理还需单独授权
lwa ca export             # 导出根证书 + SHA-256 指纹 + 各平台安装指引
lwa doctor                # gateway_tls 检查项：根证书/https 验证/明文收敛
```

**启用 HTTPS 不会自动授予 LAN 或 Tailscale 访问权限。** 新工作区的管理页和每个应用分别授权。按[命令参考](cli-reference.md)预览、确认后，核对网关实际生效的入口。

- 执行 `lwa access show <ID> --json` 查看应用地址。别名示例为 `https://<LAN-IP>:8443/<alias>/`，无别名的根路径应用使用独立的私网网关端口。
- 执行 `lwa manager visibility show --json` 查看管理范围。授权 LAN 并通过来源与证书检查后，默认管理入口为 `https://<LAN-IP>:9443/`。本机仍可访问 `http://127.0.0.1:17800/`。
- Tailscale 入口还需核实组网路径。使用该入口显示的完整地址，IPv6 字面量需放在方括号内。客户端同样需要信任工作区根证书。

## 3. 客户端信任（必做）

Caddy internal CA 的根证书**不会**被客户端自动信任（Caddy 官方 Automatic HTTPS 文档明确：服务端自动安装只覆盖本机系统，不保证其他客户端）。两步：

1. `lwa ca export --out lwa-root-ca.crt` 拷贝到客户端（注意核对打印的 SHA-256 指纹，防导出/传输环节被替换）；
2. 按命令输出的指引安装并**完全信任**（macOS 钥匙串 / Windows 证书存储 / Linux update-ca-certificates / Firefox 单独信任库 / iOS 证书信任设置 / Android CA 证书）。

**禁止**「点穿浏览器证书告警」继续访问——那等于把明文中间人攻击升级为换证书中间人攻击。未安装根证书时看到的告警就是应有的行为。

curl / Agent 客户端：`curl --cacert lwa-root-ca.crt https://…`；Python：`ssl.create_default_context()` 后 `load_verify_locations(cafile=…)`。LWA 自身探活（`lwa access review`、别名活验证、gateway 启动验证）已内置根证书验证——错误证书按失败呈现。

## 4. 明文入口收敛

| 通道 | TLS 开启后 |
| --- | --- |
| 别名入口 :8080 | 默认关闭（除非显式设 `gatewayPlainPort`；保留时**不是安全边界**——IP 访问无 HSTS，重定向可被在径剥离） |
| manager :17800 | 新模型绑定强制收敛 `127.0.0.1`（显式 `--host` 除 `127.0.0.1` 外直接拒绝启动；LAN 经 `https://<ip>:9443/` 反代）；旧模型才可能使用 `0.0.0.0` 明文管理监听，仅作排障保留，生产勿用 |
| 实例直连 :18000+ | 新模型固定 `127.0.0.1`（见 §5）；仅旧模型可由 `instanceBindHost` 决定 |

网关到实例后端的回环连接仍可使用 HTTP。额外开启的明文入口和公网直开端口不会因为启用内部 HTTPS 而自动加密。

## 5. 实例直连收敛（instanceBindHost）

设 `127.0.0.1` 后三处同步绑定：builtin 网关 `--bind`、Caddy 站点块 `bind`、Docker 端口发布 `127.0.0.1:<host>:<container>`（IPv6 需 `::1`）。收敛后：

- LAN 设备只能通过各自获准的网关入口访问，可能同时存在别名、管理和根路径应用端口。
- `lanUrl` 的直连语义退化（直连口仅本机可达）。**新模型工作区保持 `instanceBindHost: 127.0.0.1`，不得改回 `0.0.0.0`**：LAN/Tailscale 访问通过可见范围私网授权与工作区 Caddy 的受限网关路由提供。有别名时设置持久别名（`lwa alias set <ID> <别名>`）并走 `/<别名>/`；无别名的根路径实例由 LWA 为其分配受限网关专用端口，不能暴露实例后端端口。授权并查看实际生效入口可用 `lwa access set <ID> --private lan --lan-network <本机子网> --preview --json`（确认后）与 `lwa access show <ID> --json`，必要时先 `lwa gateway on`。旧模型工作区才可能在 `instanceBindHost=0.0.0.0` 与别名之间取舍；已有旧工作区建议按迁移手册升级到新模型。
- `lwa access review` 在 `lanUrl` 探活失败时只报「lanUrl … 探活失败」（WARN），`lwa doctor` 的 `gateway_tls` 只说明「实例直连已收敛绑定 127.0.0.1」——两者不会给出放宽绑定的建议；新模型请按上面的私网授权、别名或受限根路径入口排查。

**Docker/防火墙注意**（官方 Docker 文档 Packet filtering and firewalls）：Docker 发布端口的流量在 iptables FORWARD 链处理，可能绕过普通 ufw 规则——收敛与否都以**实际端口扫描**为准做验收；显式 host-ip 发布（`instanceBindHost=127.0.0.1`）只绑该地址，是比防火墙规则更可靠的收敛方式。IPv6 同理：Caddy 端口通配监听双栈，Docker 显式 `127.0.0.1` 发布不会开放 v6。

## 6. 反代与鉴权语义

- 新模型按管理范围、来源和入口核实访问条件。携带转发头的请求即使来自回环，也不能获得本机直连待遇。
- 获准来源可在没有令牌时加载管理页外壳、静态资源及基础健康信息。远程业务 API 读写和本机管理写入均需有效管理令牌。详见[安全边界](security-boundary.md)。
- Agent 的本机通道仍需独立凭据，管理面授权不会开放远程 Agent。
- Cookie 语义：管理页凭据是 Bearer token（无 Cookie 会话），端口构成的 origin 区分用于避免与实例入口同源；如未来引入 Cookie 需重新评审（Cookie 不按端口隔离）。

## 7. LAN IP 变化与运维

新模型下先执行 `lwa access refresh`，再用 `lwa access show <ID> --json` 和 `lwa manager visibility show --json` 分别核对入口。地址变化时以实际生效的路由和监听为准。证书中保留的名称不代表对应入口仍然可用。

### 旧模型的地址同步与 WSL 兼容行为

Tailscale HTTPS 主机同步覆盖别名和管理面两个端口。已有配置首次补齐时执行
`lwa access refresh`，无需重建业务实例。网关使用 30 秒进程内探测缓存并串行合并
并发探测；地址变化或明确断开后，在下一次地址刷新中更新配置，无变化时不重载。
自动刷新沿用现有 `lanIpStrategy: auto` 的管理页/daemon 检查；手工 LAN 策略不会自动
改写实例地址（需显式执行 `lwa access refresh`），但管理页/daemon 周期检查仍会按
`manualLanIp` 同步在线 Caddy 的 TLS 主机集合（含晚于网关上线的 Tailscale 地址），
网关关闭时不会被拉起。LAN 探测失败时，地址刷新保留现有 manifest 和在线 Caddy 配置。
Tailscale 探测超时、权限或命令错误、控制面暂时离线时，重算 TLS 主机集合仍会保留旧名称，
排除遗留的 benchmark 地址，并可加入当前已确认的 LAN 地址。
首次启动无 LAN 地址时仍可生成已探测到的 Tailscale 入口。这里的本机状态检测
不证明其他 tailnet 节点已获 ACL/防火墙访问权限，实际访问应由另一节点验证。

证书 SAN 覆盖签发时的 LAN IP。WSL NAT 下还会纳入 Windows 物理网卡 IP；该地址不属于 guest，Caddy 对这些额外名称使用 `bind 0.0.0.0`，不会尝试绑定 Windows IP。`lanIpStrategy: auto` 时，地址刷新（管理页列表节流、daemon 周期检查或 `lwa access refresh`）若发现主 Caddyfile 的 8443/9443 仍绑旧 IP 或只剩回环，且 Caddy 已在线，会按当前 LAN IP 重写并 reload；两个端口分别判断，不会因为别名入口已更新就放过管理面。网关处于关闭状态时不会被这次检查重新拉起，下次 `lwa gateway on` 会按当前 IP 重写。reload 失败时 manifest 已更新，可再执行 `lwa gateway on`。固定 IP 环境建议 `lanIpStrategy: manual` + `manualLanIp`。WSL 上 `manualLanIp` 只作为局域网候选，不会把 guest `lanUrl` 改成 Windows 地址。

**WSL NAT 的单张多 SAN 证书**：浏览器 / curl / Python 按 IP 字面量访问时不发送 SNI，Caddy 对无 SNI 连接按**连接的本地地址**选证书；经 Windows portproxy 到达 guest 的连接本地地址只会是 guest 或回环，若回环、guest、Windows IP 各签一张证书，客户端按 Windows IP 校验时永远拿到的是另一张（BUG-944）。因此只要入口地址里含有不属于 guest 的地址，LWA 就用工作区 CA 根（`run/caddy-data/caddy/pki/authorities/local/root.{crt,key}`，与 `lwa ca export` 同一根；全新工作区由 LWA 先行生成，Caddy 之后沿用）直签一张覆盖全部入口地址的叶证书，写到 `run/tls/entry/`（私钥 0600），Caddyfile 用 `tls <cert> <key>` 引用。guest IP 漂移、根证书变化或剩余有效期不足 400 天时在下一次渲染重签，并以 `caddy reload --force` 让 Caddy 重新读文件。签发依赖 guest 内的 `openssl`（Debian/Ubuntu 默认带有）；缺失或签发失败时退回逐地址 `tls internal` 并在网关日志以 `BUG-944` 字样告警——此时本机与 guest 地址仍正常，只有按 Windows IP 访问的 HTTPS 会报证书名称不匹配。非 WSL 主机（回环与 LAN IP 都是本机地址）不受影响，仍按地址逐张签发。

### 从至少两台设备验收

以下示例假设已授权 LAN 管理和一个带别名的应用，并使用默认端口。

1. 安装根证书后 `https://<ip>:8443/<alias>/` 与 `https://<ip>:9443/` 无告警；
2. 未装证书的设备得到硬告警；
3. 明文拒绝：`http://<ip>:8080`（默认关）、`http://<ip>:17800`（回环化）不可达；
4. 无旁路：`instanceBindHost=127.0.0.1` 时 LAN 无法直连实例后端，实际网关监听与已授权路由逐项对应；
5. `lwa services restart` 后 TLS 入口恢复；证书目录损坏时 gateway 启动显式报错不降级。

证书更新中断后，下一次证书渲染、Caddy 启动或 reload 会先恢复完整的旧证书组，再判断是否重签；恢复后 reload 会强制重新读取证书。若恢复失败，将保留恢复记录并取消本次启动或 reload，避免加载不配对的证书和私钥。请检查工作区磁盘空间、读写权限及网关日志后重试；不要手动删除 `run/tls/entry/` 中的恢复记录。

## 8. 远程 Agent 状态

HTTPS 启用**不自动开放远程 Agent**——仍需 M2 独立身份、scope/实例 ACL 与远程协议验收（`agent-info.json` 的发现端点仍仅声明本机 stdio 通道）。

## 可见范围与 HTTPS 边界

- 管理面使用远程范围（`lan` / `tailscale`）时需要内部 HTTPS 管理与可信证书校验；没有可信 HTTPS 路径时不会回退为明文远程管理，本机回环恢复通道保持可用。
- 内部 CA 证书需要客户端信任；服务器证书需匹配授权地址名称且私钥匹配。未信任 CA 的客户端不能完成远程管理操作。
- 公网 `direct`/`loopback` 专用入口目前实际协议为 `http`（由上层运维代理/隧道自行提供 TLS），LWA 不会为公开实例自动签发可信公网证书；不要将内部 CA 当作公网可信证书。
- 应用公网发布不产生管理路由；管理面 HTTPS 端口与公开入口端口规则相互独立。
