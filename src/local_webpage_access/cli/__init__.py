"""``lwa`` CLI 入口（DEV-044 拆分为 ``cli/`` 包）。

本模块仅保留根 ``app``、全局 callback、``version``/``init`` 核心命令与 ``run()``，
其余命令按功能域拆到子模块，由 :func:`_register_all` 统一挂载：

* :mod:`local_webpage_access.cli.importing` —— import / scan
* :mod:`local_webpage_access.cli.lifecycle`   —— start / stop / restart / rebuild / cancel-build / remove / logs
* :mod:`local_webpage_access.cli.status`      —— status / stats / list
* :mod:`local_webpage_access.cli.system`      —— setup / doctor / update
* :mod:`local_webpage_access.cli.services`    —— ``lwa services restart`` 协调重启自有服务
* :mod:`local_webpage_access.cli.alias`       —— ``lwa alias set/clear`` 子命令组
* :mod:`local_webpage_access.cli.probe`       —— ``lwa probe show/set/reset`` 子命令组
* :mod:`local_webpage_access.cli.daemon`      —— ``lwa daemon on/off/status`` 子命令组
* :mod:`local_webpage_access.cli.manager`     —— ``lwa manager on/off/status/start/logs`` 子命令组
* :mod:`local_webpage_access.cli.gateway`     —— ``lwa gateway on/off/status/switch`` 子命令组
* :mod:`local_webpage_access.cli.access`      —— ``lwa access refresh/review/record-observation`` 子命令组
* :mod:`local_webpage_access.cli.autostart`   —— ``lwa autostart install/enable/.../check`` 子命令组（IMP-030）
* :mod:`local_webpage_access.cli.workspace`   —— ``lwa workspace relocate`` 工作区迁移（IMP-042）
* :mod:`local_webpage_access.cli.registry`    —— ``lwa registry check/repair`` 孤儿数据维护（BUG-473）
* :mod:`local_webpage_access.cli.agent`       —— ``lwa agent connection-info`` Agent 接入引导（AGC-W14）
* :mod:`local_webpage_access.cli.mcp`         —— ``lwa mcp`` stdio MCP 适配器（AGC-W13）

命令语义见 V1 设计说明第 10 节。拆分前后 CLI 行为完全一致（验收：全量 pytest）。
"""

from __future__ import annotations

import contextlib
import sys
from enum import StrEnum

import typer
from typer.core import TyperGroup

from local_webpage_access import PRODUCT_NAME
from local_webpage_access.cli._common import bootstrap, log
from local_webpage_access.errors import LwaError


class StaticGatewayChoice(StrEnum):
    """``--static-gateway`` 取值域。

    用 typer 原生 Enum 而非 ``click_type=click.Choice``：typer 0.27 + click 8.5
    组合下后者校验失败会以未处理 ``BadParameter`` 冒出（exit 1 + traceback），
    Enum 路径保持干净 usage error（exit 2）。
    """

    caddy = "caddy"
    builtin = "builtin"


class _LwaTyperGroup(TyperGroup):
    """根命令组：在回调执行前记录原始子命令 token，供只读预览判定日志策略。

    Click 8.5 在调用根 callback 前已清空 ``ctx.args``/``ctx._protected_args``，
    根回调仅能看到 ``invoked_subcommand == "workspace"``；无法区分
    ``lwa workspace visibility-migrate-preview`` 与其它 workspace 子命令。
    """

    def invoke(self, ctx: typer.Context):  # type: ignore[override]
        if ctx.parent is None:
            ctx.meta["lwa_raw_args"] = [
                *getattr(ctx, "_protected_args", []),
                *getattr(ctx, "args", []),
            ]
        return super().invoke(ctx)


app = typer.Typer(
    name="lwa",
    help=f"{PRODUCT_NAME} — 面向局域网小主机的本地网页部署基座",
    no_args_is_help=True,
    add_completion=False,
    cls=_LwaTyperGroup,
)


@app.callback()
def main_callback(
    ctx: typer.Context,
    verbose: bool = typer.Option(False, "--verbose", "-v", help="输出 DEBUG 级别日志"),
    workspace: str | None = typer.Option(
        None,
        "--workspace",
        "-w",
        help=(
            "已初始化的工作区根目录（含 local-web.yml）。"
            "省略时从当前目录向上查找，再使用 LWA_WORKSPACE 或 lwa workspace use 记住的默认值。"
            "新建工作区仍用 lwa init --workspace <目录>"
        ),
    ),
) -> None:
    f"""{PRODUCT_NAME} 命令行工具。"""
    from local_webpage_access.paths import pop_cli_workspace, push_cli_workspace

    tokens = push_cli_workspace(workspace)
    ctx.call_on_close(lambda: pop_cli_workspace(tokens))
    # W09-B24：只读迁移预览不得写 logs/lwa.log。
    token_args = list(ctx.meta.get("lwa_raw_args", []) or []) + list(sys.argv[1:])
    readonly_preview = any(
        name in token_args
        for name in (
            "visibility-migrate-preview",
            "port-migration-preview",
            "port-migration-status",
        )
    ) or ctx.invoked_subcommand in (
        "visibility-migrate-preview",
        "port-migration-preview",
        "port-migration-status",
    )
    bootstrap(
        "DEBUG" if verbose else "INFO",
        allow_file_logging=not readonly_preview,
    )
    if readonly_preview:
        def _reset_logging_after_preview() -> None:
            import local_webpage_access.logging as _logging

            _logging._CONFIGURED = False

        ctx.call_on_close(_reset_logging_after_preview)
    # S2-08 / issue #59：CLI 入口标记操作来源（默认即 cli；manager/daemon
    # 子进程入口会强制覆盖，spawn 继承的 cli 值不会失聪）。
    from local_webpage_access.logging import set_op_source

    set_op_source("cli")
    # IMP-036：除 help / version / 只读 doctor 外，统一平台门禁（写工作区前 fail-fast）
    sub = ctx.invoked_subcommand
    if sub in (None, "version", "doctor"):
        return
    if any(a in ("-h", "--help") for a in sys.argv[1:]):
        return
    from local_webpage_access.platform_support import require_supported_platform

    require_supported_platform()


@app.command()
def version() -> None:
    """显示版本号（与 Git commit 主题 ``V0.11.13-Build...`` 对齐）。"""
    from local_webpage_access.version_info import display_version

    typer.echo(display_version())


@app.command()
def init(
    workspace: str = typer.Option(
        ".",
        "--workspace",
        "-w",
        help="工作区根目录，默认当前目录",
    ),
    force: bool = typer.Option(False, "--force", help="已存在时仍重新生成配置和模板"),
    default_profile: bool = typer.Option(
        False,
        "--default",
        help="装配档位：仅初始化工作区（缺省；可询问安装 Docker）",
    ),
    full_profile: bool = typer.Option(
        False,
        "--full",
        help="装配档位：初始化后检查并安装 Caddy + Docker Engine + Compose",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="full 档跳过确认直接安装（非 TTY 时必须）"),
    install_docker: bool = typer.Option(
        False,
        "--install-docker",
        help="default 档：强制执行内置 Docker 安装脚本",
    ),
    no_install_docker: bool = typer.Option(
        False,
        "--no-install-docker",
        help="default 档：跳过 Docker 安装询问",
    ),
    install_caddy: bool = typer.Option(
        False,
        "--install-caddy",
        help="default 档：强制安装/升级 Caddy（不触发 Docker 安装或 full 档）",
    ),
    no_install_caddy: bool = typer.Option(
        False,
        "--no-install-caddy",
        help="default 档：跳过 Caddy 安装询问",
    ),
    static_gateway: StaticGatewayChoice | None = typer.Option(
        None,
        "--static-gateway",
        help="写入 local-web.yml 的 staticGateway（full 默认 caddy）",
    ),
    management_scope: str | None = typer.Option(
        None,
        "--management-scope",
        help="管理面范围：local（默认）/ lan / tailscale；禁止 public。lan 需配合 --management-network",
    ),
    management_network: list[str] = typer.Option(
        [],
        "--management-network",
        help="管理面 LAN 网段（可重复指定，如 192.168.1.0/24）；仅 --management-scope lan 可用",
    ),
    application_default: list[str] = typer.Option(
        [],
        "--application-default",
        help="新实例私有默认范围，可重复指定 lan / tailscale；禁止 public，不追溯已有实例",
    ),
) -> None:
    f"""初始化 {PRODUCT_NAME} 工作区（目录 / 配置 / SQLite registry）。"""
    from pathlib import Path

    from local_webpage_access.host_bootstrap import (
        maybe_offer_caddy_install,
        maybe_offer_docker_install,
        resolve_profile,
        run_full_bootstrap,
    )
    from local_webpage_access.init_workspace import init_workspace

    try:
        profile = resolve_profile(default=default_profile, full=full_profile)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from exc

    if install_docker and no_install_docker:
        typer.secho(
            "--install-docker 与 --no-install-docker 互斥",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    if install_caddy and no_install_caddy:
        typer.secho(
            "--install-caddy 与 --no-install-caddy 互斥",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    gateway = static_gateway.value if static_gateway is not None else None
    if gateway is None and profile == "full":
        gateway = "caddy"

    # W10.01：可见范围参数先校验；非法/公开请求在任何写入前非零退出。
    init_management_scope = management_scope
    init_management_networks = list(management_network)
    if init_management_networks:
        if init_management_scope is None:
            init_management_scope = "lan"
        elif init_management_scope != "lan":
            typer.secho(
                "--management-network 仅可与 --management-scope lan 一起使用",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=2)
    if init_management_scope is not None:
        try:
            from local_webpage_access.visibility_manager import parse_management_policy

            parse_management_policy(
                {"scope": init_management_scope, "networks": init_management_networks}
            )
        except ValueError as exc:
            typer.secho(f"管理范围参数非法：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
    init_application_default = list(application_default)
    if init_application_default:
        try:
            from local_webpage_access.visibility_policy import ApplicationDefaultPolicy

            ApplicationDefaultPolicy(private=init_application_default)
        except ValueError as exc:
            typer.secho(f"应用默认私有范围非法（禁止 public）：{exc}", fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc

    try:
        ws = Path(workspace).resolve()
        # BUG-260：Full 写路径须在 init_workspace 之前按 WSL+/mnt 门禁 fail-closed
        if profile == "full":
            from local_webpage_access.platform_support import (
                assert_writable_workspace_allowed,
            )

            try:
                assert_writable_workspace_allowed(ws)
            except SystemExit as exc:
                msg = exc.code if isinstance(exc.code, str) else str(exc)
                typer.secho(msg or "Full 写路径已阻断", fg=typer.colors.RED, err=True)
                raise typer.Exit(code=1) from exc

        # IMP-053：默认端口上已有其他工作区管理页时软提示，避免 Agent 再建 ~/lwa-workspace。
        from local_webpage_access.manager_service import existing_foreign_manager_hint

        reuse_tip = existing_foreign_manager_hint(ws)
        if reuse_tip:
            typer.secho(reuse_tip, fg=typer.colors.YELLOW, err=True)

        try:
            summary = init_workspace(
                ws,
                force=force,
                static_gateway=gateway,
                start_manager=False,
                defer_manager_start=True,
                management_scope=init_management_scope,
                management_networks=init_management_networks,
                application_default_private=init_application_default or None,
            )
        except ValueError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2) from exc
        typer.secho(f"已初始化工作区：{ws}", fg=typer.colors.GREEN)
        typer.echo(summary)

        if profile == "full":
            typer.secho("\n── 完整装配（--full）──", fg=typer.colors.CYAN)
            # 必须显式传入工作区：init -w 可能与 cwd 不同；且 run_full_bootstrap
            # 在 workspace_root=None 时会直接 unready（BUG-251）。
            boot = run_full_bootstrap(yes=yes, workspace_root=ws)
            for msg in boot.messages:
                typer.echo(msg)
            if not boot.ok:
                raise typer.Exit(code=boot.exit_code or 1)
        else:
            # W03.06：默认档先完成 Caddy 安装选择/复检（独立于 Docker），再启动依赖网关的服务
            caddy_result = None
            if gateway != "builtin":
                caddy_flag: bool | None
                if install_caddy:
                    caddy_flag = True
                elif no_install_caddy:
                    caddy_flag = False
                else:
                    caddy_flag = None
                caddy_result = maybe_offer_caddy_install(install_caddy=caddy_flag)
                for msg in caddy_result.messages:
                    typer.echo(msg)
                if caddy_result.attempted and (
                    caddy_result.script_ok is False or caddy_result.recheck_ok is False
                ):
                    raise typer.Exit(code=1)
                if install_caddy and caddy_result.status not in ("ok", "installed"):
                    raise typer.Exit(code=1)

            flag: bool | None
            if install_docker:
                flag = True
            elif no_install_docker:
                flag = False
            else:
                flag = None
            offer = maybe_offer_docker_install(install_docker=flag)
            for msg in offer.messages:
                typer.echo(msg)
            # BUG-197：安装失败或复检失败时非零退出
            if offer.attempted and (offer.script_ok is False or offer.recheck_ok is False):
                raise typer.Exit(code=1)

            from local_webpage_access.config import load_config as _load_config
            from local_webpage_access.manager_service import maybe_start_manager
            from local_webpage_access.paths import Workspace as _WsInit

            _init_cfg = _load_config(_WsInit(ws))
            if _init_cfg.managerEnabled:
                _manager_pid = maybe_start_manager(_WsInit(ws), _init_cfg)
                if _manager_pid:
                    typer.secho(
                        f"管理页已后台启动（pid={_manager_pid}）："
                        f"http://127.0.0.1:{_init_cfg.managerPort}/",
                        fg=typer.colors.GREEN,
                    )
                else:
                    typer.secho(
                        "管理页自动启动未成功；请检查端口/日志后执行 `lwa manager on`",
                        fg=typer.colors.YELLOW,
                        err=True,
                    )

        # IMP-061.02：Linux systemd 环境收尾引导安装自启（TTY 询问；非 TTY 仅提示）
        from local_webpage_access import autostart as asm
        from local_webpage_access.config import load_config
        from local_webpage_access.paths import Workspace as _Workspace

        # CHK-224#2：引导属增强项——探测/安装的**任何**异常（AutostartError/
        # OSError 等）都不阻断 init 主流程；结果处理放 else 块，保证
        # `typer.Exit`（click.Exit 继承 RuntimeError→Exception）不被吞掉。
        try:
            _ws = _Workspace(ws)
            autostart_offer = asm.maybe_offer_autostart_install(_ws, load_config(_ws))
        except Exception:  # noqa: BLE001 — 见上：引导失败不阻断 init 主流程
            log.debug("init 收尾自启引导异常（忽略）", exc_info=True)
        else:
            for msg in autostart_offer.messages:
                typer.echo(msg)
            if autostart_offer.attempted and autostart_offer.ok is False:
                typer.secho(
                    "自启动安装未完全成功；可稍后 `lwa autostart check` 复核并按提示修复",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
                raise typer.Exit(code=1)

        typer.echo("\n下一步：把 zip 放入 inbox/ 后执行 `lwa import inbox/xxx.zip`")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc


def _register_all() -> None:
    """挂载各子模块命令 / 子命令组到根 app。"""
    # 顶层命令（保持 ``lwa <cmd>`` 形式不变）
    from local_webpage_access.cli import (
        importing,
        lifecycle,
        migrate_user,
        status as status_cmd,
        system,
        versions as versions_cmd,
    )

    from local_webpage_access.cli import configure

    configure.register(app)
    importing.register(app)
    lifecycle.register(app)
    migrate_user.register(app)
    status_cmd.register(app)
    system.register(app)
    versions_cmd.register(app)

    # 子命令组（保持 ``lwa <group> <sub>`` 形式不变）
    from local_webpage_access.cli import (
        agent,
        alias,
        access,
        autostart,
        ca,
        daemon,
        env,
        gateway,
        manager,
        probe,
        registry,
        services,
        workspace,
    )
    from local_webpage_access.cli import mcp as mcp_cmd

    agent.register(app)
    mcp_cmd.register(app)

    app.add_typer(ca.app, name="ca")
    app.add_typer(alias.app, name="alias")
    app.add_typer(probe.app, name="probe")
    app.add_typer(access.app, name="access")
    app.add_typer(autostart.app, name="autostart")
    app.add_typer(daemon.app, name="daemon")
    app.add_typer(env.app, name="env")
    app.add_typer(manager.app, name="manager")
    app.add_typer(gateway.app, name="gateway")
    app.add_typer(registry.app, name="registry")
    app.add_typer(services.app, name="services")
    app.add_typer(workspace.app, name="workspace")


_register_all()


def run() -> None:
    """供 ``python -m local_webpage_access`` 或 entry point 调用。"""
    try:
        app()
    except LwaError as exc:
        # 兜底：子命令内部未捕获的业务异常
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        sys.exit(1)
    except BrokenPipeError:
        # BUG-340：管道截断（如 `| head`）时避免 traceback + exit 120
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.close()
        sys.exit(0)


if __name__ == "__main__":
    run()
