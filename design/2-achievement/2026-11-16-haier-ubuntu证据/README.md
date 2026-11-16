# haier-ubuntu 验收原始证据（2026-11-16）

来源：`haier-ubuntu` 上的隔离目录 `~/lwa-accept-20261116/`（验收结束后按 §5 清理）。文件为命令 stdout/stderr 原样拷回，未改动内容。

| 文件 | 对应步骤 |
| --- | --- |
| `evidence-A1-prod.txt` / `evidence-A1-prod.json` / `.json.stderr` | §2.1 生产工作区 `access review`（文本 + JSON） |
| `evidence-A1-isolated.txt` / `evidence-A1-isolated.json` | §2.2 隔离工作区构造（notes-only OK / findings WARN） |
| `evidence-A1-stop-b.txt` / `evidence-A1-isolated-ok.json` | §2.2 停用 WARN 实例后 notes-only 总体仍 OK |
| `evidence-A2-pytest.log` | §2.3 第一轮全量 pytest（缺 mcp/pip 前置，15 failed） |
| `evidence-A2-pytest-rerun.log` | §2.3 第二轮全量 pytest（补 mcp + pip 后） |
| `evidence-B1-rebuild-block.txt` / `evidence-B1-restart.txt` | §3.2 rebuild / restart 阻断 |
| `evidence-B2-refuse.txt` | §3.3 差异拒绝（只列键名） |
| `evidence-B3-record.txt` | §3.5 一致后补记 last-good |
| `evidence-B4-rebuild-ok.txt` | §3.6 放行重建 |
| `evidence-B5-force.txt` | §3.4 `--force` 对照 |
| `evidence-cleanup.txt` | §5 清理与生产复核 |

说明：执行机上的 `env-local.orig`（测试用 `.env.local` 备份）含一次性测试密钥值，未拷回，随隔离目录一同删除。