"""access 子命令（gateway-switch-access-review 建议 B/C/I）：``lwa access refresh|review``。

* ``lwa access refresh`` —— 用当前 LAN IP 重算所有实例 ``lanUrl``/``routeUrl``
  并落盘（G1，DHCP/换网后地址漂移自愈）。
* ``lwa access review`` —— 对声明 URL 做真探活（入口 HTML + 抽样绝对路径子资源
  + 端口独占），避免「入口 200 ≠ 页面可渲染」（G2/G5）；G6 默认提示需 rebuild
  的实例，``--rebuild-if-needed`` 时对 IMP-023 命中实例自动重建。
* ``lwa access record-observation`` —— 记录一次受约束的外部观测（位置/协议/
  响应/时间）。guest 或 Windows 本机成功不能升格为局域网已验证。
"""

from __future__ import annotations

import ipaddress

import typer

from local_webpage_access.cli._common import (
    log,
    open_workspace_registry,
    open_workspace_registry_readonly,
)
from local_webpage_access.errors import LwaError

app = typer.Typer(help="访问地址刷新与可用性复核（G1/G2/G5/G6）")
lan_app = typer.Typer(help="查看或修改当前工作区的 LAN 地址策略", no_args_is_help=True)
app.add_typer(lan_app, name="lan")


@lan_app.command("show")
def lan_show() -> None:
    """查看当前策略、选中地址和自动候选。"""
    from local_webpage_access.config import load_config
    from local_webpage_access.lan_network import lan_candidates
    from local_webpage_access.paths import require_workspace
    from local_webpage_access.ports import (
        lan_reason_text,
        resolve_lan_ip,
        resolve_lan_resolution,
    )

    try:
        config = load_config(require_workspace())
    except LwaError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    lan_ip = resolve_lan_ip(config)
    typer.echo(f"LAN 策略：{config.lanIpStrategy}")
    typer.echo(f"当前 LAN IP：{lan_ip or '(无)'}")
    candidates = lan_candidates()
    if candidates is None:
        typer.echo("系统接口枚举不可用")
    elif not candidates:
        typer.echo("无可用自动候选")
    else:
        typer.echo("自动候选（按优先级）：")
        for candidate in candidates:
            typer.echo(f"  {candidate.interface}  {candidate.medium}  {candidate.address}")
    if lan_ip is None:
        resolution = resolve_lan_resolution(config)
        reason = lan_reason_text(resolution.reason, resolution.probe_address)
        if reason:
            typer.secho(f"自动地址状态：{reason}", fg=typer.colors.YELLOW)
        typer.echo("可运行 lwa access lan set <IP> 固定可信地址；已有链接已保留，需复核。")


@lan_app.command("set")
def lan_set(address: str = typer.Argument(..., help="固定使用的 LAN IP 地址")) -> None:
    """固定 LAN 地址并刷新实例入口（仅 IPv4，与 LAN 策略一致）。"""
    from local_webpage_access.lan_network import usable_lan_address

    try:
        parsed = ipaddress.ip_address(address)
    except ValueError as exc:
        raise typer.BadParameter("请输入可发布的 IPv4 地址") from exc
    if not isinstance(parsed, ipaddress.IPv4Address) or not usable_lan_address(str(parsed)):
        raise typer.BadParameter("仅支持可发布的 IPv4 地址；LAN 新模型不开放 IPv6")
    _apply_lan_policy(str(parsed))


@lan_app.command("auto")
def lan_auto() -> None:
    """恢复自动选择并刷新实例入口。"""
    _apply_lan_policy(None)


def _apply_lan_policy(address: str | None) -> None:
    from local_webpage_access.access import refresh_network_entries
    from local_webpage_access.lan_policy import write_lan_policy

    try:
        workspace, _, registry = open_workspace_registry()
        try:
            config = write_lan_policy(workspace, address)
            typer.echo(f"已保存 LAN 策略：{config.lanIpStrategy}")
            report = refresh_network_entries(workspace, config, registry)
        finally:
            registry.close()
    except LwaError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"当前 LAN IP：{report.lan_ip or '(无)'}")
    typer.echo(f"已刷新 {len(report.refreshed)} 个实例")
    if report.lan_ip is None:
        from local_webpage_access.ports import lan_reason_text

        reason = lan_reason_text(report.lan_reason, report.lan_probe_address)
        typer.secho(
            f"未选到可用 LAN IP，已保留现有地址。{reason or ''}",
            fg=typer.colors.YELLOW,
        )
    elif report.skipped:
        typer.secho(
            f"以下实例本次未刷新：{', '.join(report.skipped)}。可运行 lwa access refresh 重试。",
            fg=typer.colors.YELLOW,
        )
    if report.caddy_reload_error:
        typer.secho(f"Caddy TLS 入口同步失败：{report.caddy_reload_error}", fg=typer.colors.YELLOW)
    elif report.caddy_reloaded:
        typer.echo("已同步在线 Caddy 的 TLS 入口。")



@app.command("refresh")
def access_refresh() -> None:
    """刷新所有实例的 LAN 访问地址（G1）。

    用当前 ``resolve_lan_ip`` 重算 ``lanUrl``/``routeUrl``。DHCP 换网 / 重启网关
    后管理页链接失效时运行此命令即可自愈，无需逐实例 restart。
    """
    from local_webpage_access.access import refresh_network_entries

    try:
        ws, config, reg = open_workspace_registry()
        try:
            report = refresh_network_entries(ws, config, reg)
        finally:
            reg.close()
        typer.secho("访问地址刷新完成", fg=typer.colors.GREEN)
        typer.echo(f"  当前 LAN IP：{report.lan_ip or '(无)'}")
        if report.lan_ip is None:
            from local_webpage_access.ports import lan_reason_text

            reason = lan_reason_text(report.lan_reason, report.lan_probe_address)
            typer.secho(
                f"  {reason or '未解析到 LAN IP'}；已保留现有地址，未同步在线 Caddy",
                fg=typer.colors.YELLOW,
            )
        typer.echo(
            f"  刷新实例：{len(report.refreshed)} 个（其中 {report.drifted_count} 个地址漂移）"
        )
        for item in report.refreshed:
            if item.drifted:
                typer.secho(
                    f"    · {item.instance_id}：{item.old_host or '(空)'} → {item.new_host or '(无)'}",
                    fg=typer.colors.YELLOW,
                )
            else:
                typer.echo(f"    · {item.instance_id}：{item.new_host or '(无)'}（未漂移）")
        if report.skipped:
            typer.echo(f"  跳过：{', '.join(report.skipped)}（无 hostPort 或 manifest 缺失）")
        if report.caddy_reloaded:
            typer.secho("  已按当前 LAN IP 重载 Caddy TLS 站点绑定", fg=typer.colors.GREEN)
        elif report.caddy_reload_error:
            typer.secho(
                f"  Caddy TLS 绑定未重载：{report.caddy_reload_error}（可手动 lwa gateway on）",
                fg=typer.colors.YELLOW,
            )
        typer.echo("  下一步：lwa access review 复核可用性")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("review")
def access_review(
    json_output: bool = typer.Option(False, "--json", help="输出 JSON 报告（便于脚本解析）"),
    rebuild_if_needed: bool = typer.Option(
        False,
        "--rebuild-if-needed",
        help="对检出 IMP-023 空 200 的实例自动 lwa rebuild（默认仅检查并提示）",
    ),
) -> None:
    """复核各实例声明访问 URL 的真实可用性（G2/G5/G6）。

    探测回环 + lanUrl + routeUrl，并对别名入口做 SPA 绝对路径子资源空 200 检测
    （IMP-023）。默认只提示建议 rebuild 的实例；加 ``--rebuild-if-needed`` 时对
    命中实例自动重建。
    """
    import json as json_mod

    from local_webpage_access.access import (
        format_review_report,
        maybe_rebuild_after_review,
        review_access,
    )

    try:
        if rebuild_if_needed:
            ws, config, reg = open_workspace_registry()
        else:
            ws, config, reg = open_workspace_registry_readonly()
        try:
            report = review_access(ws, config, reg)
            rebuild_report = maybe_rebuild_after_review(
                ws,
                config,
                reg,
                report,
                rebuild_if_needed=rebuild_if_needed,
            )
        finally:
            reg.close()
        if json_output:
            payload = report.to_dict()
            payload["rebuild"] = rebuild_report.to_dict()
            typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))
        else:
            typer.echo(format_review_report(report, rebuild_report=rebuild_report))
        if report.has_failures or not rebuild_report.all_ok:
            raise typer.Exit(code=1)
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


@app.command("record-observation")
def access_record_observation(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    vantage: str = typer.Option(
        ...,
        "--vantage",
        help="观察位置：lan-client / windows-host / guest",
    ),
    protocol: str = typer.Option(..., "--protocol", help="http 或 https"),
    evidence: str = typer.Option(
        ...,
        "--evidence",
        help="响应证据：content-match / page / timeout / connection-refused / tls-error / auth-401",
    ),
    status_code: int | None = typer.Option(
        None, "--status", help="HTTP 状态码；成功证据必填"
    ),
    url: str | None = typer.Option(None, "--url", help="实际访问的完整 HTTP(S) URL；省略则仅留证，不升格为外部已验证"),
) -> None:
    """记录一次外部观测。LWA 不会自己从其他设备探测。"""
    from local_webpage_access.access import record_lan_observation

    try:
        ws, config, reg = open_workspace_registry()
        try:
            result = record_lan_observation(
                ws,
                config,
                instance_id,
                vantage=vantage,
                protocol=protocol,
                evidence=evidence,
                status_code=status_code,
                url=url,
            )
        finally:
            reg.close()
        typer.secho("已记录外部观测", fg=typer.colors.GREEN)
        typer.echo(f"  暴露状态：{result['lanExposure']}")
        obs = result.get("lanObservation") or {}
        typer.echo(
            "  证据："
            f"{obs.get('vantage')} {obs.get('protocol')} "
            f"{obs.get('evidence')} {obs.get('observedAt')}"
        )
        if result.get("lanObservationStale"):
            typer.secho("  观测 URL 缺失、无效或与当前网络/入口不匹配，不能作为外部已验证", fg=typer.colors.YELLOW)
        if result.get("hostLanUrl"):
            typer.echo(f"  候选：{result['hostLanUrl']}")
    except LwaError as exc:
        log.error(str(exc), extra=exc.context)
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=1)


# ---- W07/W08/W10：可见范围、公网出口与只读状态查询 -------------------------


def _visibility_gateway(ws, config):
    """返回可见范围网关适配器（测试可替换本函数）。"""
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    return StaticVisibilityGateway(ws, config)


def _visibility_probes(ws, config, registry=None):
    """统一只读核验探针集合（与 manager API / Agent 共用，W08-B03.1）。"""
    from local_webpage_access.visibility_status import build_visibility_probes

    return build_visibility_probes(ws, config, registry, include_platform=True)


def _manifest_host_ports(ws, registry) -> dict[str, int]:
    from local_webpage_access.models import InstanceManifest

    ports: dict[str, int] = {}
    for row in registry.list_instances():
        iid = str(row.get("id") or "")
        if not iid:
            continue
        path = ws.app_manifest_path(iid)
        if not path.is_file():
            continue
        try:
            manifest = InstanceManifest.load(path)
        except Exception:  # noqa: BLE001
            continue
        port = None
        if manifest.network is not None:
            port = manifest.network.hostPort
        if port is None and manifest.static is not None:
            port = manifest.static.hostPort
        if port is None and manifest.container is not None:
            port = manifest.container.hostPort
        if port is not None:
            ports[iid] = int(port)
    return ports


def _emit_cli_error(exc: Exception, json_output: bool) -> None:
    import json as json_mod

    from local_webpage_access.visibility_status import _redact_text

    raw = _redact_text(str(exc))
    message = raw if isinstance(raw, str) else str(exc)
    code = getattr(exc, "code", None) or "visibility_error"
    if json_output:
        typer.echo(
            json_mod.dumps(
                {"ok": False, "error": {"code": code, "message": message}},
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


def _print_payload(payload: dict, json_output: bool, text: str) -> None:
    if json_output:
        import json as json_mod

        typer.echo(json_mod.dumps(payload, ensure_ascii=False, indent=2))
    else:
        typer.echo(text)


@app.command("show")
def access_show(
    instance_id: str | None = typer.Argument(None, help="可选实例 ID；省略显示整个工作区"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """只读查询可见范围、授权、运行状态与最近失败（不改变授权/不触发访问）。"""
    from local_webpage_access.visibility_status import (
        collect_visibility_snapshot,
        format_visibility_snapshot_text,
    )

    try:
        ws, config, reg = open_workspace_registry_readonly()
        try:
            probes = _visibility_probes(ws, config, reg)
            snapshot = collect_visibility_snapshot(
                ws,
                config=config,
                registry=reg,
                runtime_loader=probes.get("runtime_loader"),
                listener_checker=probes.get("listener_checker"),
                host_ports=probes.get("host_ports") or _manifest_host_ports(ws, reg),
                host_port_checker=probes.get("host_port_checker"),
                gateway_running=probes.get("gateway_running"),
                docker_checker=probes.get("docker_checker"),
                wsl_checker=probes.get("wsl_checker"),
                instance_id=instance_id,
                auto_detect_gateway=False,
            )
        finally:
            reg.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    if instance_id is not None:
        entry = (snapshot.get("instances") or {}).get(instance_id)
        if entry is None:
            _emit_cli_error(
                LwaError(f"实例 {instance_id} 不存在", code="not_found"), json_output
            )
        payload = {
            "ok": True,
            **entry,
            "recentOperations": snapshot.get("recentOperations"),
            "recentOperationsStatus": snapshot.get("recentOperationsStatus"),
        }
        migration = snapshot.get("migrationRecovery")
        if isinstance(migration, dict) and migration.get("message"):
            payload["migrationRecovery"] = migration
        text = (
            f"实例 {instance_id}：{entry.get('statusLabel') or entry.get('status')}\n"
            f"原因：{entry.get('reason')}"
        )
        if isinstance(migration, dict) and migration.get("message"):
            text += f"\n迁移状态：{migration.get('message')}"
            if migration.get("hint"):
                text += f"\n下一步：{migration.get('hint')}"
            for command in migration.get("nextCommands") or []:
                text += f"\n  - {command}"
        if entry.get("possiblyPublic") and entry.get("status") != "effective":
            text += "\n风险：公网入口可能仍未清理，请核实运行网关配置"
        for url in entry.get("recommendedUrls") or []:
            kind = str(url.get("kind") or "")
            if kind.startswith("http-share-"):
                label = f"HTTP 分享 {kind[len('http-share-'):]}（明文，额外入口）"
            elif kind.startswith("private-"):
                secure = str(url.get("url") or "").lower().startswith("https://")
                prefix = "HTTPS 主地址" if secure else "HTTP 主地址（明文）"
                label = f"{prefix} {kind[len('private-'):]}"
            else:
                label = kind
            text += f"\n可用地址（{label}）：{url['url']}"
        share_info = entry.get("httpShare") or {}
        if isinstance(share_info, dict) and share_info.get("status"):
            text += f"\nHTTP 分享状态：{share_info.get('status')}"
        for item in share_info.get("entries") or []:
            if isinstance(item, dict) and not item.get("verified"):
                text += (
                    f"\nHTTP 分享风险（{item.get('scope')}）："
                    f"{item.get('risk') or '未核实'}"
                )
    else:
        payload = {"ok": True, **snapshot}
        text = format_visibility_snapshot_text(snapshot)
    _print_payload(payload, json_output, text)


@app.command("status")
def access_status(
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON 快照"),
) -> None:
    """只读工作区可见范围状态快照（等同 `lwa access show --json` 的文本/JSON）。"""
    access_show(None, json_output)


def _visibility_entry_label(item: dict) -> str:
    kind = str(item.get("kind") or "")
    if kind == "private":
        return f"私网 {item.get('scope')}"
    if kind == "public":
        return (
            f"公网 {item.get('mode')}@{item.get('listen_host')}:{item.get('listen_port')}"
        )
    if kind == "lan_network":
        return f"LAN 网段 {item.get('network') or item.get('scope')}"
    return str(item)


def _visibility_preview_text(preview: dict, *, label: str) -> str:
    added = [_visibility_entry_label(x) for x in (preview.get("added") or []) if isinstance(x, dict)]
    removed = [_visibility_entry_label(x) for x in (preview.get("removed") or []) if isinstance(x, dict)]
    blocked_reasons = [
        str(x) for x in (preview.get("blocked_reasons") or preview.get("blockedReasons") or [])
    ]
    lines = [
        f"{label}预览",
        f"新增入口：{'、'.join(added) or '无'}",
        f"撤销入口：{'、'.join(removed) or '无'}",
    ]
    checks = preview.get("security_checks") or preview.get("publicChecks") or []
    if isinstance(checks, list) and checks:
        lines.append("公开前检查：")
        for item in checks:
            if isinstance(item, dict):
                lines.append(
                    f"  - {item.get('name')}: {item.get('status')} {item.get('message') or ''}".rstrip()
                )
    capability = preview.get("capability") or preview.get("gateway_capability")
    if isinstance(capability, dict):
        lines.append(
            f"网关能力：{'就绪' if capability.get('ready') else '不可用'}"
            + (
                f"（{'；'.join(str(r) for r in capability.get('reasons') or [])}）"
                if capability.get("reasons")
                else ""
            )
        )
    lines.extend(
        [
            f"阻断：{'是' if (preview.get('blocked') or blocked_reasons) else '否'}",
            f"阻断理由：{'；'.join(blocked_reasons) or '无'}",
            f"需要确认：{'是' if preview.get('requires_confirmation', preview.get('requiresConfirmation')) else '否'}",
            f"确认摘要：{preview.get('confirmation_digest') or preview.get('confirmationDigest')}",
        ]
    )
    warnings = preview.get("warnings") or []
    if isinstance(warnings, list) and warnings:
        lines.append("提示：")
        lines.extend(f"  - {w}" for w in warnings)
    return "\n".join(lines)


@app.command("outlet")
def access_outlet(
    enable: bool = typer.Option(False, "--enable", help="激活工作区公网出口（不公开任何应用）"),
    disable: bool = typer.Option(False, "--disable", help="停用公网出口并撤回全部公开实例"),
    preview_only: bool = typer.Option(False, "--preview", help="只预览影响与确认摘要"),
    preview_digest: str | None = typer.Option(None, "--preview-digest", help="预览确认摘要"),
    confirm: bool = typer.Option(False, "--confirm", help="确认停用出口影响"),
    operation_id: str | None = typer.Option(None, "--operation-id", help="幂等操作 ID"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """查询、激活或停用工作区逻辑公网出口。"""
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        outlet_status,
        preview_outlet_change,
    )

    if enable and disable:
        typer.secho("--enable 与 --disable 不能同时使用", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    try:
        read_only = preview_only or (not enable and not disable)
        if read_only:
            ws, config, reg = open_workspace_registry_readonly()
        else:
            ws, config, reg = open_workspace_registry()
        try:
            if not enable and not disable:
                from local_webpage_access.visibility_status import (
                    build_visibility_probes,
                    collect_visibility_snapshot,
                )

                probes = build_visibility_probes(
                    ws, config, reg, include_platform=False
                )
                snapshot = collect_visibility_snapshot(
                    ws,
                    config=config,
                    registry=reg,
                    runtime_loader=probes.get("runtime_loader"),
                    listener_checker=probes.get("listener_checker"),
                    host_ports=probes.get("host_ports"),
                    host_port_checker=probes.get("host_port_checker"),
                    gateway_running=probes.get("gateway_running"),
                    auto_detect_gateway=False,
                )
                status = snapshot.get("outlet") or outlet_status(reg, config)
                payload = {"ok": True, **status}
                deps = ", ".join(d["instance_id"] for d in status["dependencies"]) or "无"
                text = (
                    f"公网出口：{'已激活' if status['enabled'] else '未激活'}\n"
                    f"依赖公开实例：{deps}\n"
                    f"自身网关能力：{'就绪' if status['capability']['ready'] else '不可用'}\n"
                    f"公网监听核实：{status.get('publicListeningStatus', 'unknown')}"
                )
                _print_payload(payload, json_output, text)
                return
            gateway = _visibility_gateway(ws, config)
            preview = preview_outlet_change(
                ws, reg, enable, config=config, gateway=gateway
            )
            if preview_only:
                payload = {"ok": True, "preview": preview}
                deps = [
                    f"{d.get('instance_id')} ({d.get('mode')}@{d.get('listen_host')}:{d.get('listen_port')})"
                    for d in preview.get("dependencies") or []
                    if isinstance(d, dict)
                ]
                reasons = [str(r) for r in preview.get("blockedReasons") or []]
                cap = preview.get("capability") or {}
                if isinstance(cap, dict) and not cap.get("ready", True):
                    reasons.extend(str(r) for r in cap.get("reasons") or [])
                text = (
                    f"出口变更预览：{preview['currentEnabled']} -> {preview['targetEnabled']}\n"
                    f"新增入口：{'出口启用（不自动公开应用）' if preview.get('targetEnabled') else '无'}\n"
                    f"撤销入口：{'、'.join(deps) or '无'}\n"
                    f"依赖实例：{', '.join(str(d.get('instance_id')) for d in preview.get('dependencies') or []) or '无'}\n"
                    f"阻断：{'是' if preview.get('blocked') else '否'}\n"
                    f"阻断理由：{'；'.join(reasons) or '无'}\n"
                    f"需要确认：{preview['requiresConfirmation']}\n"
                    f"确认摘要：{preview['confirmationDigest']}"
                )
                _print_payload(payload, json_output, text)
                return
            if not preview_digest:
                raise LwaError(
                    "缺少预览确认摘要；请先用 --preview 获取 --preview-digest 后再执行",
                    code="missing_confirmation",
                )
            result = apply_outlet_change(
                ws,
                reg,
                enable,
                preview_digest=preview_digest,
                confirmed=confirm,
                config=config,
                gateway=gateway,
                operation_id=operation_id,
            )
        finally:
            reg.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    partial = bool(result.get("failed") or result.get("possiblyPublic"))
    payload = {"ok": not partial, **result}
    if partial:
        payload["error"] = {
            "code": "outlet_partial_failure",
            "message": "停用公网出口未能完全清理部分入口；相关授权保持待处理状态，请重试或人工核实",
        }
    text = (
        f"公网出口：{'已激活' if result.get('enabled') else '未激活'}\n"
        f"已撤回：{', '.join(result.get('revoked') or []) or '无'}\n"
        f"失败：{', '.join((result.get('failed') or {}).keys()) or '无'}"
    )
    if result.get("possiblyPublic"):
        text += "\n风险：部分实例撤回失败，可能仍公开，请重试或停机排查"
    if result.get("note"):
        text += f"\n{result['note']}"
    _print_payload(payload, json_output, text)
    if partial:
        raise typer.Exit(code=1)


@app.command("set")
def access_set(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    preset: str | None = typer.Argument(
        None, help="私网预设：local / lan / tailscale / lan+tailscale；public 须配合 --mode"
    ),
    private: list[str] | None = typer.Option(None, "--private", help="私网范围（可重复：lan / tailscale）"),
    http_share: str | None = typer.Option(
        None,
        "--http-share",
        help="私网 HTTP 分享范围：lan / tailscale / lan,tailscale / none（省略则保留现有授权交集）",
    ),
    lan_networks: list[str] | None = typer.Option(
        None, "--lan-network", help="实例 LAN 授权网段（可重复；省略则保留现有覆盖）"
    ),
    mode: str | None = typer.Option(None, "--mode", help="公网接入方式：direct / loopback（必须显式）"),
    listen_host: str | None = typer.Option(None, "--listen-host", help="公网专用监听地址"),
    listen_port: int | None = typer.Option(None, "--listen-port", help="公网专用监听端口"),
    address_family: str | None = typer.Option(None, "--family", help="地址族 ipv4 / ipv6"),
    preview_only: bool = typer.Option(False, "--preview", help="只预览并输出确认摘要"),
    preview_digest: str | None = typer.Option(None, "--preview-digest", help="预览确认摘要"),
    confirm: bool = typer.Option(False, "--confirm", help="确认缩减/切换/新增公网入口"),
    operation_id: str | None = typer.Option(None, "--operation-id", help="幂等操作 ID"),
    expected_revision: int | None = typer.Option(
        None, "--expected-revision", min=1, help="预期实例策略修订，防止并发覆盖"
    ),
    alias: str | None = typer.Option(None, "--alias", help="已持久化的实例路径别名"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """预览/申请/切换实例可见范围；公网必须显式方式并先预览确认。"""
    from local_webpage_access.visibility_policy import (
        InstanceVisibilityPolicy,
        PublicGrant,
        parse_instance_visibility,
        resolve_http_share_scopes,
    )
    from local_webpage_access.visibility_publish import apply_publish, preview_publish
    from local_webpage_access.visibility_service import (
        _current_public_binding,
        apply_policy_change,
        preview_instance_policy,
    )
    from local_webpage_access.visibility_store import get_instance_state

    try:
        if preview_only:
            ws, config, reg = open_workspace_registry_readonly()
        else:
            ws, config, reg = open_workspace_registry()
        try:
            state = get_instance_state(reg, instance_id)
            if state is None:
                raise LwaError(f"实例 {instance_id} 不存在", code="not_found")
            if state.get("state") != "active":
                raise LwaError(
                    f"实例 {instance_id} 缺少有效可见范围身份", code="visibility_blocked"
                )
            current_private = list(state.get("private_scope") or [])
            current_http_share = list(state.get("http_share_scopes") or [])
            gateway = _visibility_gateway(ws, config)
            private_presets = {"local", "lan", "tailscale", "lan+tailscale", "tailscale+lan"}
            if preset is not None and preset not in private_presets and preset != "public":
                raise ValueError(f"未知可见范围预设：{preset!r}")
            if not mode and any(v is not None for v in (listen_host, listen_port, address_family)):
                raise ValueError("公网监听参数必须同时指定 --mode direct 或 loopback")
            if preset in private_presets:
                if private is not None:
                    raise ValueError(
                        f"私网预设 {preset!r} 与 --private 参数不能同时使用"
                    )
                if mode:
                    raise ValueError("私网预设与 --mode 公网参数不能混用")
                target_private = list(parse_instance_visibility(preset).private)
            elif preset == "public":
                if not mode:
                    raise ValueError("public 预设必须显式选择 --mode direct 或 --mode loopback")
                target_private = list(private) if private is not None else current_private
            elif preset is None:
                if mode:
                    target_private = list(private) if private is not None else current_private
                else:
                    if private is None and lan_networks is None and http_share is None:
                        raise ValueError(
                            "请提供私网预设（local/lan/tailscale）、--private、--http-share、--lan-network 或 public --mode"
                        )
                    target_private = list(private) if private is not None else current_private
            if private is not None:
                for item in private:
                    if str(item) not in ("lan", "tailscale"):
                        raise ValueError("--private 仅允许 lan / tailscale")
            if http_share is not None:
                raw_share = http_share.strip()
                if raw_share.lower() in ("", "none", "off", "无"):
                    requested_share: list[str] = []
                else:
                    raw_parts = [part.strip() for part in raw_share.split(",")]
                    if any(not part for part in raw_parts):
                        # 纯逗号/空段不得被静默过滤（会误清空全部分享）；关闭请显式 none。
                        raise ValueError(
                            "--http-share 含空片段；请使用 lan / tailscale / lan,tailscale，"
                            "关闭全部分享请显式传 none"
                        )
                    requested_share = raw_parts
                    for item in requested_share:
                        if item not in ("lan", "tailscale"):
                            raise ValueError("--http-share 仅允许 lan / tailscale / none")
                target_http_share = resolve_http_share_scopes(
                    target_private,
                    current=current_http_share,
                    requested=requested_share,
                    requested_provided=True,
                )
            else:
                target_http_share = resolve_http_share_scopes(
                    target_private,
                    current=current_http_share,
                    requested=None,
                    requested_provided=False,
                )
            if mode:
                if listen_host is None or listen_port is None:
                    raise ValueError("公网申请必须提供 --listen-host 与 --listen-port")
                preview = preview_publish(
                    ws,
                    reg,
                    instance_id,
                    mode=mode,
                    listen_host=listen_host,
                    listen_port=listen_port,
                    address_family=address_family,
                    private=target_private,
                    lan_networks=lan_networks,
                    http_share_scopes=target_http_share,
                    config=config,
                    gateway=gateway,
                    alias=alias,
                    expected_revision=expected_revision,
                )
                if preview_only:
                    payload = {"ok": True, "preview": preview}
                    text = (
                        f"公网预览：{preview.get('mode')} {preview.get('listen_host')}:{preview.get('listen_port')}\n"
                        + _visibility_preview_text(preview, label="可见范围")
                    )
                    _print_payload(payload, json_output, text)
                    return
                if not preview_digest:
                    raise LwaError(
                        "缺少预览确认摘要；请先用 --preview 获取 --preview-digest 后再执行",
                        code="missing_confirmation",
                    )
                result = apply_publish(
                    ws,
                    reg,
                    instance_id,
                    mode=mode,
                    listen_host=listen_host,
                    listen_port=listen_port,
                    address_family=address_family,
                    private=target_private,
                    lan_networks=lan_networks,
                    http_share_scopes=target_http_share,
                    preview_digest=preview_digest,
                    confirmed=confirm,
                    gateway=gateway,
                    config=config,
                    operation_id=operation_id,
                    alias=alias,
                    expected_revision=expected_revision,
                )
            else:
                partial_private = preset is None
                preserved_binding = None
                target_public = None
                if partial_private:
                    # --private 是局部编辑：保留已存在的公网绑定，与管理 API 的
                    # 缺省 public 语义一致。整组预设（local/lan/...）才替换整组策略。
                    identity = state.get("identity") or state.get("instance_identity")
                    binding = (
                        _current_public_binding(reg, instance_id, str(identity))
                        if identity
                        else None
                    )
                    if isinstance(binding, dict) and binding.get("mode"):
                        target_public = PublicGrant(
                            mode=binding["mode"],
                            protocol=binding.get("protocol") or "http",
                        )
                        preserved_binding = dict(binding)
                target = InstanceVisibilityPolicy(
                    private=target_private,
                    httpShareScopes=target_http_share,
                    public=target_public,
                    **({"lanNetworks": list(lan_networks)} if lan_networks is not None else {}),
                )
                existing_public = state.get("public_mode") is not None
                # 整组私网预设视为撤销现有公网；preview 会列出 removed 并要求确认。
                preview = preview_instance_policy(
                    reg,
                    instance_id,
                    target,
                    config=config,
                    public_binding=preserved_binding,
                    gateway=gateway,
                    alias=alias,
                    expected_revision=expected_revision,
                )
                if preview_only:
                    payload = {"ok": True, "preview": preview}
                    text = f"私网预览：private={target_private}\n" + _visibility_preview_text(
                        preview, label="可见范围"
                    )
                    _print_payload(payload, json_output, text)
                    return
                if not preview_digest:
                    raise LwaError(
                        "缺少预览确认摘要；请先用 --preview 获取 --preview-digest 后再执行",
                        code="missing_confirmation",
                    )
                result = apply_policy_change(
                    reg,
                    instance_id,
                    target,
                    gateway=gateway,
                    preview_digest=preview_digest,
                    confirmed=confirm,
                    public_binding=preserved_binding,
                    operation_id=operation_id,
                    config=config,
                    alias=alias,
                    expected_revision=expected_revision,
                )
                result["public"] = target_public is not None
                if existing_public and target_public is None:
                    result["removedPublic"] = True
        finally:
            reg.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    payload = {"ok": True, **result}
    text = (
        f"实例 {instance_id} 可见范围已更新\n"
        f"操作：{result.get('operation_id')}\n"
        f"策略修订：{result.get('policy_revision')}\n"
        f"核实：{'已核实' if result.get('verified') else '未核实'}"
    )
    if result.get("mode"):
        text += f"\n接入方式：{result['mode']} {result.get('listen_host')}:{result.get('listen_port')}"
    if result.get("warning"):
        text += f"\n提示：{result['warning']}"
    _print_payload(payload, json_output, text)


@app.command("complete-review")
def access_complete_review(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    reviewed_by: str = typer.Option(..., "--reviewed-by", help="复核人（必填，写入审计操作）"),
    note: str = typer.Option("", "--note", help="复核说明"),
    source_identity: str | None = typer.Option(
        None, "--source-identity", help="可选：复核时补充核实到的来源身份摘要"
    ),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """完成 review_required 实例的人工复核，解除公网发布阻断。"""
    from local_webpage_access.visibility_service import complete_instance_review

    try:
        ws, config, reg = open_workspace_registry()
        try:
            result = complete_instance_review(
                reg,
                instance_id,
                reviewed_by=reviewed_by,
                note=note,
                source_identity=source_identity,
            )
        finally:
            reg.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    payload = {"ok": True, **result}
    text = (
        f"实例 {instance_id} 复核完成\n"
        f"复核人：{result.get('reviewed_by')}\n"
        f"操作阶段：{result.get('operation_stage')}\n"
        f"已收口操作：{', '.join(result.get('operation_ids') or []) or '无'}"
    )
    _print_payload(payload, json_output, text)


@app.command("revoke")
def access_revoke(
    instance_id: str = typer.Argument(..., help="实例 ID"),
    preview_only: bool = typer.Option(False, "--preview", help="只预览撤回影响"),
    preview_digest: str | None = typer.Option(None, "--preview-digest", help="预览确认摘要"),
    confirm: bool = typer.Option(False, "--confirm", help="确认撤回公网授权"),
    operation_id: str | None = typer.Option(None, "--operation-id", help="幂等操作 ID"),
    expected_revision: int | None = typer.Option(
        None, "--expected-revision", min=1, help="预期实例策略修订，防止并发撤回"
    ),
    alias: str | None = typer.Option(None, "--alias", help="已持久化的实例路径别名"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """只撤回实例公网授权，保留 LAN/Tailscale 私网与其他实例。"""
    from local_webpage_access.visibility_publish import (
        preview_revoke_public,
        revoke_public_instance,
    )

    try:
        if preview_only:
            ws, config, reg = open_workspace_registry_readonly()
        else:
            ws, config, reg = open_workspace_registry()
        try:
            gateway = _visibility_gateway(ws, config)
            if preview_only:
                preview = preview_revoke_public(
                    reg,
                    instance_id,
                    config=config,
                    gateway=gateway,
                    expected_revision=expected_revision,
                    alias=alias,
                )
                payload = {"ok": True, "preview": preview}
                text = (
                    f"撤回预览：实例 {instance_id}\n"
                    f"需要确认：{preview.get('requires_confirmation')}\n"
                    f"确认摘要：{preview.get('confirmation_digest')}"
                )
                _print_payload(payload, json_output, text)
                return
            if not preview_digest:
                raise LwaError(
                    "缺少预览确认摘要；请先用 --preview 获取 --preview-digest 后再执行",
                    code="missing_confirmation",
                )
            result = revoke_public_instance(
                reg,
                instance_id,
                preview_digest=preview_digest,
                confirmed=confirm,
                gateway=gateway,
                config=config,
                operation_id=operation_id,
                expected_revision=expected_revision,
                alias=alias,
            )
        finally:
            reg.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    payload = {"ok": True, **result}
    text = (
        f"实例 {instance_id} 公网授权已撤回\n"
        f"操作：{result.get('operation_id')}\n"
        f"保留私网：{', '.join(result.get('private') or []) or '无'}\n"
        f"{result.get('note') or ''}"
    )
    _print_payload(payload, json_output, text)


@app.command("release-reservation")
def access_release_reservation(
    port: int = typer.Option(0, "--port", help="被保留的端口（仅别名保留可为 0）"),
    address_family: str = typer.Option(
        "ipv4", "--address-family", "--family", help="地址族：ipv4 / ipv6"
    ),
    listen_host: str = typer.Option("", "--listen-host", help="保留记录的监听地址"),
    alias: str | None = typer.Option(None, "--alias", help="被保留的别名（可选）"),
    confirm: bool = typer.Option(
        False, "--confirm", help="确认旧监听/路由已清除并承担释放责任"
    ),
    confirmed_by: str = typer.Option("", "--confirmed-by", help="维护者确认人"),
    reason: str = typer.Option("", "--reason", help="释放原因"),
    active_connections: int | None = typer.Option(
        None, "--active-connections", help="核实时的活动长连接数，必须为 0"
    ),
    backend_clear: bool = typer.Option(
        False, "--backend-clear", help="已核实旧后端入口已清空"
    ),
    external_mapping: str = typer.Option(
        "",
        "--external-mapping",
        help="外部映射核实状态：confirmed_removed / removed / none / cleared",
    ),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """释放已核实清除的端口/别名保留记录（必须提供确认与核实证据）。"""
    from local_webpage_access.visibility_store import release_reservation

    try:
        if not confirm:
            raise LwaError(
                "释放保留资源必须显式传入 --confirm",
                code="missing_confirmation",
            )
        ws, config, registry = open_workspace_registry()
        try:
            evidence: dict[str, object] = {
                "backend_clear": bool(backend_clear),
                "external_mapping": external_mapping,
            }
            if active_connections is not None:
                evidence["active_connections"] = int(active_connections)
            reservation = release_reservation(
                registry,
                port=int(port),
                address_family=address_family,
                listen_host=listen_host,
                alias=alias,
                verified_clear=True,
                confirmed_by=confirmed_by,
                release_reason=reason,
                release_evidence=evidence,
                workspace=ws,
                config=config,
                gateway=_visibility_gateway(ws, config),
            )
        finally:
            registry.close()
    except (LwaError, ValueError, OSError) as exc:
        _emit_cli_error(exc, json_output)
    payload = {"ok": True, "reservation": reservation}
    text = (
        f"已释放保留资源：{reservation.get('listen_host')}:{reservation.get('port')}"
        f" ({reservation.get('address_family')})"
        f"\n确认人：{reservation.get('release_confirmed_by')}"
        f"\n原因：{reservation.get('release_reason')}"
    )
    _print_payload(payload, json_output, text)


@app.command("release-orphan-port")
def access_release_orphan_port(
    port: int = typer.Option(..., "--port", help="残留专口端口"),
    confirm: bool = typer.Option(False, "--confirm", help="确认清理已删除实例的残留专口映射"),
    confirmed_by: str = typer.Option("", "--confirmed-by", help="维护者确认人"),
    reason: str = typer.Option("", "--reason", help="清理原因"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """清理已删除实例残留的私网专口映射（监听未关闭时拒绝）。"""
    from local_webpage_access.visibility_routes import (
        RouteConflictError,
        release_orphan_private_gateway_ports,
    )

    try:
        if not confirm:
            raise LwaError("清理残留专口映射必须显式传入 --confirm", code="missing_confirmation")
        ws, _config, registry = open_workspace_registry()
        try:
            released = release_orphan_private_gateway_ports(
                registry,
                port=int(port),
                confirmed_by=confirmed_by,
                release_reason=reason,
            )
        finally:
            registry.close()
    except (LwaError, RouteConflictError, ValueError, OSError) as exc:
        _emit_cli_error(exc, json_output)
    text = "\n".join(
        f"已清理残留专口映射：{item['listen_host']}:{item['port']}（原实例 {item['instance_id']}）"
        for item in released
    )
    _print_payload({"ok": True, "released": released}, json_output, text)


@app.command("recover-blocked")
def access_recover_blocked(
    confirm: bool = typer.Option(
        False, "--confirm", help="确认已人工核对当前运行网关配置并执行受保护恢复"
    ),
    confirmed_by: str = typer.Option("", "--confirmed-by", help="维护者确认人"),
    reason: str = typer.Option("", "--reason", help="恢复原因"),
    json_output: bool = typer.Option(False, "--json", help="输出脱敏 JSON"),
) -> None:
    """block_reuse 阻断的受保护恢复：只重放当前仍授权且上次已应用的路由交集。"""
    try:
        if not confirm:
            raise LwaError(
                "受保护恢复必须显式传入 --confirm",
                code="missing_confirmation",
            )
        ws, config, registry = open_workspace_registry()
        try:
            gateway = _visibility_gateway(ws, config)
            result = gateway.recover_blocked_routes(
                confirmed_by=confirmed_by, reason=reason
            )
        finally:
            registry.close()
    except (LwaError, ValueError) as exc:
        _emit_cli_error(exc, json_output)
    payload = {"ok": True, **result}
    text = (
        "路由网关已执行受保护恢复并核实\n"
        f"恢复清单摘要：{result.get('planDigest')}\n"
        f"确认人：{result.get('confirmedBy') or confirmed_by}\n"
        f"原因：{result.get('reason') or reason}"
    )
    _print_payload(payload, json_output, text)
