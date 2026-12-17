"""W08：可见范围只读状态快照与按需诊断。

只对照配置、registry 授权、路由清单/应用状态以及可选的运行配置/监听核实结果，
不修改授权、不触发重载、不探测上层代理，也不把本机 200 推断为公网可达。
"""

from __future__ import annotations

from typing import Any, Callable

from local_webpage_access.config import load_config
from local_webpage_access.visibility_apply import (
    read_apply_state,
    runtime_config_matches,
)
from local_webpage_access.visibility_manager import (
    ca_trust_guide,
    management_tls_requirements,
)
from local_webpage_access.visibility_publish import outlet_status
from local_webpage_access.visibility_routes import (
    RouteEntry,
    load_route_manifest,
)
from local_webpage_access.visibility_runtime import gateway_runtime_status, uses_visibility_model
from local_webpage_access.visibility_store import (
    active_reservations,
    get_instance_state,
    list_grants,
    list_operations,
)

STATUS_LABELS = {
    "effective": "已生效",
    "saved_not_effective": "已保存但未生效",
    "unknown": "状态未知",
    "retracted_pending": "撤回未完成",
    "not_published": "未公开/仅本机或私网",
}


def _route_matches_grant(route: RouteEntry, grant: dict[str, Any], identity: str) -> bool:
    if route.instance_identity != identity:
        return False
    if route.scope != "public" or grant.get("scope") != "public":
        return False
    return (
        route.access_mode == grant.get("public_mode")
        and route.listen_host == (grant.get("listen_host") or "")
        and int(route.listen_port or 0) == int(grant.get("listen_port") or 0)
        and route.protocol == (grant.get("protocol") or "http")
    )


def _recommended_urls(entry: dict[str, Any]) -> list[dict[str, Any]]:
    urls: list[dict[str, Any]] = []
    loop = entry.get("loopbackUrl")
    if loop:
        urls.append({"kind": "loopback", "url": loop, "authorized": True, "internet": False})
    for route in entry.get("routes", []):
        if route.get("scope") == "private":
            host = str(route.get("listenHost") or "")
            port = route.get("listenPort")
            mode = str(route.get("accessMode") or "")
            if not host or not port or mode not in ("lan", "tailscale"):
                continue
            scheme = "https" if str(route.get("protocol") or "http") == "https" else "http"
            host_text = f"[{host}]" if ":" in host else host
            aliases = [str(a) for a in (route.get("aliases") or []) if a]
            suffix = f"/{aliases[0]}/" if aliases else "/"
            note = (
                f"仅别名路径 /{aliases[0]}/ 可用，根路径 / 返回 404"
                if aliases
                else "私网专用入口"
            )
            urls.append(
                {
                    "kind": f"private-{mode}",
                    "url": f"{scheme}://{host_text}:{port}{suffix}",
                    "authorized": True,
                    "internet": False,
                    "note": note,
                }
            )
            continue
        if route.get("scope") == "public":
            host = route.get("listenHost") or ""
            port = route.get("listenPort")
            if not host or not port:
                continue
            if route.get("accessMode") == "loopback":
                host_text = f"[{host}]" if ":" in host else host
                urls.append(
                    {
                        "kind": "public-loopback",
                        "url": f"http://{host_text}:{port}",
                        "authorized": True,
                        "internet": False,
                        "note": "仅回环回源地址，供运维代理/隧道使用；不是互联网链接",
                    }
                )
            else:
                host_text = f"[{host}]" if ":" in host else host
                urls.append(
                    {
                        "kind": "public-direct",
                        "url": f"http://{host_text}:{port}",
                        "authorized": True,
                        "internet": False,
                        "note": "直接监听地址；不保证外部网络可达，实际协议 http",
                    }
                )
    return urls


def instance_visibility_snapshot(
    registry: Any,
    instance_id: str,
    *,
    manifest_plan: Any = None,
    apply_state: dict[str, Any] | None = None,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    config: Any = None,
    workspace: Any = None,
    host_port: int | None = None,
) -> dict[str, Any]:
    """构造单实例只读快照，区分已生效/未生效/未知/撤回未完成。"""
    state = get_instance_state(registry, instance_id)
    loopback_url = f"http://127.0.0.1:{int(host_port)}/" if host_port else None
    if state is None or state.get("state") != "active":
        return {
            "instanceId": instance_id,
            "managed": False,
            "status": "unknown",
            "statusLabel": STATUS_LABELS["unknown"],
            "reason": "实例没有新模型可见范围身份或已删除（旧工作区按旧模型处理）",
            "loopbackUrl": loopback_url,
            "routes": [],
            "recommendedUrls": _recommended_urls({"loopbackUrl": loopback_url, "routes": []}),
            "authorized": None,
            "possiblyPublic": False,
        }
    identity = state["identity"]
    grants = [
        g
        for g in list_grants(registry, instance_id=instance_id)
        if g.get("instance_identity") == identity
        and g.get("status") in ("pending", "active", "revoking")
    ]
    public_grant = next((g for g in grants if g["scope"] == "public"), None)
    private_scopes = sorted(g["scope"] for g in grants if g["scope"] in ("lan", "tailscale"))
    routes = []
    if manifest_plan is not None:
        for route in manifest_plan.routes:
            if route.instance_identity != identity:
                continue
            routes.append(
                {
                    "entryId": route.entry_id,
                    "scope": route.scope,
                    "accessMode": route.access_mode,
                    "addressFamily": route.address_family,
                    "listenHost": route.listen_host,
                    "listenPort": route.listen_port,
                    "protocol": route.protocol,
                    "upstreamPort": route.upstream_port,
                    "aliases": list(route.aliases),
                    "policyRevision": route.policy_revision,
                    "routeVersion": route.route_version,
                }
            )
    public_routes = [r for r in routes if r["scope"] == "public"]
    matching_route = (
        public_grant is not None
        and manifest_plan is not None
        and any(_route_matches_grant(r, public_grant, identity) for r in manifest_plan.routes)
    )
    unauthorized_routes = []
    if manifest_plan is not None:
        for route in manifest_plan.routes:
            if route.instance_identity != identity or route.scope != "public":
                continue
            if public_grant is None:
                unauthorized_routes.append(route)
            elif not _route_matches_grant(route, public_grant, identity):
                unauthorized_routes.append(route)
    runtime_status = "not_probed"
    runtime_reason = ""
    runtime_verified = False
    if runtime_loader is not None and manifest_plan is not None:
        try:
            actual = runtime_loader()
            runtime_verified, runtime_reason = runtime_config_matches(actual, manifest_plan)
            runtime_status = "matched" if runtime_verified else "mismatch"
        except Exception as exc:  # noqa: BLE001
            runtime_status = "unknown"
            runtime_reason = f"读取运行配置失败：{exc}"
    listener_status = "unknown"
    listener_missing: list[str] = []
    if listener_checker is not None and manifest_plan is not None:
        try:
            result = listener_checker(manifest_plan)
            if isinstance(result, list):
                listener_missing = [str(item) for item in result]
                listener_status = "missing" if listener_missing else "ok"
            elif result is True:
                listener_status = "ok"
            elif result is False:
                listener_status = "missing"
            else:
                listener_status = "unknown"
        except Exception:  # noqa: BLE001
            listener_status = "unknown"

    reservations = [
        r
        for r in active_reservations(registry)
        if r.get("instance_id") == instance_id or r.get("instance_identity") == identity
    ]
    unfinished = [
        op
        for op in list_operations(registry, instance_id=instance_id)
        if op.get("status") in ("pending", "running")
        and (
            not op.get("instance_identity")
            or op.get("instance_identity") == identity
        )
    ]
    apply_status = (apply_state or {}).get("status") if apply_state else None
    apply_error = (apply_state or {}).get("error") if apply_state else None

    possibly_public = False
    if public_grant is None:
        if unauthorized_routes or state.get("state") == "retracted_pending" or unfinished:
            status = "retracted_pending"
            reason = "撤回记录尚未核实完成，或路由清单仍残留旧公开入口"
            possibly_public = bool(unauthorized_routes)
        else:
            status = "not_published"
            reason = "未授权公网入口（本机回环与已授权私网除外）"
    else:
        if apply_status == "unknown":
            status = "unknown"
            reason = "上次网关应用/回滚结果未知，阻止复用"
            possibly_public = True
        elif apply_status in ("failed", "rolled_back"):
            # 可能仍有旧路由/配置与最新授权不一致；以运行核实为准。
            if runtime_verified and listener_status == "ok":
                status = "saved_not_effective" if not matching_route else "effective"
                reason = "最近一次应用失败或回滚，实际运行配置已核实"
            else:
                status = "saved_not_effective"
                reason = f"策略保存但网关应用失败/回滚：{apply_error or apply_status}"
                possibly_public = bool(public_routes)
        elif not matching_route:
            status = "saved_not_effective"
            reason = "授权已保存但路由清单尚无对应公网路由"
            possibly_public = bool(public_routes)
        elif runtime_loader is not None and not runtime_verified:
            status = "saved_not_effective"
            reason = f"运行配置与清单不匹配：{runtime_reason}"
            possibly_public = True
        elif listener_checker is not None and listener_status == "missing":
            status = "saved_not_effective"
            reason = "专用监听核实缺失：" + ", ".join(listener_missing)
            possibly_public = True
        elif runtime_loader is not None and listener_checker is not None:
            status = "effective"
            reason = "授权、路由清单、运行配置与实际监听均已核实"
        else:
            status = "unknown"
            reason = "已保存授权；缺少运行配置/实际监听核实，不能仅凭本机响应确认生效"
    result = {
        "instanceId": instance_id,
        "managed": True,
        "instanceIdentity": identity,
        "policyRevision": int(state["policy_revision"]),
        "routeVersion": int(state["route_version"]),
        "operationStage": state.get("operation_stage"),
        "authorized": {
            "private": private_scopes,
            "public": (
                {
                    "mode": public_grant.get("public_mode"),
                    "protocol": public_grant.get("protocol"),
                    "addressFamily": public_grant.get("address_family"),
                    "listenHost": public_grant.get("listen_host"),
                    "listenPort": public_grant.get("listen_port"),
                }
                if public_grant is not None
                else None
            ),
        },
        "status": status,
        "statusLabel": STATUS_LABELS[status],
        "reason": reason,
        "runtimeConfig": {
            "status": runtime_status,
            "verified": runtime_verified,
            "detail": runtime_reason,
        },
        "listeners": {
            "status": listener_status,
            "missing": listener_missing,
        },
        "applyStatus": apply_status,
        "applyError": apply_error,
        "routes": routes,
        "loopbackUrl": loopback_url,
        "reservations": [
            {
                "kind": "alias" if r.get("alias") else "port",
                "port": r.get("port"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for r in reservations
        ],
        "unfinishedOperations": [op.get("operation_id") for op in unfinished],
        "possiblyPublic": possibly_public,
        "recommendedUrls": _recommended_urls(
            {
                "loopbackUrl": loopback_url,
                "routes": (
                    routes
                    if status == "effective"
                    else (
                        [
                            route
                            for route in routes
                            if route.get("scope") == "private"
                            and route.get("accessMode") in ("lan", "tailscale")
                        ]
                        if status in ("not_published", "saved_not_effective")
                        and not possibly_public
                        else []
                    )
                ),
            }
        ),
        "addressWarnings": (
            ["旧公网地址已撤回或未核实，不推荐作为链接"]
            if public_grant is None and possibly_public
            else []
        ),
    }
    return result


def collect_visibility_snapshot(
    workspace: Any,
    config: Any = None,
    registry: Any = None,
    *,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    host_ports: dict[str, int] | None = None,
) -> dict[str, Any]:
    """只读工作区状态快照；供 CLI 文本/JSON、诊断与管理页共用。"""
    cfg = config or load_config(workspace)
    new_model = uses_visibility_model(cfg)
    model = "visibility-v1" if new_model else "legacy"
    gateway = gateway_runtime_status(cfg)
    apply_state = read_apply_state(workspace)
    plan = load_route_manifest(workspace) if new_model else None
    notes: list[str] = []
    if not new_model:
        notes.append("旧工作区未启用可见范围新模型；不自动迁移、不将 0.0.0.0 转为 public")
    gateway_ok = True
    if runtime_loader is not None and plan is not None:
        try:
            ok, detail = runtime_config_matches(runtime_loader(), plan)
            gateway_ok = ok
            if not ok:
                notes.append(f"运行配置与路由清单不一致：{detail}")
        except Exception as exc:  # noqa: BLE001
            gateway_ok = False
            notes.append(f"无法核实运行配置：{exc}")
    elif plan is not None:
        notes.append("未提供运行配置核实器：路由生效状态标记为未知")
    outlet = None
    if new_model:
        outlet = {
            "enabled": bool(cfg.visibility.outlet.enabled),
            "dependencies": [],
            "publicListening": False,
        }
        if registry is not None:
            outlet = outlet_status(registry, cfg)
    instances: dict[str, Any] = {}
    ports = dict(host_ports or {})
    if registry is not None and hasattr(registry, "list_instances"):
        for row in registry.list_instances():
            iid = str(row.get("id") or "")
            if not iid:
                continue
            if new_model:
                instances[iid] = instance_visibility_snapshot(
                    registry,
                    iid,
                    manifest_plan=plan,
                    apply_state=apply_state,
                    runtime_loader=runtime_loader,
                    listener_checker=listener_checker,
                    config=cfg,
                    workspace=workspace,
                    host_port=ports.get(iid),
                )
            else:
                instances[iid] = {
                    "instanceId": iid,
                    "managed": False,
                    "status": "not_published",
                    "statusLabel": "旧模型",
                    "reason": "旧工作区沿用既有访问配置",
                    "possiblyPublic": False,
                }
    recent_ops = []
    if registry is not None and hasattr(registry, "list_operations"):
        try:
            for op in list_operations(registry, limit=10):
                recent_ops.append(
                    {
                        "operationId": op.get("operation_id"),
                        "instanceId": op.get("instance_id"),
                        "kind": op.get("kind"),
                        "status": op.get("status"),
                        "stage": op.get("stage"),
                        "error": op.get("error"),
                        "updatedAt": op.get("updated_at"),
                    }
                )
        except Exception:  # noqa: BLE001
            pass
    snapshot = {
        "model": model,
        "readOnly": True,
        "gateway": gateway.to_dict(),
        "management": (
            cfg.visibility.management.model_dump(mode="json") if new_model else None
        ),
        "applicationDefault": (
            cfg.visibility.applicationDefault.model_dump(mode="json") if new_model else None
        ),
        "outlet": outlet,
        "routePlan": {
            "present": plan is not None,
            "digest": plan.digest() if plan is not None else None,
            "policyRevision": getattr(plan, "policy_revision", None),
            "routeCount": len(plan.routes) if plan is not None else 0,
        },
        "runtime": {
            "status": "matched" if gateway_ok and plan is not None else ("unknown" if plan else "not_configured"),
        },
        "applyState": {
            "status": apply_state.get("status") if apply_state else None,
            "stage": apply_state.get("stage") if apply_state else None,
            "error": apply_state.get("error") if apply_state else None,
            "appliedDigest": apply_state.get("applied_digest") if apply_state else None,
            "blockReuse": bool(apply_state.get("block_reuse")) if apply_state else False,
        },
        "instances": instances,
        "reservations": [
            {
                "port": r.get("port"),
                "listenHost": r.get("listen_host"),
                "alias": r.get("alias") or None,
                "instanceId": r.get("instance_id"),
                "purpose": r.get("purpose"),
                "state": r.get("state"),
            }
            for r in (active_reservations(registry) if registry is not None else [])
        ],
        "recentOperations": recent_ops,
        "notes": notes,
    }
    return snapshot


def format_visibility_snapshot_text(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append(f"可见范围模型：{snapshot['model']}")
    gw = snapshot.get("gateway") or {}
    lines.append(f"网关：期望 {gw.get('expectedGateway')} / 实际 {gw.get('actualGateway')}")
    if gw.get("restricted"):
        lines.append("受限原因：" + "；".join(gw.get("reasons") or gw.get("restrictions") or []))
        for step in gw.get("steps") or []:
            lines.append(f"  补装/切换：{step}")
    outlet = snapshot.get("outlet")
    if outlet is not None:
        deps = ", ".join(d["instance_id"] for d in outlet.get("dependencies") or []) or "无"
        lines.append(
            f"公网出口：{'已激活' if outlet.get('enabled') else '未激活'}（公开实例：{deps}）"
        )
    for note in snapshot.get("notes") or []:
        lines.append(f"提示：{note}")
    for iid, entry in (snapshot.get("instances") or {}).items():
        lines.append(f"\n实例 {iid}：[{entry.get('statusLabel') or entry.get('status')}]")
        lines.append(f"  原因：{entry.get('reason')}")
        auth = entry.get("authorized") or {}
        if auth:
            public = auth.get("public")
            lines.append(
                f"  授权：私网={','.join(auth.get('private') or []) or '无'} "
                f"公网={public['mode'] + '@' + str(public.get('listenHost')) + ':' + str(public.get('listenPort')) if public else '无'}"
            )
        if entry.get("possiblyPublic"):
            lines.append("  风险：公网入口可能仍未清理，请核实运行网关配置")
        for warning in entry.get("addressWarnings") or []:
            lines.append(f"  地址提示：{warning}")
        for url in entry.get("recommendedUrls") or []:
            lines.append(f"  可用地址（{url['kind']}）：{url['url']}")
    return "\n".join(lines)


def visibility_doctor_checks(
    workspace: Any,
    config: Any = None,
    registry: Any = None,
    *,
    runtime_loader: Callable[[], Any] | None = None,
    listener_checker: Callable[[Any], Any] | None = None,
    docker_checker: Callable[[], Any] | None = None,
    wsl_checker: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """按方式只诊断 LWA 自身资源；缺工具/权限/超时显示 unknown。"""
    cfg = config or load_config(workspace)
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str, hint: str | None = None) -> None:
        item = {"name": name, "status": status, "detail": detail}
        if hint:
            item["hint"] = hint
        checks.append(item)

    if not uses_visibility_model(cfg):
        add("visibility_model", "unknown", "旧工作区未启用可见范围新模型")
    else:
        add("visibility_model", "ok", "新模型 visibility v1")
    gw = gateway_runtime_status(cfg)
    add(
        "gateway",
        "ok" if not gw.restricted else "warn",
        f"expected={gw.expected_gateway} actual={gw.actual_gateway}",
        "；".join(gw.steps) if gw.steps else None,
    )
    if uses_visibility_model(cfg):
        tls_req = management_tls_requirements(workspace, cfg)
        if tls_req["requiresHttps"] and not tls_req["ready"]:
            add("management_tls", "fail", "；".join(tls_req["reasons"]), "运行 `lwa ca export` 并按指引信任根证书")
        else:
            add("management_tls", "ok" if tls_req["ready"] else "info", f"tls={tls_req['tlsMode']} port={tls_req['port']}")
        guide = ca_trust_guide(workspace)
        if guide["present"]:
            add("ca_root", "ok", f"指纹 {guide['fingerprint']}")
        else:
            add("ca_root", "unknown", "内部 CA 根证书尚未生成", guide["exportCommand"])
    plan = load_route_manifest(workspace)
    apply_state = read_apply_state(workspace)
    if apply_state:
        status = apply_state.get("status")
        check_status = {"verified": "ok", "rolled_back": "warn", "unknown": "fail"}.get(str(status), "warn")
        add("route_apply", check_status, f"status={status} stage={apply_state.get('stage')} error={apply_state.get('error')}")
    else:
        add("route_apply", "unknown", "尚无路由应用记录")
    if plan is not None:
        if runtime_loader is not None:
            try:
                ok, detail = runtime_config_matches(runtime_loader(), plan)
                add("runtime_config", "ok" if ok else "fail", "运行配置匹配" if ok else detail)
            except Exception as exc:  # noqa: BLE001
                add("runtime_config", "unknown", f"无法读取运行配置：{exc}")
        else:
            add("runtime_config", "unknown", "未提供运行配置核实器（不据此判定失败）")
        if listener_checker is not None:
            try:
                result = listener_checker(plan)
                if isinstance(result, list) and result:
                    add("listeners", "fail", "缺少监听：" + ", ".join(map(str, result)))
                else:
                    add("listeners", "ok", "实际监听已核实")
            except Exception as exc:  # noqa: BLE001
                add("listeners", "unknown", f"监听核实失败：{exc}")
        else:
            add("listeners", "unknown", "未提供监听核实器（权限/工具限制时保持未知）")
    else:
        add("route_plan", "unknown", "尚未生成路由清单")
    if registry is not None:
        try:
            unfinished = list_operations(registry, limit=20)
            pending = [op for op in unfinished if op.get("status") in ("pending", "running")]
            add(
                "unfinished_operations",
                "warn" if pending else "ok",
                f"{len(pending)} 个未完成/运行中操作",
            )
        except Exception as exc:  # noqa: BLE001
            add("unfinished_operations", "unknown", f"无法读取操作日志：{exc}")
        try:
            reservations = active_reservations(registry)
            add("reservations", "warn" if reservations else "ok", f"{len(reservations)} 条资源保留")
        except Exception as exc:  # noqa: BLE001
            add("reservations", "unknown", f"无法读取保留记录：{exc}")
    if docker_checker is not None:
        try:
            result = docker_checker()
            add("docker_publish", "ok" if result is True else "unknown", str(result))
        except Exception as exc:  # noqa: BLE001
            add("docker_publish", "unknown", f"Docker 检查不可用：{exc}")
    if wsl_checker is not None:
        try:
            result = wsl_checker()
            add("wsl_publish", "unknown", str(result))
        except Exception as exc:  # noqa: BLE001
            add("wsl_publish", "unknown", f"WSL 检查不可用：{exc}")
    add(
        "external_reachability",
        "unknown",
        "LWA 不探测上层代理/外部网络，不能从本机 200 推断公网可达或撤回成功",
        "外部不可达时请按网络路径排查 NAT/防火墙/路由/代理回源；本诊断不修改系统网络",
    )
    if any(item["status"] == "fail" for item in checks):
        overall = "fail"
    elif any(item["status"] == "warn" for item in checks):
        overall = "warn"
    elif all(item["status"] in ("ok", "info") for item in checks):
        overall = "ok"
    else:
        overall = "unknown"
    return {
        "readOnly": True,
        "overall": overall,
        "checks": checks,
        "notes": ["按需诊断只检查 LWA 自身网关/监听/证书/路由；不扫描上层代理，不改系统网络"],
    }


__all__ = [
    "collect_visibility_snapshot",
    "format_visibility_snapshot_text",
    "instance_visibility_snapshot",
    "visibility_doctor_checks",
]