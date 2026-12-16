# 可见范围基线样本（W00.01）

本目录保存 `V0.10.4-Build7107` / `07c8c28` 旧工作区的脱敏输入，供
`tests/scripts/test_visibility_baseline.py` 与后续 W09 迁移预览复用。样本与生产
`runtime/` 完全解耦，不依赖仓库根之外的任何路径。

## 文件

| 文件 | 来源 | 说明 |
| --- | --- | --- |
| `legacy-local-web.yml` | 生产 `runtime/local-web.yml` 脱敏副本 | 保留旧默认：`managerHost: 0.0.0.0`、`staticGateway: caddy`、`gatewayTls: internal`、`gatewayPlainPort: 8080`、`instanceBindHost: 0.0.0.0`、`profile: full`。无任何可见范围字段。 |
| `legacy-registry-schema8.sqlite` | 生产 `runtime/registry/local-web.db` 只读备份后裁剪脱敏 | `schema_version=8`，4 个实例（静态×2、Docker Compose×2），全部带路径别名、`running`；每实例保留最近 2 条事件、2 条构建记录与 1 条资源记录。 |

生成脚本（本机忽略目录，不随仓库提交）：
`design/5-checkpoints/2026-12-16-w00-baseline/build_fixture.py`。

## 脱敏规则

- 生产工作区绝对路径前缀（`.../local-webpage-access/runtime`）→ `/workspace/runtime`。
- 夹具实例（生产 ID 与名称已替换为中立占位值）：

| 夹具 ID | 类型 |
| --- | --- |
| `legacy-static-a` | shared-static，caddy 别名 |
| `legacy-static-b` | shared-static，caddy 别名 |
| `legacy-docker-a` | docker-compose，`internal_port=8000` |
| `legacy-docker-b` | docker-compose，`internal_port=8000` |

- 非特殊 IPv4 字面量 → 文档地址 `192.0.2.10`（保留绑定语义所需的 `0.0.0.0` 与
  `127.0.0.1`）；`serviceUser` → `lwa-demo`；`nodeFallbackPaths` → `/opt/lwa/node/bin/node`；
  `manualLanIp` → `null`；`buildProxy` → 停用且 URL 为空；`allowedSourceRoots` → 空列表；
  `workspace_id` → 32 个零后接 1。
- 容器 ID、镜像 ID、构建 `image_id` / `image_ref` 用 SHA-256 派生占位值。
- 其余实例（含真实 IP、个人名称与容器哈希）已删除；夹具整体不含 `/Users/`、
  用户名、真实局域网 IP 或生产容器标识。

## 指纹（SHA-256）

```text
1d205f6bfae2177eff716dca4da7e16c958908a23abdbcf3e060d72e59eaeeee  legacy-local-web.yml
a945e64df5f56476e79ee65da228bfc05982cc15152df39a987230e8db7c5551  legacy-registry-schema8.sqlite
```