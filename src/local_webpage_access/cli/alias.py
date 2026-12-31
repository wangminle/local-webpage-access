"""路径别名子命令（IMP-006）：``lwa alias set/clear``。

DEV-044（WBS-20260708 阶段5.1）：从原 ``cli.py`` 拆出。暴露 ``app`` 供根
CLI 通过 ``add_typer`` 挂载为 ``lwa alias ...`` 子命令组。
"""

from __future__ import annotations

import typer

from local_webpage_access.cli._common import log, open_workspace_registry
from local_webpage_access.errors import LwaError

app = typer.Typer(help="管理实例路径别名（IMP-006）")


@app.command("set")
def alias_set(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    slug: str = typer.Argument(..., help="路径别名 slug"),
    skip_compat_check: bool = typer.Option(
        False,
        "--skip-compat-check",
        help="跳过入口 HTML 静态资源守卫与别名入口活验证（仍会记录审计事件）",
    ),
) -> None:
    """为静态或容器实例设置路径别名。"""
    from local_webpage_access.path_alias import set_instance_path_alias

    try:
        ws, config, reg = open_workspace_registry()
        try:
            result = set_instance_path_alias(
                ws, config, reg, instance_id, slug, skip_compat_check=skip_compat_check
            )
        finally:
            reg.close()
        if result.unchanged:
            typer.echo(f"实例 {instance_id} 路径别名未变化：{slug}")
            return
        typer.secho(f"已设置路径别名：/{slug}/", fg=typer.colors.GREEN)
        if result.route_url:
            typer.echo(f"  入口：{result.route_url}")
        if result.compat_check_skipped:
            typer.secho(
                "  提示：已跳过入口 HTML 守卫与别名活验证（--skip-compat-check）",
                fg=typer.colors.YELLOW,
            )
        elif result.live_verified:
            typer.echo("  别名活验证已通过")
        # 降级为警告（别名下可能 404 但不白屏），随结果带回 CLI 展示。
        for warn_path in result.html_warnings:
            typer.secho(
                f"  警告：提示型绝对路径引用 {warn_path} 在别名 /{slug}/ 下可能 404"
                f"（导航/图标类，不影响页面渲染，已放行）",
                fg=typer.colors.YELLOW,
            )
        if getattr(result, "rebuild_recommended", False):
            typer.secho(
                f"  提示：该实例已开启别名跟随（buildBaseFromAlias），请执行 "
                f"`lwa rebuild {instance_id}` 按新别名 /{slug}/ 重新构建前端产物，避免白屏。",
                fg=typer.colors.YELLOW,
            )
        # IMP-023 / IMP-055：设别名时已对入口 HTML 绝对路径资源硬拦截。
        # 仅在未显式跳过且探不到入口（实例未监听 / HTML 拉不到）时提示。
        if not result.html_verified and not result.compat_check_skipped:
            typer.secho(
                f"  提示：未验证入口 HTML（实例可能未监听或 HTML 拉不到），守卫已跳过。"
                f"若 SPA 使用绝对 base（/assets/…），别名下仍会白屏。"
                f"请确认构建时设 --base=/{slug}/（Vite）或等价配置后重新设置别名。",
                fg=typer.colors.CYAN,
            )
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("clear")
def alias_clear(
    instance_id: str = typer.Argument(..., help="实例 ID"),
) -> None:
    """清除静态或容器实例的路径别名。"""
    from local_webpage_access.path_alias import set_instance_path_alias

    try:
        ws, config, reg = open_workspace_registry()
        try:
            result = set_instance_path_alias(ws, config, reg, instance_id, None)
        finally:
            reg.close()
        if result.unchanged:
            typer.echo(f"实例 {instance_id} 本无路径别名")
            return
        typer.secho(f"已清除实例 {instance_id} 的路径别名", fg=typer.colors.GREEN)
        if getattr(result, "rebuild_recommended", False):
            typer.secho(
                f"  提示：该实例已开启别名跟随（buildBaseFromAlias），清除别名后请执行 "
                f"`lwa rebuild {instance_id}` 按根路径重新构建前端产物。",
                fg=typer.colors.YELLOW,
            )
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
