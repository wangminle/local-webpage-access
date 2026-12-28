"""``lwa workspace`` 子命令组（IMP-042 / DEV-089）：工作区迁移。

``lwa workspace relocate`` 迁移工作区。``lwa workspace use`` 记住默认工作区，
供不在该目录里的命令回退使用。交互与排障见 Skill
``lwa-relocate-workspace``；人工逃生舱见 ``docs/workspace-rename.md``。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import typer

from local_webpage_access.cli._common import log
from local_webpage_access.errors import LwaError, MigrateError

app = typer.Typer(help="工作区级操作（默认工作区 / 迁移）")


@app.command("use")
def workspace_use(
    path: str | None = typer.Argument(
        None, help="要记住的已初始化工作区根目录；省略则显示当前默认值"
    ),
    clear: bool = typer.Option(False, "--clear", help="清除已保存的默认工作区文件"),
) -> None:
    """记住默认工作区，使其他目录里的 lwa 命令不必先 cd。"""
    from local_webpage_access.paths import (
        CONFIG_FILENAME,
        ENV_WORKSPACE,
        clear_default_workspace,
        default_workspace_config_path,
        read_saved_default_workspace,
        write_default_workspace,
    )

    if clear and path is not None:
        typer.secho("不能同时指定路径和 --clear", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    if clear:
        removed = clear_default_workspace()
        if removed:
            typer.echo(f"已清除 {default_workspace_config_path()}")
        else:
            typer.echo("没有已保存的默认工作区。")
        if os.environ.get(ENV_WORKSPACE, "").strip():
            typer.echo(f"环境变量 {ENV_WORKSPACE} 仍然生效。")
        return
    if path is None:
        saved, source = read_saved_default_workspace()
        if saved is None:
            typer.echo(
                "未设置默认工作区。执行 lwa workspace use <工作区绝对路径>，"
                f"或设置 {ENV_WORKSPACE}。"
            )
            return
        typer.echo(f"{saved}")
        typer.echo(f"来源：{source}")
        return

    root = Path(path).expanduser().resolve()
    if not (root / CONFIG_FILENAME).is_file():
        typer.secho(
            f"该路径不是已初始化工作区（缺少 {CONFIG_FILENAME}）：{root}\n"
            "请指向已有 runtime。不要为了设置默认值而 lwa init 一个新目录。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)
    dest = write_default_workspace(root)
    typer.echo(f"已将默认工作区设为 {root}")
    typer.echo(f"保存在 {dest}")


@app.command("relocate")
def workspace_relocate(
    new_path: str | None = typer.Argument(
        None,
        help="目标工作区绝对/相对路径（--resume/--verify/--rollback 时可省略）",
    ),
    from_path: str | None = typer.Option(
        None,
        "--from",
        help="显式旧工作区根（默认：当前定位到的工作区）",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="只跑预检与计划，零副作用"),
    as_json: bool = typer.Option(False, "--json", help="机器可读 JSON 输出"),
    yes: bool = typer.Option(False, "--yes", "-y", help="跳过确认（非 TTY 必须）"),
    snapshot_out: Path | None = typer.Option(
        None,
        "--snapshot-out",
        help="把迁移快照额外写到工作区外路径",
    ),
    resume: bool = typer.Option(False, "--resume", help="从 journal 失败阶段继续"),
    verify: bool = typer.Option(False, "--verify", help="不搬迁，只跑验收不变量"),
    rollback: bool = typer.Option(
        False, "--rollback", help="在 journal 允许时回滚到旧路径（v1 同卷）"
    ),
    force_quiesce: bool = typer.Option(
        False,
        "--force-quiesce",
        help="停机后置校验未通过（仍有实例/服务在运行）时仍强行迁移（风险自担）",
    ),
) -> None:
    """将 LWA 工作区同卷原子迁移到新路径（IMP-042）。"""
    mode_flags = sum(bool(x) for x in (resume, verify, rollback))
    if mode_flags > 1:
        typer.secho(
            "不能同时指定 --resume / --verify / --rollback",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    try:
        from local_webpage_access.paths import Workspace, locate_workspace_root, require_workspace
        from local_webpage_access.workspace_migrate import read_journal, run_migrate

        def _load_journal(*candidates: Path | None):
            seen: set[Path] = set()
            for cand in candidates:
                if cand is None:
                    continue
                root = cand.expanduser().resolve()
                if root in seen:
                    continue
                seen.add(root)
                if not (root / "local-web.yml").is_file() and not (root / "run").is_dir():
                    continue
                try:
                    journal = read_journal(Workspace(root))
                except Exception:  # noqa: BLE001
                    continue
                if journal and (journal.get("old") or journal.get("new")):
                    return journal
            return None

        if from_path:
            old = Path(from_path).expanduser().resolve()
        elif resume or verify or rollback:
            found = locate_workspace_root()
            if found is not None:
                old = found
            elif new_path:
                old = Path(new_path).expanduser().resolve()
            else:
                old = require_workspace().root
        else:
            old = require_workspace().root

        if resume or verify or rollback:
            # BUG-390：即使显式传入 NEW，也必须读 journal 拿权威 old/new
            found = locate_workspace_root()
            journal = _load_journal(
                Path(from_path).expanduser().resolve() if from_path else None,
                found,
                Path(new_path).expanduser().resolve() if new_path else None,
                old,
            )
            if journal and journal.get("old") and journal.get("new"):
                old = Path(str(journal["old"]))
                new = Path(str(journal["new"]))
            elif new_path:
                new = Path(new_path).expanduser().resolve()
            elif journal and journal.get("new"):
                new = Path(str(journal["new"]))
                if journal.get("old"):
                    old = Path(str(journal["old"]))
            elif resume or rollback:
                hint = (
                    "无法从 journal 解析目标路径。"
                    "若工作区已搬迁，请传入 NEW（journal 在新路径 run/ 下）；"
                    "或 cd 到新工作区后执行 --resume/--rollback。"
                )
                if from_path:
                    hint += f" 当前 --from={from_path} 未找到含 new 字段的 journal。"
                raise MigrateError(hint)
            else:
                new = old
        else:
            if not new_path:
                typer.secho(
                    "请指定目标路径：lwa workspace relocate <NEW>",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(code=2)
            new = Path(new_path).expanduser().resolve()

        if (
            not dry_run
            and not yes
            and not resume
            and not verify
            and not rollback
            and not sys.stdin.isatty()
        ):
            typer.secho(
                "非交互环境请加 --yes，或先 --dry-run",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=2)

        if (
            not dry_run
            and not yes
            and not resume
            and not verify
            and not rollback
            and sys.stdin.isatty()
        ):
            typer.echo(f"将把工作区\n  {old}\n迁移到\n  {new}")
            typer.echo("期间会停业务实例与自启服务；同卷原子改名。")
            if not typer.confirm("确认继续？", default=False):
                raise typer.Exit(code=1)

        result = run_migrate(
            old,
            new,
            dry_run=dry_run,
            yes=yes,
            snapshot_out=snapshot_out,
            resume=resume,
            verify_only=verify,
            rollback=rollback,
            force_quiesce=force_quiesce,
        )
    except MigrateError as exc:
        log.error(str(exc), extra=exc.context)
        if as_json:
            typer.echo(
                json.dumps(
                    {"ok": False, "error": str(exc), "code": exc.code},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        if as_json:
            typer.echo(
                json.dumps(
                    {
                        "ok": False,
                        "error": str(exc),
                        "code": getattr(exc, "code", None),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if as_json:
        typer.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        _print_result(result)

    if not result.ok:
        raise typer.Exit(code=1)


def _print_result(result) -> None:
    if result.dry_run:
        color = typer.colors.GREEN if result.ok else typer.colors.RED
        typer.secho("── 工作区迁移预演（dry-run）──", fg=color)
        typer.echo(f"  OLD: {result.old}")
        typer.echo(f"  NEW: {result.new}")
        if result.preflight:
            for issue in result.preflight.blocking:
                typer.secho(f"  [BLOCK] {issue.code}: {issue.message}", fg=typer.colors.RED)
            for issue in result.preflight.warnings:
                typer.secho(
                    f"  [WARN] {issue.code}: {issue.message}",
                    fg=typer.colors.YELLOW,
                )
            if result.preflight.path_holders:
                typer.echo("  路径持有者：" + ", ".join(result.preflight.path_holders[:12]))
        if result.planned_actions:
            typer.echo("  计划阶段/动作：")
            for a in result.planned_actions[:40]:
                typer.echo(f"    · {a}")
        if result.error:
            typer.secho(f"  错误：{result.error}", fg=typer.colors.RED)
        return

    color = typer.colors.GREEN if result.ok else typer.colors.RED
    typer.secho(
        f"── 工作区迁移（phase={result.phase}）──",
        fg=color,
    )
    typer.echo(f"  OLD: {result.old}")
    typer.echo(f"  NEW: {result.new}")
    if result.started:
        typer.echo(f"  已恢复实例：{', '.join(result.started)}")
    if result.verify_notes:
        for n in result.verify_notes:
            typer.echo(f"  · {n}")
    if result.error:
        typer.secho(f"  错误：{result.error}", fg=typer.colors.RED)
        typer.echo("  可尝试：lwa workspace relocate --resume")
        typer.echo("  或：lwa workspace relocate --rollback")
        typer.echo("  人工逃生舱：docs/workspace-rename.md")
    elif result.ok:
        typer.secho(
            "  完成。建议：cd NEW && lwa workspace relocate --verify", fg=typer.colors.GREEN
        )


# ---- W09 / W10.02：旧工作区可见范围迁移预览、整体切换与整套恢复 ----------


def _migration_emit(payload: dict, *, json_output: bool, text: str) -> None:
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False))
    else:
        typer.echo(text)


def _migration_error(exc: Exception, *, json_output: bool) -> None:
    code = getattr(exc, "code", None) or "migration_error"
    if json_output:
        typer.echo(
            json.dumps(
                {"ok": False, "error": {"code": str(code), "message": str(exc)}},
                ensure_ascii=False,
            )
        )
    else:
        typer.secho(f"错误[{code}]：{exc}", fg=typer.colors.RED, err=True)


@app.command("visibility-migrate-preview")
def workspace_visibility_migrate_preview(
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只读预览旧工作区可见范围迁移清单、阻断项与替代入口（不写库/不重载）。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.visibility_migration import preview_migration

    try:
        ws = require_workspace()
        result = preview_migration(ws)
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc
    blocked = bool(result.get("blockingReasons"))
    payload = {"ok": not blocked, **result}
    lines = [
        f"分类：{result.get('classification')}",
        f"确认摘要：{result.get('confirmationDigest')}",
        f"项目数：{len(result.get('projects') or [])}",
    ]
    # W09-C09：文本模式同样逐项列出迁移/重建方式、失效旧链接与替代地址。
    for project in result.get("projects") or []:
        iid = str(project.get("instanceId") or "?")
        action = str(project.get("action") or "unknown")
        lines.append(f"项目 {iid}：{action}")
        if project.get("unregistered"):
            lines.append("  登记状态：未登记在 registry")
        old_links = list(project.get("oldLinks") or [])
        lines.append("  旧链接：" + (", ".join(str(x) for x in old_links) if old_links else "无"))
        old_aliases = list(project.get("oldAliases") or [])
        if old_aliases:
            lines.append("  旧别名：" + ", ".join(str(x) for x in old_aliases))
        candidate = project.get("newCandidates")
        if isinstance(candidate, dict):
            target_url = candidate.get("loopbackUrl") or candidate.get("lanUrl")
            lines.append(f"  替代地址：{target_url or '无'}")
        elif candidate is None:
            lines.append("  替代地址：无（缺少有效入口/端口）")
        lookup = project.get("lookupMode") or project.get("routeMode")
        if lookup:
            lines.append(f"  接入方式：{lookup}")
        if project.get("externalProxyRisk") == "unknown":
            lines.append("  外部依赖：去向未知（需确认）")
    for reason in result.get("blockingReasons") or []:
        lines.append(f"阻断：{reason}")
    for warn in result.get("warnings") or []:
        lines.append(f"提示：{warn}")
    if result.get("newApplicationDefault") is not None:
        default_value = result["newApplicationDefault"]
        if isinstance(default_value, dict):
            default_text = ", ".join(default_value.get("private") or []) or "local"
        else:
            default_text = str(default_value)
        lines.append(f"新应用默认私有范围：{default_text}")
    lines.append("noAutoPublic：是（公网须迁移后逐实例显式申请）")
    _migration_emit(payload, json_output=json_output, text="\n".join(lines))
    # W09-B25：JSON 与文本模式统一阻断语义，阻断预览必须非零退出且只输出一次结果。
    if blocked:
        raise typer.Exit(code=1)


@app.command("port-migration-preview")
def workspace_port_migration_preview(
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只读预览端口收敛迁移映射、容量、链接对照与摘要（不写配置/账本/监听）。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.port_migration import preview_port_migration

    try:
        ws = require_workspace()
        result = preview_port_migration(ws)
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc
    blocked = bool(result.get("blockers"))
    summary = result.get("summary") or {}
    lines = [
        f"模型：{result.get('model')}",
        f"预览摘要：{result.get('digest')}",
        f"汇总：后端保留 {summary.get('backendRetained')} / 换号 {summary.get('backendRenumber')}；"
        f"专口保留 {summary.get('dedicatedRetained')} / 换号 {summary.get('dedicatedRenumber')}；"
        f"HTTPS 别名保留 {summary.get('httpsAliasRetained')} / 换号 {summary.get('httpsAliasRenumber')}",
        f"容量：{(result.get('capacity') or {}).get('remainingFree')} 个可分配余量",
    ]
    for item in result.get("items") or []:
        if item.get("classification") != "retain":
            lines.append(
                f"  {item.get('id')}: {item.get('currentPort')} → "
                f"{item.get('targetPort')} [{item.get('classification')}] {item.get('reason') or ''}"
            )
    for link in result.get("links") or []:
        if link.get("status") != "retain" and link.get("oldUrl"):
            lines.append(
                f"链接 {link.get('scope')}/{link.get('protocol')}: {link.get('oldUrl')} → "
                f"{link.get('newUrl') or '（关闭/需重新确认）'}"
            )
    for blocker in result.get("blockers") or []:
        lines.append(f"阻断：{blocker}")
    for warn in result.get("warnings") or []:
        lines.append(f"提示：{warn}")
    payload = {"ok": not blocked, **result}
    _migration_emit(payload, json_output=json_output, text="\n".join(lines))
    if blocked:
        raise typer.Exit(code=1)


@app.command("port-migration-apply")
def workspace_port_migration_apply(
    preview_digest: str = typer.Option(
        ..., "--preview-digest", help="port-migration-preview 返回的 digest"
    ),
    confirm: bool = typer.Option(
        False, "--confirm", help="确认执行端口收敛迁移（必须显式提供）"
    ),
    operation_id: str | None = typer.Option(
        None, "--operation-id", help="迁移操作标识；相同标识/摘要可幂等重试或续跑"
    ),
    legacy_plaintext_choice: str | None = typer.Option(
        None,
        "--legacy-plaintext-choice",
        help="旧模型全量明文入口处理：仅支持 close（显式关闭）",
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """确认并执行端口收敛迁移（加锁复核摘要、快照、预留、切换、核实与提交）。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.port_migration import apply_port_migration

    try:
        ws = require_workspace()
        result = apply_port_migration(
            ws,
            preview_digest=preview_digest,
            confirmed=confirm,
            operation_id=operation_id,
            legacy_plaintext_choice=legacy_plaintext_choice,
        )
        payload = {"ok": True, **result}
        lines = [
            f"迁移状态：{result.get('status')}",
            f"操作标识：{result.get('operationId')}",
            f"摘要：{result.get('previewDigest')}",
            f"快照：{result.get('snapshotDir')}",
        ]
        if result.get("idempotent"):
            lines.append("检测到同操作已完成：本次未重复分配/切换")
        for risk in result.get("risks") or []:
            lines.append(f"风险：{risk.get('reason') or risk}")
        _migration_emit(payload, json_output=json_output, text="\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


@app.command("port-migration-rollback")
def workspace_port_migration_rollback(
    operation_id: str | None = typer.Option(
        None, "--operation-id", help="仅回滚指定操作标识的迁移"
    ),
    reason: str | None = typer.Option(None, "--reason", help="回滚原因（审计记录）"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """回滚端口收敛迁移：恢复配置/端口/路由快照并保留期间授权撤销。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.port_migration import rollback_port_migration

    try:
        ws = require_workspace()
        result = rollback_port_migration(
            ws, operation_id=operation_id, reason=reason
        )
        payload = {"ok": result.get("status") != "rollback_failed", **result}
        lines = [
            f"回滚状态：{result.get('status')}",
            f"操作标识：{result.get('operationId')}",
        ]
        for risk in result.get("risks") or []:
            lines.append(f"风险：{risk.get('reason') or risk}")
        _migration_emit(payload, json_output=json_output, text="\n".join(lines))
        if result.get("status") == "rollback_failed":
            raise typer.Exit(code=1)
    except typer.Exit:
        raise
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


@app.command("port-migration-status")
def workspace_port_migration_status(
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只读查看最近一次端口迁移日志与快照存在状态。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.port_migration import port_migration_status

    try:
        ws = require_workspace()
        result = port_migration_status(ws)
        journal = result.get("journal") or {}
        lines = [
            f"迁移日志：{'存在' if result.get('present') else '无'}",
            f"快照：{'存在' if result.get('snapshotPresent') else '无'}",
        ]
        if journal:
            lines.extend(
                [
                    f"状态：{journal.get('status')}",
                    f"阶段：{journal.get('stage')}",
                    f"操作标识：{journal.get('operationId')}",
                ]
            )
        _migration_emit({"ok": True, **result}, json_output=json_output, text="\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


@app.command("visibility-migrate-apply")
def workspace_visibility_migrate_apply(
    preview_digest: str = typer.Option(
        ..., "--preview-digest", help="visibility-migrate-preview 返回的 confirmationDigest"
    ),
    backup_confirmed: bool = typer.Option(
        False, "--backup-confirmed", help="确认已完成数据备份"
    ),
    confirm_recovery: bool = typer.Option(
        False, "--confirm-recovery", help="确认处理恢复/重入状态（如存在）"
    ),
    confirm_external_dependencies: bool = typer.Option(
        False,
        "--confirm-external-dependencies",
        help="确认已知旧别名/外部代理依赖的去向并允许继续切换",
    ),
    confirm_source_review: bool = typer.Option(
        False,
        "--confirm-source-review",
        help="确认来源身份缺失项目已人工复核来源，允许继续切换并记录复核",
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """确认并执行旧工作区到可见范围新模型的整体切换。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.visibility_migration import MigrationError, execute_migration

    try:
        if not backup_confirmed:
            raise MigrationError("整体切换前必须显式 --backup-confirmed 确认已备份", code="backup_not_confirmed")
        ws = require_workspace()
        result = execute_migration(
            ws,
            preview_digest=preview_digest,
            backup_confirmed=True,
            confirm_external_dependencies=confirm_external_dependencies,
            confirm_source_review=confirm_source_review,
            confirm_recovery=confirm_recovery,
        )
        payload = {"ok": True, **result}
        project_count = result.get("projectCount")
        if project_count is None:
            raw_projects = result.get("projects")
            project_count = raw_projects if isinstance(raw_projects, int) else len(raw_projects or [])
        preserved = list(result.get("preservedData") or [])
        text = (
            f"迁移完成：{result.get('classificationAfter') or result.get('classification') or result.get('status')}；"
            f"项目 {project_count} 个；公网授权未自动创建"
        )
        if preserved:
            text += "\n已保留迁移前数据副本（未删除）：" + "\n  " + "\n  ".join(preserved)
        autostart_installed = list(result.get("autostartInstalled") or [])
        if autostart_installed:
            text += "\n已按新模型重建并启用自启动：" + "、".join(autostart_installed)
        _migration_emit(payload, json_output=json_output, text=text)
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


@app.command("visibility-migrate-restore")
def workspace_visibility_migrate_restore(
    confirm_old_ports_reopen: bool = typer.Option(
        False,
        "--confirm-old-ports-reopen",
        help="明确确认整套恢复会重新开放旧端口",
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """按一致快照整套恢复旧工作区；不自动启动旧服务。"""
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.visibility_migration import restore_migration

    try:
        ws = require_workspace()
        result = restore_migration(
            ws, confirm_old_ports_reopen=confirm_old_ports_reopen
        )
        payload = {"ok": True, **result}
        preserved = list(result.get("preservedData") or [])
        restored_text = str(result.get("note") or "已恢复旧工作区。")
        if result.get("reopenedPorts"):
            restored_text += "\n当前仍在监听的端口：" + ", ".join(map(str, result["reopenedPorts"]))
        if result.get("cleanupWarnings"):
            restored_text += "\n恢复完成，清理时有警告：\n  " + "\n  ".join(result["cleanupWarnings"])
        if preserved:
            restored_text += "\n已保留恢复前数据副本（未删除）：\n  " + "\n  ".join(preserved)
        _migration_emit(payload, json_output=json_output, text=restored_text)
    except Exception as exc:  # noqa: BLE001
        _migration_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc
