---
name: lwa-import-folder
description: >-
  Import a local absolute directory into lwa by copying into the workspace (not
  in-place), or update an existing folder-source instance from the same linked
  path. Use when the user has a source tree on disk instead of a zip, wants
  folder sync / --from-dir, or must avoid running services inside the developer
  directory.
---

# lwa-import-folder

> 把**本机绝对路径**下的开发目录当作只读源，**复制**进 LWA 工作区后再托管（与 zip 同管线）。禁止在关联目录内就地 `npm` / `docker` / `caddy`。

## 何时触发

- 用户说「从文件夹导入 / 关联本机目录 / `--from-dir`」。
- 源码在磁盘目录里，尚未打 zip。
- 已有 `sourceKind=folder` 实例，需要「从源更新」。
- zip/git 源实例想改为从本机目录持续更新——**原地切换源类型**（V0.8.12 / issue #28）。

## 红线（必须遵守）

0. **先确认工作区（IMP-053）**：导入前 `curl -s http://127.0.0.1:17800/api/health`。
   若已有 `workspaceRoot`，在该目录下执行本 skill 的命令；**不要**另开
   `~/lwa-workspace` 再 `lwa init`（会与现网管理页抢端口、实例列表分裂）。
1. **关联 ≠ 运行根**：Caddy root、compose bind、builtin 静态根、构建 cwd **不得**指向用户目录。
2. 只读复制源；LWA **不**往关联目录写运行产物。
3. **新建导入**必须是绝对路径（拒绝 `./x`、`.`）。`--update` 传入的相对路径会先按当前工作目录解析：与已记录目录相同则按原绝对路径更新；`--allow-source-change` 换新目录时写入解析后的绝对路径。
4. **反向转换（folder/git → zip）未实现**（归 IMP-048）；正向（zip/git → folder）自
   V0.8.12 起支持原地切换（issue #28），见下「更新」节。

## 导入（新建）

```bash
lwa import --from-dir /abs/path/to/my-site
lwa import --from-dir /abs/path/to/my-site --name "My App" --path-alias myapp
# 可选：指定私网可见范围（local|lan|tailscale|lan+tailscale，拒绝 public；新工作区默认仅本机回环）
lwa import --from-dir /abs/path/to/my-site --visibility lan
```

导入后：`sourceKind=folder`，`sourceDirPath` 为关联绝对路径；内容在 `apps/<id>/current/`。

## 更新

```bash
# folder 实例常规更新：路径须与实例关联目录一致（不一致默认 Exit 2，不会静默改用别的目录）
lwa import --from-dir /abs/path/to/my-site --update <instance-id>

# folder 实例更换关联目录（V0.9.1 / issue #45）：保留 id / 端口 / 别名 / data/
# 若该实例已公开发布，换源/换目录时还须追加 --confirm-continue-public
lwa import --from-dir /abs/path/to/new-site --update <instance-id> --allow-source-change
lwa import --from-dir /abs/path/to/new-site --update <instance-id> --dry-run

# zip/git 实例原地切换为 folder 源（V0.8.12 / issue #28，「换源不换实例」：
# 保留实例 id / hostPort / 路径别名 / data/，仅覆盖 current/ 并登记新源身份；公开实例须加 --confirm-continue-public）
lwa import --from-dir /abs/path/to/my-site --update <instance-id>
```

- 内容指纹未变 → 跳过（「无需更新」/已跳过），不 rebuild、不重启。
- 有变更 → 再复制并走既有 update（data 策略对齐 zip / `--keep-data`）。
- 关联目录缺失/不可读 → 报错，**禁止**回退为挂载运行。
- **切换语义**（zip/git → folder）：即使目录内容与当前版本完全一致，也会完成
  源身份切换（事件注明「仅切换源身份」）；切换会清掉旧 git 身份字段。
  不带目录的 `--from-dir --update` 仍仅对 folder 源实例有效。
- **更换关联目录**（V0.9.1 / issue #45）：加 `--allow-source-change`（交互终端可确认；`--dry-run` 只展示计划）。保留实例 id / hostPort / 路径别名 / data/，只覆盖 current/。不要 `lwa remove` 后再导入。

## 与 zip skill 分工

| 场景 | Skill |
| --- | --- |
| 手里是 zip | [`lwa-import-zip`](../lwa-import-zip/SKILL.md) |
| 手里是本机目录 | **本 skill** |

zip/git 实例要改走目录持续更新，用上节的原地切换（V0.8.12）；folder 实例日常更新用本路径，不要误走 zip `--update` 除非用户明确改用 zip（folder → zip 反向转换归 IMP-048，未实现）。

## 管理页

管理页支持「本机文件夹」导入与「从源更新」；展示来源类型与关联路径。API：`POST /api/import-from-dir`、`POST /api/instances/{id}/update-from-dir`。本机 loopback 打开管理页时可用「选择文件夹」（`POST /api/pick-directory`，IMP-051）；局域网访问须手输宿主机绝对路径。请选**项目根或 dist/**，不要只选 `src/`；识别失败（pending）时管理页会报错并保持对话框，不会冒充成功。导入进行中勿立刻 `lwa update`。

## 导入后启动

与 zip 相同：识别 → 需要时构建 → `lwa start <id>`。细节见其它 dockerize / build / gateway skills。
