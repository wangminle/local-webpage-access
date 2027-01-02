"""系统/环境命令：``lwa setup`` / ``lwa doctor`` / ``lwa update``。

DEV-044（WBS-20260708 阶段5.1）：从原 ``cli.py`` 按功能域拆出。
"""

from __future__ import annotations

from typing import Any

import typer

from local_webpage_access.cli._common import log, open_workspace_registry, open_workspace_registry_readonly
from local_webpage_access.errors import LwaError


def setup_cmd(
    script: bool = typer.Option(
        False, "--script", help="输出当前平台内置安装脚本路径（不自动执行）"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON 报告"),
    static_gateway: str = typer.Option(
        "caddy",
        "--static-gateway",
        help="预期静态网关（caddy 优先；未安装 Caddy 时降级 builtin）",
    ),
    default_profile: bool = typer.Option(
        False,
        "--default",
        help="装配档位：仅检测+指引（缺省行为；可询问安装 Docker）",
    ),
    full_profile: bool = typer.Option(
        False,
        "--full",
        help="装配档位：检查并安装 Caddy + Docker Engine + Compose 至最低版本",
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="full 档跳过确认直接安装（非 TTY 时必须）"),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="full 档：从上次未完成的 Full Profile 安装继续（IMP-033）",
    ),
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
        help="default 档：强制安装/升级 Caddy",
    ),
    no_install_caddy: bool = typer.Option(
        False,
        "--no-install-caddy",
        help="default 档：跳过 Caddy 安装询问",
    ),
    autostart: bool = typer.Option(
        False,
        "--autostart",
        help="兼容入口：委托 `lwa autostart install`（跨平台前台监管；需已初始化工作区）",
    ),
    with_caddy: bool = typer.Option(
        None,
        "--with-caddy/--no-with-caddy",
        help="与 --autostart 配合：是否监管 caddy 网关（缺省：caddy 在用即纳入）",
    ),
) -> None:
    """检测宿主机工具环境并给出安装指引（可在 ``lwa init`` 之前运行）。

    检查 Python、lwa 包、Docker、Compose、Caddy、Node；不依赖工作区。
    ``--default`` / ``--full``（IMP-032）：环境装配档位；缺省即 default。
    工作区就绪后用 ``lwa doctor`` 做完整诊断（含端口池与 registry）。

    ``--autostart``：委托 ``lwa autostart install``（IMP-030；macOS launchd /
    Linux·WSL systemd 前台监管），推荐直接使用 ``lwa autostart`` 命令组。
    """
    import contextlib
    import json as json_mod
    import sys

    from local_webpage_access.host_bootstrap import (
        format_script_catalog,
        maybe_offer_caddy_install,
        maybe_offer_docker_install,
        resolve_profile,
        run_full_bootstrap,
    )
    from local_webpage_access.setup import (
        format_setup_report,
        render_setup_script,
        run_setup,
    )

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

    if script:
        catalog = format_script_catalog(full=profile == "full")
        reference = render_setup_script()
        if json_output:
            typer.echo(
                json_mod.dumps(
                    {"ok": True, "catalog": catalog, "referenceScript": reference},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            typer.echo(catalog)
            typer.echo("# —— 以下为历史参考脚本（注释为主）——")
            typer.echo(reference)
        return

    if autostart:
        # IMP-030：`setup --autostart` 委托给统一的 `autostart install`（前台监管）。
        # 自启需要已初始化的工作区（daemon/manager 依赖 local-web.yml）
        try:
            ws, config, _reg = open_workspace_registry()
        except LwaError as exc:
            log.error(str(exc), extra=exc.context)
            typer.secho(
                "开机自启需要已初始化的工作区，请先在目标目录执行 `lwa init`",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1) from exc
        typer.secho(
            "提示：`lwa setup --autostart` 已委托给 `lwa autostart install`（IMP-030，"
            "推荐直接使用 `lwa autostart install/check/...`）。",
            fg=typer.colors.CYAN,
            err=json_output,
        )
        from local_webpage_access import autostart as asm
        from local_webpage_access.autostart import (
            EXIT_UNSUPPORTED,
            AutostartError,
        )

        try:
            result = asm.install(ws, config, with_caddy=with_caddy, enable=True)
        except AutostartError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=EXIT_UNSUPPORTED)
        if json_output:
            typer.echo(
                json_mod.dumps(
                    {
                        "ok": bool(result.enable_ok),
                        "written": [
                            {"name": unit.name, "path": str(unit.path)}
                            for unit in result.written
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            for unit in result.written:
                typer.echo(f"  · {unit.name}: {unit.path}")
        if not result.enable_ok:
            typer.secho(
                "⚠️ 自启动单元已生成但启用失败（单元可能未真正加载）；"
                "请运行 `lwa autostart check` 复核并按提示修复",
                fg=typer.colors.YELLOW,
                err=True,
            )
            raise typer.Exit(code=1)
        if not json_output:
            typer.secho(
                "已生成并启用自启动单元。运行 `lwa autostart check` 复核完备性。",
                fg=typer.colors.GREEN,
            )
        return

    boot = None
    if profile == "full":
        ws_root = None
        try:
            from local_webpage_access.paths import locate_workspace_root

            ws_root = locate_workspace_root()
        except Exception:  # noqa: BLE001
            ws_root = None
        with (
            contextlib.redirect_stdout(sys.stderr)
            if json_output
            else contextlib.nullcontext()
        ):
            boot = run_full_bootstrap(
                yes=yes,
                resume=resume,
                workspace_root=ws_root,
                non_interactive=json_output,
            )
        if not json_output:
            typer.secho("── 完整装配（--full）──", fg=typer.colors.CYAN)
            for msg in boot.messages:
                typer.echo(msg)
        else:
            # BUG-196：人类可读日志走 stderr，stdout 仅 JSON
            for msg in boot.messages:
                typer.echo(msg, err=True)
        if not boot.ok:
            if json_output:
                typer.echo(
                    json_mod.dumps(
                        {
                            "ok": False,
                            "profile": profile,
                            "overall": boot.overall,
                            "sessionRefreshRequired": boot.session_refresh_required,
                            "exitCode": boot.exit_code,
                            "messages": boot.messages,
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            raise typer.Exit(code=boot.exit_code or 1)

    report = run_setup(static_gateway=static_gateway)
    if not json_output:
        typer.echo(format_setup_report(report))

    caddy_offer = None
    docker_offer = None
    if profile == "default":
        if static_gateway != "builtin":
            caddy_flag: bool | None
            if install_caddy:
                caddy_flag = True
            elif no_install_caddy:
                caddy_flag = False
            elif json_output:
                caddy_flag = False
            else:
                caddy_flag = None
            with (
                contextlib.redirect_stdout(sys.stderr)
                if json_output
                else contextlib.nullcontext()
            ):
                caddy_offer = maybe_offer_caddy_install(install_caddy=caddy_flag)
            for msg in caddy_offer.messages:
                (typer.echo(msg, err=True) if json_output else typer.echo(msg))
            if caddy_offer.attempted and caddy_offer.recheck_ok:
                report = run_setup(static_gateway=static_gateway)
                if not json_output:
                    typer.echo("── 安装后复检 ──")
                    typer.echo(format_setup_report(report))
        flag: bool | None
        if install_docker:
            flag = True
        elif no_install_docker or json_output:
            # W16.4/M41：JSON 模式默认禁用安装询问（不读取 stdin）；显式
            # --install-docker 仍然执行。交互询问只保留给普通人类终端输出。
            flag = False
        else:
            flag = None
        with (
            contextlib.redirect_stdout(sys.stderr)
            if json_output
            else contextlib.nullcontext()
        ):
            docker_offer = maybe_offer_docker_install(install_docker=flag)
        if not json_output:
            for msg in docker_offer.messages:
                typer.echo(msg)
        else:
            for msg in docker_offer.messages:
                typer.echo(msg, err=True)
        # BUG-197：安装成功后复检，用新报告决定退出码
        if docker_offer.attempted and docker_offer.script_ok:
            report = run_setup(static_gateway=static_gateway)
            if not json_output:
                typer.echo("── 安装后复检 ──")
                typer.echo(format_setup_report(report))

    if json_output:
        payload: dict = {
            "platform": report.platform,
            "profile": profile,
            "ready": report.ready,
            "items": [i.to_dict() for i in report.items],
        }
        if boot is not None:
            payload["bootstrap"] = {
                "ok": boot.ok,
                "messages": boot.messages,
            }
        if caddy_offer is not None:
            payload["caddy_offer"] = {
                "status": caddy_offer.status,
                "attempted": caddy_offer.attempted,
                "script_ok": caddy_offer.script_ok,
                "recheck_ok": caddy_offer.recheck_ok,
                "version": caddy_offer.version,
                "binary": caddy_offer.binary,
                "restricted": caddy_offer.restricted,
                "messages": caddy_offer.messages,
            }
        if docker_offer is not None:
            payload["docker_offer"] = {
                "attempted": docker_offer.attempted,
                "script_ok": docker_offer.script_ok,
                "recheck_ok": docker_offer.recheck_ok,
                "messages": docker_offer.messages,
            }
        typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))

    # BUG-197：安装脚本失败或复检失败 → 非零退出
    if caddy_offer is not None and caddy_offer.attempted:
        if caddy_offer.script_ok is False or caddy_offer.recheck_ok is False:
            raise typer.Exit(code=1)
    if install_caddy and caddy_offer is not None and caddy_offer.status not in ("ok", "installed"):
        raise typer.Exit(code=1)
    if docker_offer is not None and docker_offer.attempted:
        if docker_offer.script_ok is False or docker_offer.recheck_ok is False:
            raise typer.Exit(code=1)

    # IMP-061.02：default 档收尾在 Linux systemd + 已初始化工作区时引导自启
    if profile == "default" and not json_output:
        try:
            from local_webpage_access.config import load_config
            from local_webpage_access.paths import locate_workspace_root

            ws_root = locate_workspace_root()
            if ws_root is not None:
                from local_webpage_access import autostart as asm
                from local_webpage_access.paths import Workspace

                ws = Workspace(ws_root)
                offer = asm.maybe_offer_autostart_install(ws, load_config(ws))
                for msg in offer.messages:
                    typer.echo(msg)
        except Exception:  # noqa: BLE001 — 引导失败不阻断 setup
            pass

    if not report.ready:
        raise typer.Exit(code=1)


def doctor_cmd(
    instance_id: str = typer.Argument(None, help="可选：对单个实例执行健康诊断"),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON 报告（便于脚本解析）"),
    profile: str = typer.Option(
        None,
        "--profile",
        help="档位：default|full（IMP-033；full 附加能力契约检查）",
    ),
    access: bool = typer.Option(
        False,
        "--access",
        help="附加访问地址可用性复核（复用 lwa access review，不重写探测）",
    ),
) -> None:
    """诊断环境与实例问题（WBS-26）。

    检查 Python/Docker/Compose/端口/registry/磁盘/内存；提供 instance_id 时
    附加该实例的 manifest、状态、最近事件与日志诊断，并给出修复建议。
    ``--profile full`` 时额外输出 CapabilityReport 并按 Full 契约判定整体。
    ``--access``（IMP-038）复用 ``review_access()`` 做声明 URL 真探活。

    BUG-262：``--json`` 在未初始化工作区时仍输出 ``platformSupport``，便于只读平台诊断。
    """
    import json as json_mod

    from local_webpage_access.access import format_review_report
    from local_webpage_access.doctor import format_report, run_doctor
    from local_webpage_access.platform_support import (
        PlatformSupportReport,
        collect_platform_support_report,
    )

    if profile not in (None, "default", "full"):
        typer.secho("--profile 仅支持 default 或 full", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    def _emit_platform_only_json(
        *, error: str | None = None, migration_diag: dict[str, Any] | None = None
    ) -> None:
        from local_webpage_access.redaction import redact_text

        payload: dict[str, Any] = {
            "overall": "fail",
            "instance_id": instance_id,
            "checks": [],
            "instance_checks": [],
            "platformSupport": collect_platform_support_report().to_dict(),
        }
        if error:
            payload["error"] = redact_text(error)
        if migration_diag:
            payload["visibilityMigration"] = migration_diag
        typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))

    try:
        from local_webpage_access.config import load_config
        from local_webpage_access.paths import require_workspace

        # W08-6：doctor 为只读诊断，不打开/迁移/写 registry；run_doctor 内部只读打开。
        ws = require_workspace()
        config = load_config(ws)
        report = run_doctor(ws, config, instance_id=instance_id, access_review=access)
        cap_payload: dict[str, Any] | None = None

        # 单次 doctor 只探一次平台：WSL 上每次探测都可能起 wsl.exe（含超时），
        # 且多次独立探测结果可能互相矛盾。
        _ps_cache: list[PlatformSupportReport] = []

        def _platform_report() -> PlatformSupportReport:
            if not _ps_cache:
                _ps_cache.append(collect_platform_support_report(workspace_root=ws.root))
            return _ps_cache[0]

        if profile in ("full", "default") or getattr(config, "profile", None) == "full":
            from typing import Literal, cast

            from local_webpage_access.capability import collect_capability_report

            raw_profile = profile or getattr(config, "profile", None) or "default"
            use_profile = cast(
                Literal["default", "full"],
                raw_profile if raw_profile in ("full", "default") else "default",
            )
            cap = collect_capability_report(
                workspace_root=ws.root,
                profile=use_profile,
                role="cli",
                config_profile=getattr(config, "profile", None),
            )
            cap_payload = cap.to_dict()
            if use_profile == "full" and not json_output:
                typer.secho(
                    f"\n[Full Profile] overall={cap.overall} "
                    f"serviceUser={cap.service_user} "
                    f"sessionRefreshRequired={cap.session_refresh_required}",
                    fg=(
                        typer.colors.GREEN
                        if cap.overall == "ready"
                        else typer.colors.YELLOW
                        if cap.overall == "degraded"
                        else typer.colors.RED
                    ),
                )
                for label, val in (
                    ("CLI Docker", cap.cli_docker_access),
                    ("Manager Docker", cap.manager_docker_access),
                    ("Daemon Docker", cap.daemon_docker_access),
                    ("Caddy binary", cap.caddy_binary),
                    ("Caddy runtime", cap.caddy_runtime),
                    ("Caddy owner", cap.caddy_owner),
                    ("Caddy workspace", cap.caddy_workspace_access),
                    ("Gateway access", cap.gateway_access),
                ):
                    typer.echo(f"  {label:18s} {val}")
                if cap.action:
                    # BUG-283：平台 unsupported 时先修平台，别引导用户跑 setup --full
                    if not _platform_report().supported:
                        typer.echo(
                            "  建议：先解决下方「平台支持」问题；"
                            "在平台 unsupported 时勿直接执行 lwa setup --full"
                        )
                    else:
                        typer.echo(f"  建议：{cap.action}")
        fail = report.has_failures
        if report.access_review is not None and report.access_review.has_failures:
            fail = True
        if cap_payload and (profile == "full" or getattr(config, "profile", None) == "full"):
            if cap_payload.get("overall") in ("unready", "degraded"):
                fail = True
        # 平台 unsupported 时 JSON 仍已输出；用非零退出提示调用方
        if not _platform_report().supported:
            fail = True
        effective_overall = "fail" if fail else report.overall
        if json_output:
            payload: dict[str, Any] = {
                "overall": effective_overall,
                "instance_id": report.instance_id,
                "checks": [c.to_dict() for c in report.checks],
                "instance_checks": [c.to_dict() for c in report.instance_checks],
                "visibility": report.visibility,
                "currentLanIp": report.current_lan_ip,
                "driftedInstanceIds": report.drifted_instance_ids,
                "platformSupport": _platform_report().to_dict(),
                "wslNetwork": report.wsl_network,
                "summary": report.summary_dict(),
                "unknownReasons": report.unknown_reasons(),
            }
            if report.access_review is not None:
                payload["accessReview"] = report.access_review.to_dict()
            if cap_payload is not None:
                payload["capabilities"] = cap_payload
            typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(format_report(report))
            if report.access_review is not None:
                typer.echo("")
                typer.echo(format_review_report(report.access_review))
            # BUG-283：人类模式始终打印平台支持段（含 supported / reasons）
            ps = _platform_report()
            typer.echo("")
            typer.echo("── 平台支持 ──")
            typer.echo(
                f"  platform={ps.platform} supported={ps.supported} "
                f"wslVersion={ps.wsl_version!s} "
                f"distro={ps.distro_id or '-'} {ps.distro_version or ''}".rstrip()
            )
            if ps.reasons:
                for reason in ps.reasons:
                    typer.echo(f"  - {reason}")
            elif ps.supported:
                typer.echo("  （正式支持矩阵已满足）")
            if ps.action:
                typer.echo(f"  建议：{ps.action}")
        if fail:
            raise typer.Exit(code=1)
    except LwaError as exc:
        from local_webpage_access.redaction import redact_text

        migration_diag: dict[str, Any] | None = None
        try:
            from local_webpage_access.paths import require_workspace
            from local_webpage_access.visibility_status import (
                migration_journal_diagnostics,
            )

            migration_diag = migration_journal_diagnostics(require_workspace())
        except Exception:  # noqa: BLE001 — 工作区不可定位时不阻断平台诊断
            migration_diag = None
        safe_error = redact_text(str(exc))
        if json_output:
            _emit_platform_only_json(error=safe_error, migration_diag=migration_diag)
            raise typer.Exit(code=1)
        log.error(safe_error, extra=exc.context)
        typer.secho(safe_error, fg=typer.colors.RED, err=True)
        if isinstance(migration_diag, dict) and migration_diag.get("message"):
            typer.secho(
                f"迁移诊断：{migration_diag.get('message')}",
                fg=typer.colors.YELLOW,
                err=True,
            )
            if migration_diag.get("hint"):
                typer.secho(
                    f"下一步：{migration_diag.get('hint')}",
                    fg=typer.colors.YELLOW,
                    err=True,
                )
        raise typer.Exit(code=1)


def capabilities_cmd(
    json_output: bool = typer.Option(False, "--json", help="输出 CapabilityReport JSON"),
) -> None:
    """输出当前工作区能力报告（IMP-033 ``lwa capabilities``）。"""
    import json as json_mod

    from local_webpage_access.capability import collect_capability_report

    try:
        ws, config, reg = open_workspace_registry_readonly()
        reg.close()
        report = collect_capability_report(
            workspace_root=ws.root,
            role="cli",
            config_profile=getattr(config, "profile", None),
        )
        try:
            from local_webpage_access.visibility_status import (
                migration_journal_diagnostics,
            )

            migration_diag = migration_journal_diagnostics(ws)
        except Exception:  # noqa: BLE001
            migration_diag = None
        if json_output:
            payload = report.to_dict()
            if migration_diag is not None:
                payload["migrationRecovery"] = migration_diag
            typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(
                f"profile={report.profile} overall={report.overall} "
                f"serviceUser={report.service_user}"
            )
            caps = report.to_dict()["capabilities"]
            for k, v in caps.items():
                typer.echo(f"  {k}: {v}")
            if isinstance(migration_diag, dict) and migration_diag.get("message"):
                typer.echo(f"迁移状态：{migration_diag['message']}")
                if migration_diag.get("hint"):
                    typer.echo(f"下一步：{migration_diag['hint']}")
            if report.action:
                typer.echo(f"action: {report.action}")
        if report.overall == "unready":
            raise typer.Exit(code=1)
        if report.overall == "degraded":
            raise typer.Exit(code=1)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def update_cmd(
    workspace: str = typer.Option(
        None,
        "--workspace",
        "-w",
        help="工作区根（默认自动识别 local-web.yml）",
    ),
    repo: str = typer.Option(
        None,
        "--repo",
        help="lwa 源码根（默认识别 editable 安装路径或 git 根）",
    ),
    check: bool = typer.Option(
        False,
        "--check",
        help="只探测远端版本（fetch 但不改工作树与 Runtime；不要求已 init 工作区）",
    ),
    no_pull: bool = typer.Option(
        False,
        "--no-pull",
        help="显式跳过源码阶段，仅用本地代码刷新 Runtime（不做 git 检查/快进）",
    ),
    remote: str = typer.Option(None, "--remote", help="覆盖 upstream 解析的远端名（如 origin）"),
    ref: str = typer.Option(
        None, "--ref", help="覆盖 upstream 解析的远端分支名（如 main；不接受 tag/commit）"
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="仅展示计划，不执行 pip/同步/重启（零写入：不联网不取锁）"
    ),
    skip_pip: bool = typer.Option(
        False, "--skip-pip", help="跳过 pip install -e .（仅限不改 HEAD 的路径）"
    ),
    sync_templates: bool = typer.Option(
        False,
        "--sync-templates",
        help="同步 templates/（默认关，避免覆盖用户改过的模板）",
    ),
    no_doctor: bool = typer.Option(False, "--no-doctor", help="结束后不跑 lwa doctor"),
    restart_instances: bool = typer.Option(
        False,
        "--restart-instances",
        help="对所有可重启实例执行 restart（默认关，耗时长）",
    ),
    no_sync_skills: bool = typer.Option(
        False, "--no-sync-skills", help="跳过同步 skills/（默认同步）"
    ),
    no_restart_manager: bool = typer.Option(False, "--no-restart-manager", help="跳过重启管理页"),
    no_restart_daemon: bool = typer.Option(False, "--no-restart-daemon", help="跳过重启 daemon"),
    no_restart_gateway: bool = typer.Option(False, "--no-restart-gateway", help="跳过重启 Gateway"),
    no_reconcile: bool = typer.Option(
        False,
        "--no-reconcile",
        help="仅排障用：不做服务级期望态收敛（enabled 但未运行的自有服务不自动拉起）",
    ),
    review_access: bool = typer.Option(
        True,
        "--review-access/--no-review-access",
        help="升级收尾后做轻量访问复核（默认开启；失败不与 pip 混为一类）",
    ),
    json_output: bool = typer.Option(False, "--json", help="输出机器可读的 JSON 摘要"),
) -> None:
    """刷新 lwa 安装、同步工作区附属物、重启自有服务（IMP-008 / IMP-063）。

    一键更新通道（IMP-063）：默认先做源码探测与**安全快进**（upstream 或
    ``--remote/--ref`` → 单次 fetch 固定候选 OID → ``--ff-only``），再
    ``pip install -e .``，HEAD 变化后由**新解释器接力**执行 Runtime 后半段，
    禁止新旧代码混跑。tracked 脏/分叉/仓库状态未知/detached/shallow 历史不足
    会拒绝快进并结构化报错，且在 pip/重启之前直接失败返回（工作树不变）；
    只有明确的网络拉取失败降级 warning，才以本地代码完成 Runtime 刷新；
    显式 --no-pull 保留纯本地刷新能力。实例默认**不动**（apps/）。
    服务重启按 IMP-059 三态 reconcile。
    """
    import json as json_mod
    from pathlib import Path

    from local_webpage_access.updater import UpdateOptions

    if check and dry_run:
        typer.secho(
            "--check 与 --dry-run 互斥：check 会 fetch（允许刷新 .git 元数据），dry-run 严格零写入",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    # ---- --check：独立路径，不要求已 init 工作区（在加载 workspace 之前分流）----
    if check:
        from local_webpage_access import update_source as us
        from local_webpage_access.updater import locate_repo

        repo_path: Path | None
        try:
            repo_path = locate_repo(repo)
        except FileNotFoundError as exc:
            if json_output:
                typer.echo(
                    json_mod.dumps(
                        {
                            "schemaVersion": us.SCHEMA_VERSION,
                            "status": "blocked",
                            "repo": repo,
                            "error": {
                                "kind": "invalid_repo",
                                "message": str(exc),
                                "action": None,
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        if repo_path is None:
            msg = (
                "未识别到 lwa 源码根（editable 安装 / git 根 / --repo）；--check 需要 git 克隆安装"
            )
            if json_output:
                typer.echo(
                    json_mod.dumps(
                        {
                            "schemaVersion": us.SCHEMA_VERSION,
                            "status": "blocked",
                            "repo": None,
                            "error": {
                                "kind": "repo_not_found",
                                "message": msg,
                                "action": "用 --repo 指定源码根",
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                typer.secho(msg, fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)

        locks = None
        try:
            # 会 fetch 的 check 与 update 互斥：取 repo 锁
            repo_fd = us.acquire_repo_lock(repo_path)
            from local_webpage_access.update_source import UpdateLocks

            locks = UpdateLocks(
                repo_fd,
                us._git_common_dir(repo_path) / us.REPO_LOCK_FILENAME,
                -1,
                Path("/nonexistent"),
            )
            source_report = us.run_source_check(repo_path, remote=remote, ref=ref)
        except us.UpdateLockBusy as exc:
            msg = f"更新锁被占用，已有 update/check 在执行：{exc}"
            if json_output:
                typer.echo(
                    json_mod.dumps(
                        {
                            "schemaVersion": us.SCHEMA_VERSION,
                            "status": "blocked",
                            "repo": str(repo_path) if repo_path else None,
                            "error": {
                                "kind": "lock_busy",
                                "message": msg,
                                "action": None,
                                "scope": exc.scope,
                                "holder": exc.holder,
                            },
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                typer.secho(msg, fg=typer.colors.RED, err=True)
            raise typer.Exit(code=1)
        except us.SourceUpdateError as exc:
            # CHK-225 中危7：repo 非 git 克隆等结构化错误（acquire_repo_lock /
            # run_source_check 抛出），按 blocked 输出而非裸 traceback。
            if json_output:
                typer.echo(
                    json_mod.dumps(
                        {
                            "schemaVersion": us.SCHEMA_VERSION,
                            "status": "blocked",
                            "repo": str(repo_path),
                            "error": exc.to_dict(),
                        },
                        ensure_ascii=False,
                        indent=2,
                    )
                )
            else:
                typer.secho(str(exc), fg=typer.colors.RED, err=True)
                if exc.action:
                    typer.secho(f"建议：{exc.action}", fg=typer.colors.YELLOW, err=True)
            raise typer.Exit(code=1)
        finally:
            if locks is not None:
                locks.close()

        if json_output:
            typer.echo(json_mod.dumps(source_report.to_dict(), ensure_ascii=False, indent=2))
        else:
            typer.echo(format_source_check_report(source_report))
        raise typer.Exit(code=source_report.exit_code())

    # ---- 常规 update：不在加载 Config/Registry 之前做源码阶段（bootstrap）----
    from local_webpage_access.paths import require_workspace

    try:
        ws = require_workspace(Path(workspace)) if workspace else require_workspace()
        options = UpdateOptions(
            dry_run=dry_run,
            skip_pip=skip_pip,
            sync_skills=not no_sync_skills,
            sync_templates=sync_templates,
            restart_manager=not no_restart_manager,
            restart_daemon=not no_restart_daemon,
            restart_gateway=not no_restart_gateway,
            restart_instances=restart_instances,
            run_doctor=not no_doctor,
            review_access=review_access,
            repo=repo,
            reconcile_services=not no_reconcile,
            pull=not no_pull,
            remote=remote,
            ref=ref,
        )
        from local_webpage_access.update_flow import run_update_flow

        report = run_update_flow(ws.root, options)

        if json_output:
            typer.echo(json_mod.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        else:
            typer.echo(format_update_report(report))
        if report.has_failures:
            raise typer.Exit(code=1)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


def format_update_report(report) -> str:
    from local_webpage_access.updater import format_report

    return format_report(report)


def format_source_check_report(report) -> str:
    """``lwa update --check`` 人类可读报告。"""
    lines: list[str] = []
    lines.append("── lwa update --check ──")
    lines.append(f"  仓库       {report.repo}")
    status_label = {
        "upToDate": "已是最新",
        "updateAvailable": "有新版本可更新",
        "blocked": "探测完成，但当前不宜快进（blocked；版本关系见下方「关系」行，前提见 blocker）",
        "unavailable": "远端不可达",
    }.get(report.status, report.status)
    lines.append(f"  状态       {status_label}")
    if report.current is not None:
        cur = report.current
        cur_label = cur.version or (cur.head[:12] if cur.head else "?")
        lines.append(f"  当前       {cur_label}（{cur.subject or ''}）")
    if report.target:
        tgt = report.target
        tgt_label = tgt.get("version") or str(tgt.get("head", ""))[:12]
        lines.append(
            f"  目标       {tgt_label}（{tgt.get('remote')}/{tgt.get('branch')}，"
            f"{tgt.get('subject') or ''}）"
        )
    lines.append(
        f"  关系       {report.relation}（ahead {report.ahead_by} / behind {report.behind_by}）"
    )
    for blocker in report.blockers:
        lines.append(f"  ⚠️ blocker  [{blocker.get('kind')}] {blocker.get('message')}")
        if blocker.get("action"):
            lines.append(f"              → {blocker.get('action')}")
    behind = report.behind[:20]
    for commit in behind:
        lines.append(f"  · {commit.head[:12]} {commit.subject or ''}")
    if len(report.behind) > 20:
        lines.append(f"  · …（其余 {len(report.behind) - 20} 条见 --json，最多 100 条）")
    if report.error:
        lines.append(f"  ⚠️ error    [{report.error.get('kind')}] {report.error.get('message')}")
        if report.error.get("action"):
            lines.append(f"              → {report.error.get('action')}")
    return "\n".join(lines)


def register(app: typer.Typer) -> None:
    """把本模块命令注册到根 app（保持顶层命令名不变）。"""
    app.command("setup")(setup_cmd)
    app.command("doctor")(doctor_cmd)
    app.command("capabilities")(capabilities_cmd)
    app.command("update")(update_cmd)
