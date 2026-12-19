"""manager 子命令（WBS-22.13）：``lwa manager on/off/status/start``。

DEV-044（WBS-20260708 阶段5.1）：从原 ``cli.py`` 拆出。暴露 ``app`` 供根
CLI 通过 ``add_typer`` 挂载为 ``lwa manager ...`` 子命令组。
"""

from __future__ import annotations

import typer

from local_webpage_access.cli._common import (
    coordinated_autostart_disable,
    log,
    open_workspace_registry_readonly,
)
from local_webpage_access.errors import LwaError

app = typer.Typer(help="控制管理页 HTTP 服务")


def _manager_url_label() -> str:
    """BUG-923：WSL NAT 下管理页合成地址不是局域网入口。"""
    try:
        from local_webpage_access.wsl_network import (
            REACH_WINDOWS_HOST,
            collect_wsl_network_snapshot,
            guest_url_caption,
        )

        snap = collect_wsl_network_snapshot()
    except Exception:  # noqa: BLE001
        return "局域网"
    if snap is None:
        return "局域网"
    if snap.guest_reachability == REACH_WINDOWS_HOST:
        return guest_url_caption(snap.guest_reachability)
    return "局域网"


def _manager_entry_lines(config, port: int | None = None) -> list[tuple[str, str]]:
    """返回实际管理入口展示行；新模型仅 local 时绝不伪造 LAN 入口。"""
    from local_webpage_access.ports import format_http_host, manager_entry_url, resolve_lan_ip

    actual_port = int(port if port is not None else getattr(config, "managerPort", 17800))
    local_url = f"http://127.0.0.1:{actual_port}/"
    try:
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(config):
            policy = config.visibility.management
            scope = str(getattr(policy, "scope", "local") or "local")
            if scope == "local":
                return [
                    ("本机", local_url),
                    (
                        "提示",
                        "管理面当前仅本机（local）；如需局域网访问请先运行 "
                        "`lwa manager visibility set lan --network <CIDR> --preview` 确认后应用",
                    ),
                ]
            if scope == "lan":
                networks = list(getattr(policy, "networks", None) or [])
                ip = resolve_lan_ip(config)
                import ipaddress

                allowed = False
                if ip:
                    try:
                        address = ipaddress.ip_address(str(ip))
                        allowed = any(
                            address in ipaddress.ip_network(str(net), strict=False)
                            for net in networks
                        )
                    except ValueError:
                        allowed = False
                entry = manager_entry_url(config, ip) if allowed else None
                if entry:
                    return [
                        ("本机", local_url),
                        (f"管理面（lan：{', '.join(networks)}）", entry),
                    ]
                return [
                    ("本机", local_url),
                    (
                        "管理面",
                        f"仅允许 LAN 网段 {', '.join(networks) or '(未配置)'}；"
                        "当前未解析到网段内管理地址，请核对 `lwa manager visibility show`",
                    ),
                ]
            if scope == "tailscale":
                tailscale_ip = None
                try:
                    import local_webpage_access.ports as _ports

                    candidates = sorted(_ports._tailscale_ips())
                    tailscale_ip = candidates[0] if candidates else None
                except Exception:  # noqa: BLE001
                    tailscale_ip = None
                entry = manager_entry_url(config, tailscale_ip)
                if entry:
                    return [("本机", local_url), ("管理面（tailscale）", entry)]
                return [
                    ("本机", local_url),
                    (
                        "管理面",
                        "tailscale（未探测到本机 tailscale 地址；请核对 tailscale 状态与 "
                        "`lwa manager visibility show`）",
                    ),
                ]
    except Exception:  # noqa: BLE001
        pass
    ip = resolve_lan_ip(config) or "127.0.0.1"
    lan_entry = manager_entry_url(config, ip) or f"http://{format_http_host(ip)}:{actual_port}/"
    return [("本机", local_url), (_manager_url_label(), lan_entry)]


@app.command("on")
def manager_on() -> None:
    """后台启动管理页（默认 init 后自动执行；managerEnabled=false 时禁用）。"""
    from local_webpage_access.manager_api import (
        TOKEN_ROTATE_HOURS_DEFAULT,
        maybe_rotate_token,
        read_token,
    )
    from local_webpage_access.manager_service import start_manager

    try:
        ws, config, _reg = open_workspace_registry_readonly()
        _reg.close()
        # BUG-446：打印前同步到期轮换，再 read_token，避免打印已失效 token。
        rotate_hours = (
            getattr(config, "managerTokenRotateHours", TOKEN_ROTATE_HOURS_DEFAULT)
            or TOKEN_ROTATE_HOURS_DEFAULT
        )
        maybe_rotate_token(ws, hours=rotate_hours)
        pid = start_manager(ws, config)
        token = read_token(ws) or ""
        typer.secho(f"管理页已启动（pid={pid}）", fg=typer.colors.GREEN)
        # W05/W07/W10：入口展示按实际可见范围（新模型 local 不显示虚假 LAN 入口）；
        # TLS 模式下 manager 收敛回环，本机仍可直连明文回环口。
        for label, url in _manager_entry_lines(config, config.managerPort):
            typer.echo(f"  {label}：{url}")
        typer.echo(f"  token：{token}")
        typer.echo("  停止：lwa manager off")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("off")
def manager_off() -> None:
    """停止后台管理页。"""
    from local_webpage_access.manager_service import foreign_manager_hint, stop_manager

    try:
        ws, config, _reg = open_workspace_registry_readonly()
        _reg.close()
        # IMP-030/030.b：若 manager 自启动单元已加载/启用，先停用，避免 KeepAlive 立刻拉回。
        note, ok = coordinated_autostart_disable(ws, "manager")
        if note:
            typer.secho(note, fg=typer.colors.GREEN if ok else typer.colors.YELLOW)
        if not ok:
            # 单元未能停用 → 停进程会被立即拉回，off 无法生效：阻断并提示先 disable（BUG-147）。
            raise typer.Exit(code=1)
        if not stop_manager(ws):
            typer.secho(
                "管理页停止失败，进程可能仍在运行；请检查 pid 或端口占用后重试",
                fg=typer.colors.RED,
                err=True,
            )
            raise typer.Exit(code=1)
        # BUG-456：本工作区已停，但端口上仍可能是其他工作区的管理页。
        tip = foreign_manager_hint(ws, config)
        if tip:
            typer.secho(tip, fg=typer.colors.YELLOW, err=True)
        else:
            typer.secho("管理页已停止", fg=typer.colors.GREEN)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("status")
def manager_status_cmd() -> None:
    """查看管理页运行状态。"""
    from local_webpage_access.manager_api import read_token
    from local_webpage_access.manager_service import manager_status

    try:
        ws, config, _reg = open_workspace_registry_readonly()
        _reg.close()
        st = manager_status(ws, config)
        running = "运行中" if st["running"] else "未运行"
        typer.echo(f"管理页：{running}")
        typer.echo(f"  配置启用：{st['configured']}（managerEnabled）")
        typer.echo(f"  状态启用：{st['enabled']}")
        if st.get("pid"):
            typer.echo(f"  pid：{st['pid']}")
        for label, url in _manager_entry_lines(config, st.get("port") or config.managerPort):
            typer.echo(f"  {label}：{url}")
        token = read_token(ws)
        if token:
            typer.echo(f"  token：{token}")
        if not st["running"] and st["configured"]:
            typer.echo("  启动：lwa manager on")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("token")
def manager_token(
    json_output: bool = typer.Option(False, "--json", help="以 JSON 格式输出（便于 Agent 解析）"),
) -> None:
    """IMP-046：查看当前管理页 API token 及轮换信息。

    显示 token 明文、颁发时间（createdAt）、下次轮换时间。
    本机 loopback 读请求免 token，写请求与局域网访问必须携带此 token。
    """
    from local_webpage_access.manager_api import read_token_metadata, TOKEN_ROTATE_HOURS_DEFAULT

    try:
        ws, config, _reg = open_workspace_registry_readonly()
        _reg.close()
        meta = read_token_metadata(ws)
        token = meta["token"]
        created_at = meta["createdAt"]
        rotate_hours = (
            getattr(config, "managerTokenRotateHours", TOKEN_ROTATE_HOURS_DEFAULT)
            or TOKEN_ROTATE_HOURS_DEFAULT
        )

        if not token:
            if json_output:
                typer.echo('{"token": null, "message": "token 未颁发；请运行 lwa manager on"}')
            else:
                typer.secho("token 未颁发；请运行 lwa manager on", fg=typer.colors.YELLOW)
            raise typer.Exit(code=1)

        # 计算下次轮换时间
        next_rotate_at = None
        if created_at:
            from datetime import datetime, timedelta

            try:
                created_dt = datetime.fromisoformat(created_at)
                if created_dt.tzinfo is None:
                    created_dt = created_dt.astimezone()
                next_rotate_at = (created_dt + timedelta(hours=rotate_hours)).isoformat(
                    timespec="seconds"
                )
            except (ValueError, TypeError):
                pass

        if json_output:
            import json as _json

            payload = {
                "token": token,
                "createdAt": created_at,
                "rotateHours": rotate_hours,
                "nextRotateAt": next_rotate_at,
            }
            typer.echo(_json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(f"token：{token}")
            if created_at:
                typer.echo(f"  颁发时间：{created_at}")
            else:
                typer.echo("  颁发时间：未知（旧文件缺少 createdAt）")
            typer.echo(f"  轮换周期：{rotate_hours} 小时")
            if next_rotate_at:
                typer.echo(f"  下次轮换：{next_rotate_at}")
            typer.echo("  本机读请求免 token（loopback）；本机写请求与局域网访问须携带此 token。")
            typer.echo("  轮换后旧 token 立即失效，局域网客户端需更新。")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("start")
def manager_start(
    host: str = typer.Option(
        None,
        "--host",
        help="监听地址（默认用配置 managerHost；新模型只接受 127.0.0.1，远程管理须经内部 HTTPS 网关）",
    ),
    port: int = typer.Option(
        None,
        "--port",
        min=1,
        max=65535,
        help="监听端口（默认用配置 managerPort，通常是 17800）",
    ),
) -> None:
    """启动管理页 HTTP 服务（前台运行，Ctrl+C 退出）。"""
    from local_webpage_access.manager_api import (
        TOKEN_ROTATE_HOURS_DEFAULT,
        maybe_rotate_token,
        read_token,
        run_manager,
    )
    from local_webpage_access.ports import format_http_host
    from local_webpage_access.security import assert_no_critical, validate_manager_binding

    try:
        ws, config, _reg = open_workspace_registry_readonly()
        _reg.close()  # manager 会自行打开 registry
        # BUG-446：打印前同步到期轮换，避免冷启动打印已失效 token。
        rotate_hours = (
            getattr(config, "managerTokenRotateHours", TOKEN_ROTATE_HOURS_DEFAULT)
            or TOKEN_ROTATE_HOURS_DEFAULT
        )
        maybe_rotate_token(ws, hours=rotate_hours)
        token = read_token(ws) or ""
        # 直接调用（非经 typer 解析）时 host/port 为 OptionInfo，按未提供处理。
        from local_webpage_access.visibility_runtime import (
            resolve_manager_bind,
            uses_visibility_model,
        )

        host_arg = host if isinstance(host, str) else None
        bind_host = (
            resolve_manager_bind(config, host=host_arg, explicit_host=host_arg is not None)
            if uses_visibility_model(config)
            else (host_arg or config.managerHost)
        )
        bind_port = port if isinstance(port, int) else config.managerPort
        assert_no_critical(
            validate_manager_binding(bind_host, has_token=bool(token), port=bind_port)
        )
        typer.secho(
            f"管理页启动中：http://{format_http_host(bind_host)}:{bind_port}",
            fg=typer.colors.GREEN,
        )
        typer.echo(f"  API token：{token}")
        typer.echo("  未带 token 的 /api/* 请求将被拒绝（401）。")
        typer.echo("  把 zip 放进 inbox/ 或在此页面管理已导入实例。Ctrl+C 退出。")
        run_manager(ws, config, host=bind_host, port=bind_port)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("logs")
def manager_logs(
    tail: int = typer.Option(200, "--tail", "-n", help="显示最近 N 行（0=全文）"),
) -> None:
    """查看管理页运行时日志（``logs/manager.log``）。"""
    from local_webpage_access.manager_service import log_file_path, read_manager_log

    try:
        ws, _config, _reg = open_workspace_registry_readonly()
        _reg.close()
        text = read_manager_log(ws, tail=tail)
        if not text:
            path = log_file_path(ws)
            typer.secho(
                f"管理页日志不存在或为空：{path}",
                fg=typer.colors.YELLOW,
            )
        else:
            typer.echo(text)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


# ---- W10.02：管理面可见范围（local / lan / tailscale，禁止 public）---------

visibility_app = typer.Typer(help="管理工作区管理面可见范围（本地/局域网/组网，禁止公网）")
app.add_typer(visibility_app, name="visibility")


def _visibility_emit_error(exc: Exception, *, json_output: bool) -> None:
    import json

    from local_webpage_access.visibility_status import _redact_text

    raw = _redact_text(str(exc))
    message = raw if isinstance(raw, str) else str(exc)
    code = getattr(exc, "code", None) or (
        "confirmation_required"
        if "需要确认" in message
        else "visibility_error"
    )
    if json_output:
        typer.echo(
            json.dumps(
                {"ok": False, "error": {"code": str(code), "message": message}},
                ensure_ascii=False,
            )
        )
    else:
        typer.secho(f"错误[{code}]：{message}", fg=typer.colors.RED, err=True)


def _visibility_emit_payload(payload: dict, *, json_output: bool, text: str) -> None:
    import json

    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False))
    else:
        typer.echo(text)


@visibility_app.command("show")
def manager_visibility_show(
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """只读显示当前管理面范围与本机恢复地址（不打开/创建数据库）。"""
    try:
        from local_webpage_access.config import load_config
        from local_webpage_access.paths import require_workspace

        ws = require_workspace()
        config = load_config(ws)
        visibility = getattr(config, "visibility", None)
        if visibility is None:
            raise RuntimeError(
                "旧工作区尚未启用可见范围新模型；请先运行 "
                "`lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
        policy = visibility.management.model_dump(mode="json")
        recovery = f"http://127.0.0.1:{config.managerPort}/"
        recovery_available = bool(getattr(config, "managerEnabled", True))
        payload = {
            "ok": True,
            "model": "visibility-v1",
            "readOnly": True,
            "management": policy,
            "localRecoveryUrl": recovery,
            "localRecoveryAvailable": recovery_available,
            "applicationDefault": visibility.applicationDefault.model_dump(mode="json"),
            "outlet": {"enabled": bool(visibility.outlet.enabled)},
        }
        _visibility_emit_payload(
            payload,
            json_output=json_output,
            text=(
                f"管理范围：{policy['scope']}"
                + (f"（{', '.join(policy['networks'])}）" if policy.get("networks") else "")
                + f"\n本机恢复：{recovery}"
                + f"（{'可用' if recovery_available else '管理服务已禁用'}）"
                + f"\n应用默认私有范围：{', '.join(payload['applicationDefault']['private']) or '无'}"
                + f"\n公网出口：{'已激活（空出口不代表已公开）' if payload['outlet']['enabled'] else '未激活'}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _visibility_emit_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


def _management_gateway(ws, config):
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    return StaticVisibilityGateway(ws, config)


@visibility_app.command("set")
def manager_visibility_set(
    scope: str = typer.Argument(..., help="管理面范围：local / lan / tailscale（禁止 public）"),
    network: list[str] = typer.Option(
        [], "--network", "-n", help="LAN 网段（可重复指定，仅 scope=lan 可用）"
    ),
    preview: bool = typer.Option(False, "--preview", help="仅预览影响与确认摘要，不写入"),
    preview_digest: str | None = typer.Option(
        None, "--preview-digest", help="预览返回的 confirmationDigest"
    ),
    confirm: bool = typer.Option(False, "--confirm", help="确认可能使当前远程会话失联的变更"),
    session_source: str = typer.Option(
        "127.0.0.1", "--session-source", help="当前会话来源 IP（默认本机回环）"
    ),
    session_kind: str = typer.Option(
        "local", "--session-kind", help="当前会话类别：local / lan / tailscale"
    ),
    operation_id: str | None = typer.Option(
        None, "--operation-id", help="幂等操作 ID（重复请求返回原结果）"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """预览并确认管理工作区管理面范围；本机回环恢复通道始终保留。"""
    from local_webpage_access.visibility_manager import (
        apply_management_change,
        parse_management_policy,
        preview_management_change,
    )

    try:
        from local_webpage_access.config import load_config
        from local_webpage_access.paths import require_workspace

        ws = require_workspace()
        config = load_config(ws)
        visibility = getattr(config, "visibility", None)
        if visibility is None:
            raise RuntimeError(
                "旧工作区尚未启用可见范围新模型；拒绝修改管理范围。请先运行 "
                "`lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
        target = parse_management_policy({"scope": scope, "networks": list(network)})
        recovery = f"http://127.0.0.1:{config.managerPort}/"
        recovery_available = bool(getattr(config, "managerEnabled", True))
        result_preview = preview_management_change(
            visibility.management,
            target,
            session_source=session_source,
            session_kind=session_kind,
            local_recovery_url=recovery,
            local_recovery_available=recovery_available,
            workspace=ws,
            config=config,
        )
        if preview:
            payload = {"ok": True, "preview": result_preview}
            _visibility_emit_payload(
                payload,
                json_output=json_output,
                text=(
                    f"目标管理范围：{result_preview['target']['scope']}"
                    + (
                        f"（{', '.join(result_preview['target']['networks'])}）"
                        if result_preview["target"].get("networks")
                        else ""
                    )
                    + f"\n新增入口：{', '.join(result_preview.get('addedEntries') or []) or '无'}"
                    + f"\n移除入口：{', '.join(result_preview.get('removedEntries') or []) or '无'}"
                    + f"\n当前会话失联风险：{'是' if result_preview['losesSessionAccess'] else '否'}"
                    + f"\n需要确认：{'是' if result_preview['requiresConfirmation'] else '否'}"
                    + f"\n阻断：{'是' if result_preview.get('blocked') else '否'}"
                    + f"\n阻断理由：{'；'.join(result_preview.get('blockedReasons') or []) or '无'}"
                    + f"\n确认摘要：{result_preview['confirmationDigest']}"
                    + f"\n本机恢复：{result_preview['localRecoveryUrl']}"
                    + f"（{'可用' if result_preview.get('localRecoveryAvailable') else '不可用'}）"
                ),
            )
            return
        if not preview_digest:
            exc = RuntimeError("缺少预览确认摘要：请先运行 --preview，再携带 --preview-digest 确认")
            exc.code = "missing_confirmation"  # type: ignore[attr-defined]
            raise exc
        if result_preview["requiresConfirmation"] and not confirm:
            exc = RuntimeError("该管理范围变更需要显式确认（--confirm）")
            exc.code = "confirmation_required"  # type: ignore[attr-defined]
            raise exc
        result = apply_management_change(
            ws,
            target,
            preview_digest=preview_digest,
            confirmed=confirm,
            session_source=session_source,
            session_kind=session_kind,
            gateway=_management_gateway(ws, config),
            operation_id=operation_id,
        )
        payload = {"ok": True, **result, "preview": result_preview}
        _visibility_emit_payload(
            payload,
            json_output=json_output,
            text=(
                f"管理范围已更新：{result['policy']['scope']}"
                + (
                    f"（{', '.join(result['policy']['networks'])}）"
                    if result["policy"].get("networks")
                    else ""
                )
                + f"\n本机恢复：{result['localRecoveryUrl']}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _visibility_emit_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


def _application_default_values(
    values: list[str] | None, private: list[str] | None
) -> list[str]:
    raw: list[str] = []
    for item in list(values or []) + list(private or []):
        for token in str(item).replace(",", " ").split():
            raw.append(token.strip())
    normalized: list[str] = []
    for token in raw:
        lowered = token.lower()
        if lowered in {"", "local", "none", "off", "empty"}:
            continue
        if lowered in {"lan", "tailscale"}:
            if lowered not in normalized:
                normalized.append(lowered)
            continue
        raise ValueError(f"应用默认值仅允许 lan / tailscale（禁止 {token!r}）；使用 local 或 --reset 清空")
    return normalized


@visibility_app.command("default")
@visibility_app.command("defaults")
@visibility_app.command("application-default")
def manager_visibility_default(
    values: list[str] | None = typer.Argument(
        None, help="新应用私有默认范围：lan / tailscale；local 或留空表示空集合"
    ),
    private: list[str] | None = typer.Option(
        None, "--private", help="新应用私有默认范围（可重复：lan / tailscale）"
    ),
    reset: bool = typer.Option(False, "--reset", help="改回空集合（仅本机）"),
    preview: bool = typer.Option(False, "--preview", help="仅预览影响与确认摘要，不写入"),
    preview_digest: str | None = typer.Option(
        None, "--preview-digest", help="预览返回的 confirmationDigest"
    ),
    confirm: bool = typer.Option(False, "--confirm", help="兼容选项；应用默认值不追溯已有实例"),
    operation_id: str | None = typer.Option(
        None, "--operation-id", help="幂等操作 ID（重复请求返回原结果）"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出 JSON"),
) -> None:
    """预览或应用已有工作区的新应用默认私有范围（不追溯已有实例）。"""
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        preview_application_default_change,
    )

    try:
        from local_webpage_access.config import load_config
        from local_webpage_access.paths import require_workspace

        ws = require_workspace()
        config = load_config(ws)
        if getattr(config, "visibility", None) is None:
            raise RuntimeError(
                "旧工作区尚未启用可见范围新模型；请先运行 "
                "`lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
        target_private = (
            []
            if reset
            else list(config.visibility.applicationDefault.private)
            if preview and not values and private is None
            else _application_default_values(values, private)
        )
        result_preview = preview_application_default_change(
            ws, target_private, config=config
        )
        if preview:
            payload = {"ok": True, "preview": result_preview}
            _visibility_emit_payload(
                payload,
                json_output=json_output,
                text=(
                    f"应用默认私有范围：{', '.join(result_preview['current']['private']) or '无'}"
                    f" -> {', '.join(result_preview['target']['private']) or '无'}"
                    + f"\n需要确认：{'是' if result_preview['requiresConfirmation'] else '否'}"
                    + "\n作用范围：仅之后新实例，不追溯已有实例"
                    + f"\n确认摘要：{result_preview['confirmationDigest']}"
                ),
            )
            return
        if not preview_digest:
            exc = RuntimeError("缺少预览确认摘要：请先运行 --preview，再携带 --preview-digest 确认")
            exc.code = "missing_confirmation"  # type: ignore[attr-defined]
            raise exc
        result = apply_application_default_change(
            ws,
            target_private,
            preview_digest=preview_digest,
            config=config,
            operation_id=operation_id,
        )
        payload = {"ok": True, **result, "preview": result_preview}
        _visibility_emit_payload(
            payload,
            json_output=json_output,
            text=(
                f"应用默认私有范围已更新："
                f"{', '.join(result['applicationDefault']['private']) or '无（仅本机）'}"
                f"\n不追溯已有实例：是"
                f"\n操作：{result.get('operation_id')}"
            ),
        )
    except Exception as exc:  # noqa: BLE001
        _visibility_emit_error(exc, json_output=json_output)
        raise typer.Exit(code=1) from exc


__all__ = ["app", "visibility_app"]
