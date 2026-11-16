"""业务环境子命令：``lwa env record``（issue #154）。

V0.9.15+ 在替换容器前要求存在 last-good 业务环境记录（BUG-998）。V0.9.14 及更早
部署的旧实例没有该记录，v2 指纹又无法证明 ``.env.local`` 与成功部署一致；
``lwa env record <id>`` 是受支持的迁移入口：比对运行容器环境与 ``.env.local``，
一致才补记，不一致只列键名并要求 ``--force`` 显式确认。
"""

from __future__ import annotations

import typer

from local_webpage_access.cli._common import log, open_workspace_registry
from local_webpage_access.errors import LwaError

app = typer.Typer(help="业务环境（.env.local）last-good 记录与迁移（issue #154）")


@app.command("record")
def env_record(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    force: bool = typer.Option(
        False,
        "--force",
        help="容器环境与 .env.local 不一致时，核对后显式确认仍记录（记审计事件，含键名不含取值）",
    ),
) -> None:
    """为旧实例补记 last-good 业务环境（读取运行容器环境，与 .env.local 逐键比对）。"""
    from local_webpage_access.lifecycle import record_instance_env

    try:
        ws, _config, reg = open_workspace_registry()
        try:
            result = record_instance_env(ws, reg, instance_id, force=force)
        finally:
            reg.close()
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc

    if result.already_recorded:
        typer.echo(f"实例 {instance_id} 已有 last-good 业务环境记录，无需重复记录。")
        return
    if result.matches:
        typer.secho(
            f"已记录 last-good 业务环境：{instance_id}（运行容器环境与 .env.local 逐键一致）",
            fg=typer.colors.GREEN,
        )
    else:
        typer.secho(
            f"已按 --force 记录 last-good 业务环境：{instance_id}（存在差异，已写审计事件）",
            fg=typer.colors.YELLOW,
        )
    typer.echo(f"现在可以重试 lwa rebuild / restart / recover {instance_id}。")
