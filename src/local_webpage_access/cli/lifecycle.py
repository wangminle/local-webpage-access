"""生命周期命令：``lwa start/stop/restart/recover/rebuild/remove/logs``。

DEV-044（WBS-20260708 阶段5.1）：从原 ``cli.py`` 按功能域拆出。
"""

from __future__ import annotations

from typing import Any

import typer

from local_webpage_access.cli._common import log, open_workspace_registry
from local_webpage_access.errors import LwaError


def _print_alias_guard_summary(manifest: Any) -> int:
    """S2-05 收口摘要：输出「别名 /<alias>/:passed | failed(<原因>) | skipped(<原因>)」。

    返回命令退出码增量——content 级失败返回 4（D2：部分成功，内容已更新、
    别名验证失败）；其余 0。实例无别名时不输出、返回 0。
    """
    from local_webpage_access.path_alias import (
        alias_guard_exit_code,
        alias_guard_summary_line,
    )

    line = alias_guard_summary_line(manifest)
    if line is None:
        return 0
    result = (getattr(manifest, "aliasGuardResult", None) or "").strip()
    if result.startswith("failed"):
        fg = typer.colors.RED
    elif result.startswith("skipped"):
        fg = typer.colors.YELLOW
    else:
        fg = typer.colors.GREEN
    typer.secho(f"  {line}", fg=fg)
    code = alias_guard_exit_code(manifest)
    if code == 4:
        detail = getattr(manifest, "aliasGuardError", None) or ""
        suffix = f"（{detail}）" if detail else ""
        typer.secho(
            f"  别名验证失败（内容级）{suffix}：内容已更新，但别名入口不可用。"
            "修复后重新执行本命令，或加 --ignore-alias-guard 豁免（记审计事件）。",
            fg=typer.colors.YELLOW,
        )
    return code


def start(
    instance_id: str = typer.Argument(..., help="要启动的实例 ID"),
    auto_fallback: bool = typer.Option(
        False,
        "--auto-fallback",
        help="top-1 候选失败时自动降级到等价计划（跳过确认）",
    ),
    no_fallback: bool = typer.Option(
        False,
        "--no-fallback",
        help="top-1 候选失败时不降级（直接失败）",
    ),
    ignore_alias_guard: bool = typer.Option(
        False,
        "--ignore-alias-guard",
        help="S2-05：跳过启动后的别名活验证守卫（记审计事件；用于已知风险场景）",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="非交互确认（CI / 脚本调用，等价于 --auto-fallback）",
    ),
) -> None:
    """启动实例（静态 / 前端 / 容器统一入口）。

    C.R03：当 top-1 候选部署失败且存在等价 fallback 计划时：
    - 默认（交互式）：展示等价计划并等待用户确认后降级
    - ``--auto-fallback`` / ``--yes``：自动降级，不等待确认
    - ``--no-fallback``：不降级，直接失败
    """
    from local_webpage_access.lifecycle import (
        FallbackConfirmationRequired,
        start_instance,
    )

    # 确定降级策略
    if no_fallback:
        fallback_policy = "disabled"
    elif auto_fallback or yes:
        fallback_policy = "auto-equivalent"
    else:
        fallback_policy = "confirm"

    try:
        ws, config, reg = open_workspace_registry()
        try:
            try:
                manifest = start_instance(
                    ws,
                    config,
                    reg,
                    instance_id,
                    fallback_policy=fallback_policy,
                    ignore_alias_guard=ignore_alias_guard,
                )
            except FallbackConfirmationRequired as fcr:
                # C.R03：交互式确认--展示等价计划并等待用户选择
                manifest = _handle_fallback_confirmation(
                    ws,
                    config,
                    reg,
                    instance_id,
                    fcr,
                    ignore_alias_guard=ignore_alias_guard,
                )
        finally:
            reg.close()
        typer.secho(f"已启动实例：{instance_id}", fg=typer.colors.GREEN)
        typer.echo(f"  形态：{manifest.runtime} / {manifest.servingMode}")
        if manifest.network.hostPort:
            typer.echo(f"  端口：{manifest.network.hostPort}")
        from local_webpage_access.wsl_network import (
            collect_wsl_network_snapshot,
            describe_instance_access,
            format_cli_network_lines,
            guest_url_caption,
            observation_from_network,
        )

        try:
            snap = collect_wsl_network_snapshot()
            access = (
                describe_instance_access(
                    snap,
                    host_port=manifest.network.hostPort,
                    route_host=manifest.network.routeHost
                    if manifest.network.routeMode == "name"
                    else None,
                    config=config,
                    observation=observation_from_network(manifest.network),
                )
                if snap is not None
                else None
            )
        except Exception:  # noqa: BLE001
            access = None
        printed = False
        for label, value in format_cli_network_lines(
            lan_url=manifest.network.lanUrl,
            route_url=manifest.network.routeUrl,
            access=access,
        ):
            printed = True
            if label == "路径":
                extra = ""
                if access:
                    extra = f"（{guest_url_caption(access.guest_reachability)}）"
                typer.secho(f"  {label}：{value}{extra}", fg=typer.colors.CYAN)
            elif label in {"局域网入口", "转发风险"}:
                typer.secho(f"  {label}：{value}", fg=typer.colors.YELLOW)
            else:
                typer.echo(f"  {label}：{value}")
        if (
            not printed
            and manifest.static is not None
            and manifest.static.routeMode == "name"
            and manifest.static.routeHost
        ):
            # 别名已登记但入口端口未配置或 LAN IP 未探测到
            typer.secho(
                f"  路径别名 /{manifest.static.routeHost}/ 已登记，但入口未就绪"
                f"（检查 local-web.yml 的 staticGatewayPort 与 LAN IP）",
                fg=typer.colors.YELLOW,
            )
        typer.echo(f"  健康：{manifest.network.healthUrl}")
        guard_code = _print_alias_guard_summary(manifest)
        if guard_code:
            raise typer.Exit(code=guard_code)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def _handle_fallback_confirmation(
    ws: Any,
    config: Any,
    reg: Any,
    instance_id: str,
    fcr: Any,
    *,
    ignore_alias_guard: bool = False,
) -> Any:
    """C.R03：处理 FallbackConfirmationRequired--展示等价计划并等待用户确认。

    在交互式终端中列出等价 fallback 计划，用户确认后以 auto-equivalent 重试。
    非交互式环境（无 TTY）直接失败（fail-closed）。
    """
    import sys

    from local_webpage_access.lifecycle import start_instance

    typer.secho(
        f"\n实例 {instance_id} top-1 候选部署失败：{fcr.primary_failure[:200]}",
        fg=typer.colors.RED,
    )
    typer.echo(f"\n存在 {len(fcr.equivalent_candidates)} 个等价 fallback 候选：\n")

    for i, cand in enumerate(fcr.equivalent_candidates):
        idx = cand.get("index", i + 1)
        kind = cand.get("kind", "?")
        tier = cand.get("confidenceTier", "fallback")
        # 显示能力信息（如果有）
        contract = cand.get("capabilityContract") or {}
        caps = []
        if contract.get("servesApi"):
            caps.append("API")
        if contract.get("requiresDatabase"):
            caps.append("DB")
        if contract.get("requiresMigrations"):
            caps.append("迁移")
        if contract.get("servesUi"):
            caps.append("UI")
        cap_str = f" [{', '.join(caps)}]" if caps else ""
        typer.echo(f"  #{idx} {kind}（tier={tier}）{cap_str}")

    # 非交互式环境 -> fail-closed
    if not sys.stdin.isatty():
        typer.secho(
            "\n非交互式环境：无法确认降级。使用 --auto-fallback 或 --yes 自动降级。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=1)

    # 交互式确认
    if not typer.confirm("\n是否降级到等价候选？", default=False):
        typer.echo("已取消降级")
        raise typer.Exit(code=1)

    # 确认后以 auto-equivalent 重试
    typer.secho("正在降级到等价候选...", fg=typer.colors.YELLOW)
    return start_instance(
        ws,
        config,
        reg,
        instance_id,
        fallback_policy="auto-equivalent",
        ignore_alias_guard=ignore_alias_guard,
    )


def stop(instance_id: str = typer.Argument(..., help="要停止的实例 ID")) -> None:
    """停止实例（禁用静态路由 / 容器 compose stop，不删数据）。"""
    from local_webpage_access.lifecycle import stop_instance_op

    try:
        ws, config, reg = open_workspace_registry()
        try:
            stop_instance_op(ws, config, reg, instance_id)
        finally:
            reg.close()
        typer.secho(f"已停止实例：{instance_id}", fg=typer.colors.GREEN)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def restart(
    instance_id: str = typer.Argument(..., help="要重启的实例 ID"),
    ignore_alias_guard: bool = typer.Option(
        False,
        "--ignore-alias-guard",
        help="S2-05：跳过重启后的别名活验证守卫（记审计事件；用于已知风险场景）",
    ),
) -> None:
    """重启实例（先停再启，容器走轻量 compose start）。"""
    from local_webpage_access.lifecycle import restart_instance
    from local_webpage_access.models import Status

    try:
        ws, config, reg = open_workspace_registry()
        try:
            manifest = restart_instance(
                ws, config, reg, instance_id, ignore_alias_guard=ignore_alias_guard
            )
        finally:
            reg.close()
        last_op = manifest.lastOperation if isinstance(manifest.lastOperation, dict) else {}
        if manifest.status == Status.FAILED or last_op.get("status") == "failed":
            detail = last_op.get("error") or manifest.lastError or "重启后验证未通过"
            typer.secho(
                f"实例重启失败：{instance_id}（{detail}）",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        typer.secho(f"已重启实例：{instance_id}", fg=typer.colors.GREEN)
        guard_code = _print_alias_guard_summary(manifest)
        if guard_code:
            raise typer.Exit(code=guard_code)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def recover(instance_id: str = typer.Argument(..., help="要恢复的实例 ID")) -> None:
    """恢复实例（网关掉线时先拉起 Caddy，再 restart；对齐管理页 recover）。"""
    from local_webpage_access.lifecycle import recover_instance

    try:
        ws, config, reg = open_workspace_registry()
        try:
            recover_instance(ws, config, reg, instance_id)
        finally:
            reg.close()
        typer.secho(f"已恢复实例：{instance_id}", fg=typer.colors.GREEN)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def rebuild(
    instance_id: str = typer.Argument(..., help="要重建的实例 ID"),
    sync: bool = typer.Option(
        False,
        "--sync",
        help="issue #8：重建前先同步上游源码（folder 源走 --from-dir 更新管线，git 源走 --from-git 更新管线）",
    ),
    ignore_alias_guard: bool = typer.Option(
        False,
        "--ignore-alias-guard",
        help="跳过重建后的别名活验证；与 --sync 合用也跳过同步前守卫（记审计事件）",
    ),
    host_build: bool = typer.Option(
        False,
        "--host-build",
        help="强制执行已配置的宿主预构建命令（hostBuild / preSync），再构建镜像",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="确认继续执行会删除前端产物目录的旧 buildHooks（issue #141；默认拒绝）",
    ),
) -> None:
    """重建实例（强制重新构建镜像 / 产物，经构建队列限流）。

    ``--host-build`` 强制执行已配置的宿主预构建命令（无需同时同步源码）；
    issue #8：重建前检测上游源码是否已变更——默认只打印醒目警告不阻断；
    ``--sync`` 时先走更新管线同步源码再重建（zip / 无源实例不支持）。
    """
    from local_webpage_access.lifecycle import rebuild_instance

    try:
        ws, config, reg = open_workspace_registry()
        manifest = None
        try:
            if sync:
                _sync_source_before_rebuild(
                    ws, config, reg, instance_id, ignore_alias_guard=ignore_alias_guard
                )
            stale_warnings: list[str] = []
            rebuild_kwargs: dict[str, bool] = {}
            if force:
                rebuild_kwargs["force_hooks"] = True
            # DEV-170：只有显式 --host-build / --sync 才执行用户配置的宿主预构建命令。
            # 未开启时不传该关键字，保持既有调用方/测试桩签名不变。
            if sync or host_build:
                rebuild_kwargs["host_build"] = True
            manifest = rebuild_instance(
                ws,
                config,
                reg,
                instance_id,
                out=stale_warnings,
                ignore_alias_guard=ignore_alias_guard,
                **rebuild_kwargs,
            )
        finally:
            reg.close()
        for warning in stale_warnings:
            typer.secho(f"⚠ 源码陈旧：{warning}", fg=typer.colors.YELLOW)
        typer.secho(f"已重建实例：{instance_id}", fg=typer.colors.GREEN)
        if manifest is not None:
            guard_code = _print_alias_guard_summary(manifest)
            if guard_code:
                raise typer.Exit(code=guard_code)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def _sync_source_before_rebuild(
    ws: Any, config: Any, reg: Any, instance_id: str, *, ignore_alias_guard: bool = False
) -> None:
    """issue #8：``lwa rebuild --sync`` 的前置源码同步。

    按 manifest 的 ``sourceKind`` 复用导入更新管线（与
    ``lwa import --from-dir/--from-git --update`` 同一路径，不重写）：
    folder → ``Importer.update_from_dir``；git → ``Importer.update_from_git``。
    更新管线自带无变更短路；这里 ``restart=False``，由随后的 rebuild 统一重建。
    显式 ignore_alias_guard 同时传入更新管线，沿用其同步前守卫绕过审计。
    zip / 无源实例不支持 --sync，直接报错退出（exit 2）。
    """
    from local_webpage_access.importer import Importer
    from local_webpage_access.models import InstanceManifest

    manifest_path = ws.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return  # 实例不存在：交给 rebuild_instance 出标准错误
    source_kind = getattr(InstanceManifest.load(manifest_path), "sourceKind", "zip")
    importer = Importer(ws, config, reg)
    if source_kind == "folder":
        typer.secho(f"正在从关联源码目录同步：{instance_id} …", fg=typer.colors.CYAN)
        result = importer.update_from_dir(
            instance_id, restart=False, keep_data=True, yes=True,
            ignore_alias_guard=ignore_alias_guard,
        )
    elif source_kind == "git":
        typer.secho(f"正在从 GitHub 远端同步：{instance_id} …", fg=typer.colors.CYAN)
        result = importer.update_from_git(
            instance_id, restart=False, keep_data=True, yes=True,
            ignore_alias_guard=ignore_alias_guard,
        )
    else:
        typer.secho(
            f"实例 {instance_id} 无上游源码（sourceKind={source_kind!r}），"
            "--sync 仅支持 folder/git 源实例；zip 实例请用 lwa import --update 加新 zip"
            "（上次宿主预构建失败时，同一 zip 重新 import 即可重试，不会被跳过）。",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    if getattr(result, "skipped", False):
        typer.echo("  源码无变更，直接重建。")
    else:
        typer.secho("  源码已同步，继续重建。", fg=typer.colors.GREEN)
    # #61（检查部分）：同步后对预构建产物布局给时效性分级提示（只告警，
    # 疑似才打印；「无法判断」由 lwa doctor 汇总，避免命令输出噪音）。
    from local_webpage_access.frontend_staleness import (
        LEVEL_SUSPECTED,
        check_frontend_artifacts_staleness,
    )

    # DEV-170：已配置宿主预构建时，重建会先重新生成产物；不再打印「产物
    # 可能陈旧」的告警造成误导，改为确认命令将会执行。
    updated_manifest = InstanceManifest.load(manifest_path)
    host_command = (
        updated_manifest.hostBuild or updated_manifest.preSync or ""
    ).strip()
    current_dir = ws.app_current(instance_id)
    if current_dir.is_dir():
        if host_command:
            typer.secho(
                f"  #61 宿主预构建已配置，重建前将在 current/ 执行：{host_command}",
                fg=typer.colors.CYAN,
            )
        else:
            verdict = check_frontend_artifacts_staleness(current_dir)
            if verdict.level == LEVEL_SUSPECTED:
                typer.secho(f"  #61 提示：{verdict.message}", fg=typer.colors.YELLOW)
                typer.secho(f"  建议：{verdict.suggestion}", fg=typer.colors.YELLOW)


def cancel_build(
    instance_id: str = typer.Argument(..., help="要取消构建的实例 ID"),
) -> None:
    """取消排队中或进行中的构建（IMP-039）。

    排队任务立即 cancelled；进行中任务先 cancelling 再杀进程树，成功为
    cancelled、失败为 cancel_failed——不会在仅收到请求时假报已停。
    """
    from local_webpage_access.lifecycle import cancel_build as do_cancel

    try:
        ws, config, reg = open_workspace_registry()
        try:
            result = do_cancel(ws, config, reg, instance_id)
        finally:
            reg.close()
        outcome = getattr(result, "outcome", "unknown")
        message = getattr(result, "message", "") or outcome
        if outcome == "cancelled":
            typer.secho(f"已取消构建：{instance_id}（{message}）", fg=typer.colors.GREEN)
        elif outcome == "cancel_failed":
            typer.secho(
                f"取消失败：{instance_id}（{message}）",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        elif outcome == "already_done":
            typer.secho(
                f"无活动构建可取消：{instance_id}（{message}）",
                fg=typer.colors.YELLOW,
            )
        else:
            typer.secho(
                f"取消请求结果={outcome}：{instance_id}（{message}）",
                fg=typer.colors.YELLOW,
            )
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def remove(
    instance_id: str = typer.Argument(None, help="要移除的实例 ID"),
    purge: bool = typer.Option(False, "--purge", help="同时删除 apps/<id>/ 磁盘文件"),
    force: bool = typer.Option(False, "--force", help="purge 时强制删除非空 data/（默认保护）"),
    redundant: bool = typer.Option(
        False,
        "--redundant",
        help="IMP-012：批量移除冗余实例（按原始 zip 指纹去重，保留每组最早者）",
    ),
    allow_config_loss: bool = typer.Option(
        False,
        "--allow-config-loss",
        help="issue #31：允许删除携带独立配置（路径别名 / buildEnv）的冗余实例",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="非交互确认（CI / 脚本调用）"),
) -> None:
    """移除实例（默认保留磁盘文件与 data/，仅删 registry 索引）。

    ``--redundant``（IMP-012）：批量清理冗余实例——由同一原始 zip 重复导入产生，
    按其 sha256 指纹分组，保留每组 createdAt 最早者，其余移除。执行前打印待删
    列表与指纹供确认。issue #31 护栏：携带独立配置（路径别名 / buildEnv）的
    目标默认跳过，仅 ``--allow-config-loss`` 时删除。
    """
    from local_webpage_access.lifecycle import (
        list_redundant_instances,
        remove_instance,
        remove_redundant,
    )

    try:
        ws, config, reg = open_workspace_registry()
        try:
            if redundant:
                targets = list_redundant_instances(ws, reg)
                if not targets:
                    typer.secho(
                        "没有冗余实例（所有实例的原始 zip 指纹均唯一）",
                        fg=typer.colors.GREEN,
                    )
                    return
                guarded = [d for d in targets if d.get("configLossReasons")]
                if allow_config_loss:
                    guarded_note = f"其中 {len(guarded)} 个携带独立配置，允许删除配置；运行态保护仍优先"
                else:
                    guarded_note = f"其中 {len(guarded)} 个携带独立配置，默认跳过"
                typer.secho(
                    f"发现 {len(targets)} 个冗余实例（将保留每组最早者；{guarded_note}）：",
                    fg=typer.colors.YELLOW,
                )
                for desc in targets:
                    marker = ""
                    reasons = desc.get("configLossReasons") or []
                    if desc.get("skipReasons"):
                        marker = "  [将跳过：" + "；".join(desc["skipReasons"]) + "]"
                    elif reasons:
                        # 预览标注须与实际处置一致：--allow-config-loss 时这些
                        # 实例会被删除，不能再标「将跳过」。
                        verb = "将跳过" if not allow_config_loss else "将删除（含配置）"
                        marker = f"  [{verb}：{'；'.join(reasons)}]"
                    typer.echo(
                        f"  {desc['id']:<24} {desc['name']:<16} "
                        f"sha256:{desc['sourceZipHash'][:12]} ({desc['createdAt']}){marker}"
                    )
                if not yes:
                    if not typer.confirm("确认移除以上冗余实例？", default=False):
                        typer.echo("已取消")
                        return
                outcome = remove_redundant(
                    ws,
                    config,
                    reg,
                    purge=purge,
                    force=force,
                    allow_config_loss=allow_config_loss,
                )
                removed = outcome["removed"]
                skipped = outcome["skipped"]
                if removed:
                    typer.secho(
                        f"已移除 {len(removed)} 个冗余实例",
                        fg=typer.colors.GREEN,
                    )
                else:
                    typer.secho(
                        "没有实例被移除",
                        fg=typer.colors.YELLOW,
                    )
                for item in skipped:
                    typer.secho(
                        f"已跳过 {item['id']}：{'；'.join(item['reasons'])}"
                        "（如确认要删，加 --allow-config-loss）",
                        fg=typer.colors.YELLOW,
                    )
                return

            if not instance_id:
                typer.secho(
                    "请提供实例 ID，或使用 --redundant 批量清理冗余实例",
                    fg=typer.colors.RED,
                    err=True,
                )
                raise typer.Exit(code=1)
            remove_instance(ws, config, reg, instance_id, purge=purge, force=force)
        finally:
            reg.close()
        if purge:
            typer.secho(f"已移除实例（含磁盘文件）：{instance_id}", fg=typer.colors.GREEN)
        else:
            typer.secho(f"已移除实例（保留磁盘文件）：{instance_id}", fg=typer.colors.GREEN)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def logs(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    category: str = typer.Option(
        "run", "--category", "-c", help="日志分类：build/run/gateway/import/scan"
    ),
    tail: int = typer.Option(200, "--tail", "-n", help="显示最近 N 行（时间线模式为条数）"),
    timeline: bool = typer.Option(
        False,
        "--timeline",
        help="显示操作时间线（事件/构建/最近操作，标注发起方）而非日志文件",
    ),
) -> None:
    """查看实例日志（默认 run，可选 build/gateway 等）；``--timeline`` 查看操作时间线。"""
    from local_webpage_access.logs import list_logs, read_log

    try:
        ws, _config, reg = open_workspace_registry()
        try:
            if timeline:
                from local_webpage_access.models import InstanceManifest
                from local_webpage_access.timeline import build_timeline, format_timeline_lines

                if reg.get_instance(instance_id) is None:
                    raise LwaError(f"实例 {instance_id} 不存在", instance_id=instance_id)
                manifest_path = ws.app_manifest_path(instance_id)
                last_operation = None
                if manifest_path.is_file():
                    try:
                        last_operation = InstanceManifest.load(manifest_path).lastOperation
                    except Exception as exc:  # noqa: BLE001 — 损坏 manifest 不阻断时间线
                        typer.secho(
                            f"manifest 读取失败，时间线不含最近操作：{exc}",
                            fg=typer.colors.YELLOW,
                            err=True,
                        )
                items = build_timeline(reg, instance_id, last_operation=last_operation, limit=tail)
                if not items:
                    typer.secho("暂无操作记录", fg=typer.colors.YELLOW)
                for line in format_timeline_lines(items):
                    typer.echo(line)
                return
            text = read_log(ws, instance_id, category, tail=tail)
            if not text:
                available = [i.category for i in list_logs(ws, instance_id)]
                hint = f"（可用分类：{', '.join(available) or '无'}）" if available else ""
                typer.secho(f"日志 {category}.log 不存在或为空{hint}", fg=typer.colors.YELLOW)
            else:
                typer.echo(text)
        finally:
            reg.close()
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def register(app: typer.Typer) -> None:
    """把本模块命令注册到根 app（保持顶层命令名不变）。"""
    app.command()(start)
    app.command()(stop)
    app.command()(restart)
    app.command()(recover)
    app.command()(rebuild)
    app.command("cancel-build")(cancel_build)
    app.command()(remove)
    app.command()(logs)
