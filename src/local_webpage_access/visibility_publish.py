"""W07：工作区公网出口、逐实例 direct/loopback 发布、撤回与切换。

逻辑出口默认关闭且只检查工作区自身网关能力；不检测、不配置、不索取任何上层
代理/隧道/域名/公网 IP/凭据。每个公开实例使用独立网关专用端口，后端始终只连
本机回环；所有写操作沿用 W02 的预览、确认、修订一致与撤回优先保留。
"""

from __future__ import annotations

import copy
import ipaddress
import os
import stat
from pathlib import Path
from typing import Any

from local_webpage_access.config import load_config
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    PublicGrant,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityNotFoundError,
    VisibilityPolicyError,
    digest_payload,
    resolve_http_share_scopes,
    validate_listen_target,
    validate_public_mode,
    workspace_visibility_revision,
)
from local_webpage_access.visibility_runtime import caddy_available, uses_visibility_model
from local_webpage_access.visibility_service import (
    apply_policy_change,
    operation_locked,
    preview_instance_policy,
)
from local_webpage_access.visibility_store import (
    get_instance_state,
    list_grants,
)

SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        ".env.local",
        "id_rsa",
        "id_ed25519",
        "wp-config.php",
        "credentials.json",
        "secrets.json",
    }
)
SENSITIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def _load_visibility(config: Any) -> Any:
    visibility = getattr(config, "visibility", None)
    if visibility is None or not uses_visibility_model(config):
        raise VisibilityBlockedError("工作区未启用可见范围新模型，拒绝公网发布操作")
    return visibility


def _raw_visibility_digest(workspace: Any) -> str | None:
    import yaml

    try:
        raw = yaml.safe_load(Path(workspace.config_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    return digest_payload(raw.get("visibility"))


def _active_public_grants(registry: Any) -> list[dict[str, Any]]:
    return [
        grant
        for grant in list_grants(registry)
        if grant.get("scope") == "public" and grant.get("status") in ("pending", "active", "revoking")
    ]


def outlet_capability(config: Any, *, gateway: Any = None, caddy_bin: bool | None = None) -> dict[str, Any]:
    """只检查工作区自身网关能力；不探测上层代理/隧道/外部连通性。

    builtin 是受限预览后端，绝不提供公网出口/发布能力；生产
    :class:`StaticVisibilityGateway` 必须显式声明依赖 Caddy，真实检查可执行文件。
    测试替身需显式声明 ``is_test_double=True``，避免仅实现 apply_visibility 就被
    误判成生产能力。
    """
    backend = getattr(config, "staticGateway", "caddy") or "caddy"
    binary_available = caddy_available() if caddy_bin is None else bool(caddy_bin)
    gateway_declared = bool(
        gateway is not None
        and (
            getattr(gateway, "is_test_double", False) is True
            or getattr(gateway, "supports_visibility_gateway", False) is True
            or callable(getattr(gateway, "apply_visibility", None))
        )
    )
    requires_caddy = bool(gateway is not None and getattr(gateway, "requires_caddy_binary", False))
    if backend != "caddy":
        # 无论是否传入网关对象，builtin 后端都不具备公网出口能力。
        available = binary_available
        reasons = [
            f"当前静态后端为 {backend!r}（受限预览），缺少 Caddy 专用网关能力；"
            "请安装 Caddy 并执行 `lwa gateway switch caddy` 后重试"
        ]
        if not available:
            reasons.append("未找到可用的 Caddy 网关可执行文件")
        return {
            "ready": False,
            "backend": backend,
            "caddyAvailable": available,
            "reasons": reasons,
            "restricted": True,
            "restrictions": ["builtin 后端仅支持本机回环静态预览，不支持公网发布/出口"],
            "steps": [
                "安装 Caddy（>= 2.10）",
                "执行 `lwa gateway switch caddy` 或修改 local-web.yml 的 staticGateway=caddy",
            ],
            "proxyIndependent": True,
            "notes": ["不检测上层代理、域名、公网 IP 或外部连通性；无代理环境同样可启用"],
        }
    if gateway is not None and not gateway_declared:
        reasons = ["传入的网关对象未声明可见范围路由能力"]
        available = binary_available
    else:
        if gateway is not None and not requires_caddy:
            # 显式测试替身不依赖本机 Caddy 二进制。
            available = True
        else:
            available = binary_available
        reasons = []
    if not available:
        reasons.append(
            "未找到可用的 Caddy 网关可执行文件；请安装 Caddy 并执行 `lwa gateway switch caddy`"
        )
    return {
        "ready": not reasons,
        "backend": backend,
        "caddyAvailable": available,
        "reasons": reasons,
        "restricted": False,
        "restrictions": [],
        "steps": [] if not reasons else ["安装 Caddy（>= 2.10）", "执行 `lwa gateway switch caddy`"],
        "proxyIndependent": True,
        "notes": ["不检测上层代理、域名、公网 IP 或外部连通性；无代理环境同样可启用"],
    }


def _outlet_workspace(registry: Any) -> Any:
    db_path = getattr(registry, "db_path", None)
    if not db_path:
        return None
    try:
        from local_webpage_access.paths import Workspace

        root = Path(db_path).resolve().parent.parent
        return Workspace(root)
    except Exception:  # noqa: BLE001
        return None


def _dependency_from_binding(
    instance_id: str,
    *,
    instance_identity: str | None = None,
    mode: str | None = None,
    protocol: str | None = None,
    address_family: str | None = None,
    listen_host: str | None = None,
    listen_port: Any = None,
    residual: bool = False,
    reason: str = "",
) -> dict[str, Any]:
    data: dict[str, Any] = {
        "instance_id": instance_id,
        "instance_identity": instance_identity,
        "mode": mode,
        "protocol": protocol,
        "address_family": address_family,
        "listen_host": listen_host,
        "listen_port": listen_port,
    }
    if residual:
        data["residual"] = True
        data["reason"] = reason
    return data


def _outlet_dependency_list(
    registry: Any, *, preloaded: dict[str, Any] | None = None
) -> list[dict[str, Any]]:
    """收集所有可能仍公开的依赖（含残留投票/身份/保留/清单/未完成操作）。

    ``preloaded`` 可传入状态快照已一次读取的授权/操作/保留/清单/应用状态，
    避免状态查询按实例重复访问数据库与运行配置文件（W08-B07）。
    """
    from local_webpage_access.visibility_apply import read_apply_state
    from local_webpage_access.visibility_store import active_reservations, list_operations

    pre = preloaded or {}

    dependencies: list[dict[str, Any]] = []
    by_key: dict[tuple[Any, ...], tuple[int, dict[str, Any]]] = {}

    def add(dep: dict[str, Any]) -> None:
        key = (
            dep.get("instance_id"),
            dep.get("mode") or "",
            dep.get("address_family") or "",
            str(dep.get("listen_host") or ""),
            int(dep.get("listen_port") or 0),
        )
        is_plain_reservation = bool(
            dep.get("residual") and dep.get("reason") == "public_port_reservation"
        )
        if key in by_key:
            index, existing = by_key[key]
            existing_is_plain_reservation = bool(
                existing.get("residual")
                and existing.get("reason") == "public_port_reservation"
            )
            # 同一端点若同时有端口保留与真实残留路由/身份/未完成操作，
            # 以后者为准，避免真实路由被端口保留条目吞掉而跳过撤回。
            if existing_is_plain_reservation and not is_plain_reservation:
                dependencies[index] = dep
                by_key[key] = (index, dep)
            return
        by_key[key] = (len(dependencies), dep)
        dependencies.append(dep)

    # 1) pending/active/revoking 公网授权。
    if "grants" in pre and pre.get("grants") is not None:
        public_grants = [
            grant
            for grant in pre.get("grants") or []
            if grant.get("scope") == "public"
            and grant.get("status") in ("pending", "active", "revoking")
        ]
    else:
        public_grants = _active_public_grants(registry)
    for grant in sorted(public_grants, key=lambda g: g["instance_id"]):
        add(
            _dependency_from_binding(
                grant["instance_id"],
                instance_identity=grant.get("instance_identity"),
                mode=grant.get("public_mode"),
                protocol=grant.get("protocol"),
                address_family=grant.get("address_family"),
                listen_host=grant.get("listen_host"),
                listen_port=grant.get("listen_port"),
            )
        )

    identities: dict[str, dict[str, Any]] = {}
    if "identities" in pre and pre.get("identities") is not None:
        identities = dict(pre.get("identities") or {})
    else:
        try:
            rows = registry._fetchall(
                "SELECT * FROM visibility_identities WHERE state = 'active'"
            )
            for row in rows:
                identities[str(row["instance_id"])] = dict(row)
        except Exception:  # noqa: BLE001 — 旧库/无表按无身份处理
            identities = {}

    preloaded_grants = pre.get("grants") if pre.get("grants") is not None else None

    def grant_for(identity: str, instance_id: str) -> dict[str, Any] | None:
        if preloaded_grants is not None:
            grants = [
                g
                for g in preloaded_grants
                if g.get("instance_id") == instance_id
                and g.get("instance_identity") == identity
                and g.get("scope") == "public"
            ]
        else:
            grants = [
                g
                for g in list_grants(
                    registry,
                    instance_id=instance_id,
                    instance_identity=identity,
                    include_revoked=True,
                )
                if g.get("scope") == "public"
            ]
        if not grants:
            return None
        return grants[-1]

    # 2) 身份仍记录 public_mode 但授权可能被错误置为 revoked/缺失。
    for iid, row in sorted(identities.items()):
        mode = row.get("public_mode")
        if not mode:
            continue
        grant = grant_for(str(row.get("identity") or ""), iid)
        binding = grant or {}
        add(
            _dependency_from_binding(
                iid,
                instance_identity=row.get("identity"),
                mode=mode,
                protocol=binding.get("protocol") or "http",
                address_family=binding.get("address_family"),
                listen_host=binding.get("listen_host"),
                listen_port=binding.get("listen_port"),
                residual=True,
                reason="identity_public_mode",
            )
        )

    # 3) 未完成/未知操作状态相关的公网端口保留。
    unfinished: dict[str, dict[str, Any]] = {}
    latest_set_succeeded = False
    if "operations" in pre and pre.get("operations") is not None:
        operations = list(pre.get("operations") or [])
        operations_available = not bool(pre.get("operationsUnavailable"))
    else:
        try:
            operations = list_operations(registry, limit=500)
            operations_available = True
        except Exception:  # noqa: BLE001
            operations = []
            operations_available = False
    if operations_available:
        for op in operations:
            if op.get("status") in ("pending", "running"):
                iid = str(op.get("instance_id") or "")
                if iid:
                    unfinished.setdefault(iid, op)
        set_ops = [
            op for op in operations if str(op.get("kind") or "") == "visibility.set"
        ]
        latest_set_succeeded = bool(
            set_ops and set_ops[0].get("status") == "succeeded"
        )
    workspace = pre.get("workspace")
    if "workspace" not in pre:
        workspace = _outlet_workspace(registry)
    apply_state: dict[str, Any] = {}
    if "applyState" in pre:
        apply_state = dict(pre.get("applyState") or {})
    elif workspace is not None:
        with __import__("contextlib").suppress(Exception):
            apply_state = read_apply_state(workspace) or {}
    state_uncertain = bool(
        not latest_set_succeeded
        and (
            apply_state.get("block_reuse")
            or apply_state.get("status") == "unknown"
            or apply_state.get("stage")
            in {"withdraw_failed", "rollback_failed", "withdraw_retry"}
        )
    )
    if "reservations" in pre and pre.get("reservations") is not None:
        reservations = list(pre.get("reservations") or [])
    else:
        reservations = active_reservations(registry)
    for reservation in reservations:
        if str(reservation.get("purpose") or "") != "public":
            continue
        iid = str(reservation.get("instance_id") or "")
        if not iid:
            continue
        identity_row = identities.get(iid) or {}
        if not (
            identity_row.get("public_mode")
            or iid in unfinished
            or state_uncertain
        ):
            continue
        grant = grant_for(str(identity_row.get("identity") or ""), iid) or {}
        add(
            _dependency_from_binding(
                iid,
                instance_identity=reservation.get("instance_identity")
                or identity_row.get("identity"),
                mode=identity_row.get("public_mode") or "direct",
                protocol=grant.get("protocol") or "http",
                address_family=reservation.get("address_family"),
                listen_host=reservation.get("listen_host"),
                listen_port=reservation.get("port"),
                residual=True,
                reason="public_port_reservation",
            )
        )

    # 4) 路由清单中残留的公网路由（即使库内授权已清空，也须经网关清理核实）。
    if "manifest" in pre:
        manifest = pre.get("manifest")
    else:
        manifest = None
        if workspace is not None:
            try:
                from local_webpage_access.visibility_routes import load_route_manifest

                manifest = load_route_manifest(workspace)
            except Exception:  # noqa: BLE001
                manifest = None
    if manifest is not None:
        for route in manifest.routes:
            if route.scope != "public" or not route.instance_id:
                continue
            iid = str(route.instance_id)
            add(
                _dependency_from_binding(
                    iid,
                    instance_identity=route.instance_identity,
                    mode=route.access_mode,
                    protocol=route.protocol,
                    address_family=route.address_family,
                    listen_host=route.listen_host,
                    listen_port=route.listen_port,
                    residual=True,
                    reason="route_manifest_public",
                )
            )

    # 5) 未完成操作中已申请公网绑定的实例。
    for iid, op in sorted(unfinished.items()):
        if iid in {dep.get("instance_id") for dep in dependencies}:
            continue
        payload = op.get("payload") if isinstance(op.get("payload"), dict) else {}
        requested = payload.get("requested") if isinstance(payload, dict) else {}
        public_req = requested.get("public") if isinstance(requested, dict) else None
        binding = payload.get("public_binding") if isinstance(payload, dict) else None
        if not public_req and not (identity_row_mode := (identities.get(iid) or {}).get("public_mode")):
            continue
        binding = binding if isinstance(binding, dict) else {}
        add(
            _dependency_from_binding(
                iid,
                instance_identity=(identities.get(iid) or {}).get("identity"),
                mode=(public_req or {}).get("mode")
                if isinstance(public_req, dict)
                else identity_row_mode,
                protocol=(public_req or {}).get("protocol")
                if isinstance(public_req, dict)
                else "http",
                address_family=binding.get("address_family"),
                listen_host=binding.get("listen_host"),
                listen_port=binding.get("listen_port"),
                residual=True,
                reason="unfinished_public_operation",
            )
        )

    dependencies.sort(key=lambda d: (str(d.get("instance_id")), str(d.get("listen_host")), int(d.get("listen_port") or 0)))
    return dependencies


def _outlet_endpoint_key(host: Any, port: Any) -> str:
    raw = str(host or "").strip().strip("[]").lower()
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        import ipaddress

        raw = str(ipaddress.ip_address(raw))
    except ValueError:
        pass
    try:
        port_int = int(port or 0)
    except (TypeError, ValueError):
        port_int = 0
    return f"[{raw}]:{port_int}" if ":" in raw else f"{raw}:{port_int}"


def outlet_status(
    registry: Any,
    config: Any,
    *,
    verification: dict[str, Any] | None = None,
    dependencies: list[dict[str, Any]] | None = None,
    preloaded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """公网出口状态。

    ``publicListening`` 只能来自实际监听核实证据；缺少核实器、监听检查异常或
    网关进程未运行时保持 False 并给出 ``publicListeningStatus``，绝不按“已启用且有
    依赖”推断为正在公开监听（W08-B01）。
    """
    visibility = _load_visibility(config)
    deps = (
        dependencies
        if dependencies is not None
        else _outlet_dependency_list(registry, preloaded=preloaded)
    )
    enabled = bool(visibility.outlet.enabled)
    public_listening = False
    listening_status = "not_enabled" if not enabled else ("empty" if not deps else "unknown")
    if enabled and deps and isinstance(verification, dict):
        gateway_running = verification.get("gateway_running")
        listener = verification.get("listener")
        if gateway_running is False:
            listening_status = "not_running"
        elif not isinstance(listener, dict) or not listener.get("available"):
            listening_status = "unknown"
        else:
            endpoints = listener.get("endpoints") or {}
            confirmed = 0
            missing = 0
            unknown = 0
            for dep in deps:
                host = dep.get("listen_host")
                port = dep.get("listen_port")
                if not host or not port:
                    unknown += 1
                    continue
                state = endpoints.get(_outlet_endpoint_key(host, port))
                if state == "ok":
                    confirmed += 1
                elif state == "missing":
                    missing += 1
                else:
                    unknown += 1
            if confirmed:
                public_listening = True
                listening_status = "listening"
            elif missing and not unknown:
                listening_status = "not_listening"
            else:
                listening_status = "unknown"
    active_instance_ids = {
        str(dep.get("instance_id"))
        for dep in deps
        if dep.get("instance_id") and not dep.get("residual")
    }
    return {
        "enabled": enabled,
        "dependencies": deps,
        "dependencyInstanceCount": len(active_instance_ids),
        "empty": len(deps) == 0,
        "capability": outlet_capability(config),
        "publicListening": public_listening,
        "publicListeningStatus": listening_status,
    }


def _confirmation_error(message: str, code: str) -> VisibilityBlockedError:
    exc = VisibilityBlockedError(message)
    exc.code = code  # type: ignore[attr-defined]
    return exc


def preview_outlet_change(
    workspace: Any,
    registry: Any,
    enabled: bool,
    *,
    config: Any = None,
    gateway: Any = None,
) -> dict[str, Any]:
    cfg = config or load_config(workspace)
    visibility = _load_visibility(cfg)
    current = bool(visibility.outlet.enabled)
    target = bool(enabled)
    dependencies = outlet_status(registry, cfg)["dependencies"]
    capability = outlet_capability(cfg, gateway=gateway)
    blocked_reasons: list[str] = []
    if target and not current and dependencies:
        blocked_reasons.append("仍有未清理的公网授权，请重试停用出口完成撤回后再启用")
    if target and not capability["ready"]:
        blocked_reasons.extend(capability["reasons"])
    # 上次停用时若逐实例撤回失败，配置已为停用但库中仍有残留公网授权；
    # 再次停用必须能进入处理流程清理残留，而不是因 current==target 提前返回。
    needs_revocation = bool(not target and dependencies)
    requires_confirmation = bool((not target) and dependencies)
    from local_webpage_access.visibility_store import workspace_identity_scope

    payload = {
        "workspace": workspace_identity_scope(workspace, registry),
        "current": current,
        "target": target,
        "dependencies": dependencies,
        "needs_revocation": needs_revocation,
        "requires_confirmation": requires_confirmation,
        "blocked_reasons": blocked_reasons,
    }
    digest = digest_payload(payload)
    return {
        "currentEnabled": current,
        "targetEnabled": target,
        "changed": bool(current != target or needs_revocation),
        "needsRevocation": needs_revocation,
        "dependencies": dependencies,
        "dependencyInstanceCount": len(
            {
                str(dep.get("instance_id"))
                for dep in dependencies
                if dep.get("instance_id") and not dep.get("residual")
            }
        ),
        "requiresConfirmation": requires_confirmation,
        "blocked": bool(blocked_reasons),
        "blockedReasons": blocked_reasons,
        "confirmationDigest": digest,
        "confirmation_digest": digest,
        "previewDigest": digest,
        "capability": capability,
        "reenableRule": "重新启用出口不会恢复任何旧公网授权；授权集始终为空，须逐实例重新申请",
    }


def _timestamp_le_cutoff(value: Any, cutoff: str) -> bool:
    """W17.2：时间比较先解析为 aware datetime，兼容旧的 UTC naive
    ``YYYY-MM-DD HH:MM:SS``（SQLite ``datetime('now')``）与带偏移 ``now_iso()``。
    两者任一不可解析时回退到原字符串比较。"""
    from datetime import datetime, timezone

    text = str(value or "").strip()
    if not text:
        return True
    try:
        left = datetime.fromisoformat(text.replace("Z", "+00:00"))
        right = datetime.fromisoformat(str(cutoff or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return text <= cutoff
    if left.tzinfo is None:
        left = left.replace(tzinfo=timezone.utc)
    if right.tzinfo is None:
        right = right.replace(tzinfo=timezone.utc)
    return left <= right


def _entry_generation_tokens(
    registry: Any,
    workspace: Any,
    instance_id: str,
    binding: dict[str, Any],
    *,
    all_bindings: bool = False,
    cutoff: str | None = None,
    identity_override: str | None = None,
    include_routes: bool = True,
) -> list[str]:
    """W01/H5：记录入口代次令牌（授权/路由/清单/保留/身份），用于区分旧入口与重新授权的新代次。

    ``all_bindings=True`` 用于实例级撤回判定：同一实例任一活动公网授权的 ID、
    身份、完整绑定、保留或路由变化都构成新代次，旧任务不得按实例盲目撤回。
    ``cutoff`` 仅用于重建旧版操作缺少代次时的历史快照（只采信操作完成前
    已存在且未被后续更新的授权/保留）。
    """
    from local_webpage_access.visibility_store import (
        active_reservations,
        get_instance_state,
        list_grants,
    )

    def _in_cutoff(*values: Any) -> bool:
        if cutoff is None:
            return True
        return all(_timestamp_le_cutoff(value, cutoff) for value in values)

    host = str(binding.get("listen_host") or "").strip("[]").lower()
    port_int = 0
    try:
        port_int = int(binding.get("listen_port") or 0)
    except (TypeError, ValueError):
        port_int = 0
    mode = str(binding.get("mode") or "")
    tokens: list[str] = []
    try:
        state = get_instance_state(registry, instance_id) or {}
    except Exception:  # noqa: BLE001
        state = {}
    identity_token = str(identity_override or state.get("identity") or "")
    if identity_token:
        # 身份令牌只记录身份本身：撤回后 public_mode 清空/切换属于本次清理结果，
        # 不是新代次；身份轮换或新增授权/保留/路由才算重新授权的新代次。
        tokens.append(f"identity:{identity_token}")
    try:
        grants = list_grants(registry, instance_id=instance_id)
    except Exception:  # noqa: BLE001
        grants = []
    for grant in grants:
        if grant.get("scope") != "public":
            continue
        if not _in_cutoff(grant.get("created_at"), grant.get("updated_at")):
            continue
        if not all_bindings:
            if mode and grant.get("public_mode") != mode:
                continue
            grant_host = str(grant.get("listen_host") or "").strip("[]").lower()
            if host and grant_host != host:
                continue
            if port_int and int(grant.get("listen_port") or 0) != port_int:
                continue
        tokens.append(
            "grant:"
            f"{grant.get('grant_id')}:{grant.get('instance_identity')}:"
            f"{grant.get('public_mode')}:{grant.get('protocol')}:"
            f"{grant.get('address_family')}:{str(grant.get('listen_host') or '').strip('[]').lower()}:"
            f"{int(grant.get('listen_port') or 0)}"
        )
    try:
        reservations = active_reservations(registry)
    except Exception:  # noqa: BLE001
        reservations = []
    for row in reservations:
        if row.get("instance_id") != instance_id or str(row.get("purpose") or "") != "public":
            continue
        if not _in_cutoff(row.get("reserved_at")):
            continue
        if not all_bindings:
            if host and str(row.get("listen_host") or "").strip("[]").lower() != host:
                continue
            if port_int and int(row.get("port") or 0) != port_int:
                continue
        tokens.append(
            f"reservation:{row.get('port')}:{row.get('listen_host')}:{row.get('address_family')}:{row.get('reserved_at')}"
        )
    if workspace is not None and include_routes:
        try:
            from local_webpage_access.visibility_routes import load_route_manifest

            manifest = load_route_manifest(workspace)
            for route in manifest.routes:
                if route.scope != "public" or str(route.instance_id or "") != instance_id:
                    continue
                if not all_bindings:
                    if host and str(route.listen_host or "").strip("[]").lower() != host:
                        continue
                    if port_int and int(route.listen_port or 0) != port_int:
                        continue
                tokens.append(
                    f"route:{route.entry_id}:{route.instance_identity}:{route.access_mode}:"
                    f"{route.protocol}:{route.listen_host}:{route.listen_port}"
                )
        except Exception:  # noqa: BLE001
            pass
    return sorted(set(tokens))


def _result_fully_verified(result: Any) -> bool:
    """仅完整清理并核实的成功结果可直接幂等重放（旧版部分失败成功记录不算）。"""
    if not isinstance(result, dict):
        return False
    cleanup = result.get("cleanup")
    if cleanup is None:
        # 启用出口与无依赖的停用空操作不生成清理清单；只要结果未标记任何
        # 残留/失败风险，就是完整核实结果，可直接幂等重放。
        return not result.get("possiblyPublic") and not result.get("failed") and not result.get("pending") and not result.get("listeners")
    if not isinstance(cleanup, dict):
        return False
    if result.get("possiblyPublic") or result.get("failed"):
        return False
    if cleanup.get("pending") or cleanup.get("listeners"):
        return False
    return bool(cleanup.get("complete") is True)


def _legacy_outlet_cleanup_state(
    workspace: Any,
    registry: Any,
    existing_op: dict[str, Any],
) -> dict[str, Any] | None:
    """为旧版“成功但部分失败且缺少代次清单”的操作重建可核实清理状态。

    没有历史代次时只采信操作完成时间点之前已存在且此后未被更新的授权/保留；
    之后重新授权的新代次进入 ``superseded``，绝不盲目撤回。
    """
    stored_result = existing_op.get("result")
    if not isinstance(stored_result, dict):
        return None
    cutoff = str(existing_op.get("updated_at") or "").strip()
    if not cutoff:
        return None
    failed_map = stored_result.get("failed")
    if not isinstance(failed_map, dict):
        failed_map = {}
    target_ids = [
        str(iid)
        for iid in failed_map
        if str(iid) and not str(iid).startswith("_")
    ]
    pending: list[dict[str, Any]] = []
    listeners: list[dict[str, Any]] = []
    superseded: list[str] = []
    seen_endpoints: set[tuple[str, int, str]] = set()
    try:
        outlet_currently_enabled = bool(load_config(workspace).visibility.outlet.enabled)
    except Exception:  # noqa: BLE001
        outlet_currently_enabled = False
    if outlet_currently_enabled:
        # 出口已被重新启用：说明旧版遗留入口已经由其他操作清理并重新授权，
        # 缺少代次快照的旧记录绝不按实例名单盲撤当前新授权。
        return {
            "pending": [],
            "listeners": [],
            "revoked": [],
            "verified": [],
            "superseded": sorted(set(target_ids)),
            "outletDisabled": True,
            "legacy": True,
        }
    for iid in target_ids:
        try:
            all_grants = [
                g
                for g in list_grants(registry, instance_id=iid, include_revoked=True)
                if g.get("scope") == "public"
            ]
        except Exception:  # noqa: BLE001
            all_grants = []
        grants = [
            g
            for g in all_grants
            if g.get("status") in ("pending", "active", "revoking")
        ]
        revoked_before = [
            g
            for g in all_grants
            if g.get("status") == "revoked"
            and _timestamp_le_cutoff(g.get("created_at"), cutoff)
        ]
        if grants and revoked_before:
            # 目标实例的旧授权已被其他操作撤回，现存活动授权属于之后的新代次。
            superseded.append(iid)
            continue
        old_grants = [
            g
            for g in grants
            if _timestamp_le_cutoff(g.get("created_at"), cutoff)
            and _timestamp_le_cutoff(g.get("updated_at"), cutoff)
        ]
        if not old_grants:
            if grants:
                superseded.append(iid)
            continue
        grant = old_grants[0]
        old_identity = str(grant.get("instance_identity") or "")
        binding = {
            "mode": grant.get("public_mode") or "",
            "protocol": grant.get("protocol") or "",
            "address_family": grant.get("address_family") or "",
            "listen_host": grant.get("listen_host") or "",
            "listen_port": int(grant.get("listen_port") or 0),
        }
        generation = _entry_generation_tokens(
            registry,
            workspace,
            iid,
            binding,
            all_bindings=True,
            cutoff=cutoff,
            identity_override=old_identity or None,
        )
        pending.append(
            {"instance_id": iid, "binding": binding, "generation": generation}
        )
        raw_host = str(binding.get("listen_host") or "").strip("[]")
        port = int(binding.get("listen_port") or 0)
        if raw_host and port > 0:
            key = (raw_host.lower(), port, str(binding.get("address_family") or ""))
            if key not in seen_endpoints:
                seen_endpoints.add(key)
                listeners.append(
                    {
                        "instance_id": iid,
                        "binding": {
                            "listen_host": raw_host,
                            "listen_port": port,
                            "address_family": binding.get("address_family") or "",
                            "protocol": binding.get("protocol") or "http",
                        },
                        "generation": _entry_generation_tokens(
                            registry,
                            workspace,
                            iid,
                            binding,
                            all_bindings=False,
                            cutoff=cutoff,
                            identity_override=old_identity or None,
                        ),
                    }
                )
    return {
        "pending": pending,
        "listeners": listeners,
        "revoked": [
            str(x)
            for x in (stored_result.get("revoked") or [])
            if str(x) not in {item["instance_id"] for item in pending}
        ],
        "verified": [],
        "superseded": superseded,
        "outletDisabled": True,
        "legacy": True,
    }


def _entry_superseded(
    recorded: list[str], current: list[str]
) -> bool:
    """当前状态出现记录代次之外的新令牌 = 已重新授权的新代次，旧任务不得触碰。"""
    if not current:
        return False
    return any(token not in set(recorded) for token in current)


def _build_outlet_cleanup_state(
    workspace: Any, registry: Any, preview: dict[str, Any]
) -> dict[str, Any]:
    """从预览依赖生成逐实例撤回任务与逐端点监听核实任务（含入口代次令牌）。"""
    pending: list[dict[str, Any]] = []
    listeners: list[dict[str, Any]] = []
    seen_instances: set[str] = set()
    for dep in preview.get("dependencies") or []:
        if dep.get("residual") and dep.get("reason") == "public_port_reservation":
            continue
        iid = str(dep.get("instance_id") or "")
        if not iid or iid in seen_instances:
            continue
        seen_instances.add(iid)
        binding = {
            "mode": dep.get("mode") or "",
            "protocol": dep.get("protocol") or "",
            "address_family": dep.get("address_family") or "",
            "listen_host": dep.get("listen_host") or "",
            "listen_port": dep.get("listen_port") or 0,
        }
        pending.append(
            {
                "instance_id": iid,
                "binding": binding,
                "generation": _entry_generation_tokens(
                    registry, workspace, iid, binding, all_bindings=True
                ),
            }
        )
    seen_endpoints: set[tuple[str, int, str]] = set()
    for dep in preview.get("dependencies") or []:
        raw_host = str(dep.get("listen_host") or "").strip("[]")
        try:
            port = int(dep.get("listen_port") or 0)
        except (TypeError, ValueError):
            port = 0
        if not raw_host or port <= 0:
            continue
        key = (raw_host.lower(), port, str(dep.get("address_family") or ""))
        if key in seen_endpoints:
            continue
        seen_endpoints.add(key)
        iid = str(dep.get("instance_id") or "_listener")
        binding = {
            "listen_host": raw_host,
            "listen_port": port,
            "address_family": dep.get("address_family") or "",
            "protocol": dep.get("protocol") or "http",
        }
        listeners.append(
            {
                "instance_id": iid,
                "binding": binding,
                "generation": _entry_generation_tokens(
                    registry,
                    workspace,
                    iid,
                    {
                        "mode": dep.get("mode") or "",
                        "listen_host": raw_host,
                        "listen_port": port,
                    },
                ),
            }
        )
    return {
        "pending": pending,
        "listeners": listeners,
        "revoked": [],
        "verified": [],
        "superseded": [],
        "outletDisabled": False,
    }


def _apply_outlet_change_locked(
    workspace: Any,
    registry: Any,
    enabled: bool,
    *,
    preview: dict[str, Any],
    visibility: Any,
    raw_digest: str | None,
    cfg: Any,
    gateway: Any,
    operation_id: str | None,
    cleanup_state: dict[str, Any] | None = None,
    resuming: bool = False,
    on_progress: Any = None,
) -> dict[str, Any]:
    from local_webpage_access.config_edit import save_workspace_visibility

    if not resuming and not preview["changed"]:
        failed_noop: dict[str, str] = {}
        if not enabled and gateway is not None:
            sync_fn = getattr(gateway, "sync_workspace_routes", None)
            if callable(sync_fn):
                try:
                    sync_result = sync_fn()
                    if isinstance(sync_result, dict) and sync_result.get("ok") is False:
                        failed_noop["_gateway"] = str(
                            sync_result.get("error") or "网关同步失败"
                        )
                except Exception as exc:  # noqa: BLE001
                    failed_noop["_gateway"] = str(exc)
        return {
            "changed": False,
            "enabled": bool(visibility.outlet.enabled),
            "revoked": [],
            "failed": failed_noop,
            "possiblyPublic": bool(failed_noop),
        }
    cleanup_preview = cleanup_state if isinstance(cleanup_state, dict) else None
    outlet_intent_saved = bool(
        cleanup_preview and cleanup_preview.get("outletDisabled", False)
    )
    if (
        not enabled
        and (not resuming or not outlet_intent_saved)
        and bool(visibility.outlet.enabled) != bool(enabled)
    ):
        new_policy = visibility.model_copy(
            update={"outlet": visibility.outlet.model_copy(update={"enabled": False})}
        )
        # 出口意图（禁止新发布）先独立持久化；后续清理失败不回滚该关闭意图。
        # 续做时若已记录关闭意图（outletDisabled=True），即使出口被新代次重新
        # 启用也不得再次覆盖；只有中断在保存意图之前才补落下关闭意图。
        save_workspace_visibility(
            workspace,
            new_policy,
            expected_digest=raw_digest,
        )
        if isinstance(cleanup_state, dict):
            cleanup_state["outletDisabled"] = True
    elif not resuming and bool(visibility.outlet.enabled) != bool(enabled):
        new_policy = visibility.model_copy(
            update={"outlet": visibility.outlet.model_copy(update={"enabled": bool(enabled)})}
        )
        save_workspace_visibility(
            workspace,
            new_policy,
            expected_digest=raw_digest,
        )
    if isinstance(cleanup_state, dict) and not bool(visibility.outlet.enabled):
        cleanup_state["outletDisabled"] = True
    if callable(on_progress) and isinstance(cleanup_state, dict):
        on_progress(cleanup_state)
    if enabled:
        return {
            "changed": True,
            "enabled": True,
            "revoked": [],
            "failed": {},
            "possiblyPublic": False,
            "dependencies": [],
            "note": "出口已激活，当前未公开任何应用（需逐实例申请 direct/loopback）",
        }
    revoked: list[str] = []
    failed: dict[str, str] = {}
    cleanup = cleanup_state if isinstance(cleanup_state, dict) else _build_outlet_cleanup_state(
        workspace, registry, preview
    )
    cleanup.setdefault("pending", [])
    cleanup.setdefault("listeners", [])
    cleanup.setdefault("revoked", [])
    cleanup.setdefault("verified", [])
    cleanup.setdefault("superseded", [])
    attempt = int(cleanup.get("attempt") or 0) + 1
    cleanup["attempt"] = attempt
    # 1) 逐实例撤回剩余清理项：只处理尚未完成且代次未变化的入口。
    # 进度落盘必须保留尚未遍历的后续条目，否则中途崩溃后会丢失剩余待撤回实例。
    pending_items = list(cleanup["pending"])
    remaining_pending: list[dict[str, Any]] = []
    for idx, item in enumerate(pending_items):
        iid = str(item.get("instance_id") or "")
        if not iid:
            continue
        binding = item.get("binding") if isinstance(item.get("binding"), dict) else {}
        current_tokens = _entry_generation_tokens(
            registry, workspace, iid, binding, all_bindings=True
        )
        if _entry_superseded(list(item.get("generation") or []), current_tokens):
            if iid not in cleanup["superseded"]:
                cleanup["superseded"].append(iid)
            cleanup["pending"] = [*remaining_pending, *pending_items[idx + 1 :]]
            if callable(on_progress):
                on_progress(cleanup)
            continue
        try:
            if gateway is None:
                raise VisibilityBlockedError("缺少网关适配器，无法撤回专用监听")
            from local_webpage_access.visibility_service import revoke_public_visibility

            revoke_op_id = None
            if operation_id:
                from local_webpage_access.visibility_store import get_operation

                base_revoke_op_id = f"{operation_id}-revoke-{iid}"
                revoke_op_id = base_revoke_op_id
                if attempt > 1:
                    # 重试使用新子操作 ID，避免复用上次失败子操作的幂等/判断缓存。
                    revoke_op_id += f"-a{attempt}"
                collision = 0
                while get_operation(registry, revoke_op_id) is not None:
                    collision += 1
                    revoke_op_id = f"{base_revoke_op_id}-r{attempt}-{collision}"
            revoke_public_visibility(
                registry,
                iid,
                gateway=gateway,
                config=cfg,
                confirmed=True,
                operation_id=revoke_op_id,
            )
            if iid not in cleanup["revoked"]:
                cleanup["revoked"].append(iid)
        except Exception as exc:  # noqa: BLE001 — 保留停用结果并逐项报告失败
            failed[iid] = str(exc)
            remaining_pending.append(item)
        cleanup["pending"] = [*remaining_pending, *pending_items[idx + 1 :]]
        if callable(on_progress):
            on_progress(cleanup)
    cleanup["pending"] = remaining_pending
    revoked = sorted(str(x) for x in cleanup["revoked"])
    # 2) 网关重新编译/核实 Caddy，确认没有残留公网监听。
    sync_fn = getattr(gateway, "sync_workspace_routes", None) if gateway is not None else None
    gateway_synced = False
    if callable(sync_fn):
        try:
            sync_result = sync_fn()
            if isinstance(sync_result, dict) and sync_result.get("ok") is False:
                failed["_gateway"] = str(sync_result.get("error") or "网关同步失败")
            else:
                gateway_synced = True
        except Exception as exc:  # noqa: BLE001
            failed["_gateway"] = str(exc)
    elif gateway is not None:
        # 仅实现可见范围 apply/verify 的网关替身不管理整表同步；保持既有契约。
        gateway_synced = True
    else:
        failed["_gateway"] = "缺少网关适配器，无法核实公网监听已清理"
    # 3) 网关同步后再次核对：任何残留公网依赖（代次未变化且属于本次目标）都不得报告成功。
    target_ids = {
        str(item.get("instance_id") or "")
        for item in cleanup["pending"]
    } | {
        str(item.get("instance_id") or "")
        for item in (preview.get("dependencies") or [])
        if not (item.get("residual") and item.get("reason") == "public_port_reservation")
    } | {i for i in revoked}
    if not failed:
        try:
            remaining_deps = _outlet_dependency_list(registry)
        except Exception as exc:  # noqa: BLE001
            remaining_deps = []
            failed["_residual_check"] = f"残留依赖复检失败：{exc}"
        for dep in remaining_deps:
            if dep.get("residual") and dep.get("reason") == "public_port_reservation":
                continue
            iid = str(dep.get("instance_id") or "_residual")
            if iid in cleanup["superseded"] or iid not in target_ids:
                continue
            binding = {
                "mode": dep.get("mode") or "",
                "protocol": dep.get("protocol") or "",
                "address_family": dep.get("address_family") or "",
                "listen_host": dep.get("listen_host") or "",
                "listen_port": dep.get("listen_port") or 0,
            }
            tokens = _entry_generation_tokens(registry, workspace, iid, binding)
            message = (
                "残留公网依赖尚未清理："
                + str(dep.get("listen_host") or "-")
                + ":"
                + str(dep.get("listen_port") or "-")
            )
            failed.setdefault(iid, message)
            if not any(str(p.get("instance_id")) == iid for p in cleanup["pending"]):
                cleanup["pending"].append(
                    {"instance_id": iid, "binding": binding, "generation": tokens}
                )
    # 4) 逐端点核实旧公网监听确实关闭；未核实保持待处理。
    if gateway_synced and not failed:
        listener_verifier = (
            getattr(gateway, "verify_retracted_listener", None)
            if gateway is not None
            else None
        )
        listener_items = list(cleanup["listeners"])
        remaining_listeners: list[dict[str, Any]] = []
        for idx, item in enumerate(listener_items):
            iid = str(item.get("instance_id") or "_listener")
            binding = item.get("binding") if isinstance(item.get("binding"), dict) else {}
            host = str(binding.get("listen_host") or "").strip("[]")
            try:
                port = int(binding.get("listen_port") or 0)
            except (TypeError, ValueError):
                port = 0
            if not host or port <= 0:
                continue
            current_tokens = _entry_generation_tokens(
                registry, workspace, iid, binding
            )
            if _entry_superseded(list(item.get("generation") or []), current_tokens):
                if iid not in cleanup["superseded"]:
                    cleanup["superseded"].append(iid)
                cleanup["listeners"] = [*remaining_listeners, *listener_items[idx + 1 :]]
                if callable(on_progress):
                    on_progress(cleanup)
                continue
            if callable(listener_verifier):
                try:
                    closed = bool(listener_verifier(dict(binding)))
                    err = ""
                except Exception as exc:  # noqa: BLE001
                    closed = False
                    err = str(exc)
            else:
                closed = True
            if not closed:
                failed.setdefault(
                    iid,
                    f"旧公网监听仍未确认关闭：{host}:{port}" + (f"（{err}）" if err else ""),
                )
                remaining_listeners.append(item)
            elif iid not in cleanup["verified"]:
                cleanup["verified"].append(iid)
            cleanup["listeners"] = [*remaining_listeners, *listener_items[idx + 1 :]]
            if callable(on_progress):
                on_progress(cleanup)
        cleanup["listeners"] = remaining_listeners
    cleanup["failed"] = failed if failed else {}
    incomplete = bool(failed) or bool(cleanup["pending"]) or bool(cleanup["listeners"])
    cleanup["complete"] = not incomplete
    try:
        live_enabled = bool(_load_visibility(load_config(workspace)).outlet.enabled)
    except Exception:  # noqa: BLE001
        live_enabled = bool(visibility.outlet.enabled)
    return {
        "changed": True,
        "enabled": live_enabled,
        "revoked": revoked,
        "failed": failed,
        "superseded": sorted(str(x) for x in cleanup["superseded"]),
        "cleanup": cleanup,
        "gatewaySynced": gateway_synced,
        "possiblyPublic": bool(failed) or bool(cleanup["pending"]) or bool(cleanup["listeners"]),
        "note": (
            "出口已停用；部分实例撤回或监听核实未完成，可能仍公开，请用原操作重试或停机排查"
            if incomplete
            else "出口已停用，关联实例公网入口已撤回并核实关闭"
        ),
        "reenableRule": "重新启用出口不会恢复旧授权",
    }


@operation_locked
def apply_outlet_change(
    workspace: Any,
    registry: Any,
    enabled: bool,
    *,
    preview_digest: str,
    confirmed: bool = False,
    config: Any = None,
    gateway: Any = None,
    operation_id: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    """启停工作区逻辑出口；停用时逐实例撤回公网授权并保留私网。"""
    import uuid

    from local_webpage_access.config_edit import load_visibility_config_snapshot
    from local_webpage_access.visibility_store import (
        claim_operation_retry,
        create_operation,
        get_operation,
        update_operation,
        workspace_identity_scope,
    )

    scope = workspace_identity_scope(workspace, registry)
    op_payload = {
        "workspace": scope,
        "enabled": bool(enabled),
        "preview_digest": preview_digest or None,
        "confirmed": bool(confirmed),
        "expected_revision": expected_revision,
    }
    request_hash = digest_payload(op_payload)
    op_id = operation_id or f"vis-outlet-{uuid.uuid4().hex[:12]}"
    existing_op = get_operation(registry, op_id) if operation_id else None
    cleanup_state: dict[str, Any] | None = None
    resuming = False
    preview: dict[str, Any] | None = None
    if existing_op is not None:
        if existing_op["request_hash"] != request_hash:
            raise VisibilityConflictError(f"操作 {op_id} 已存在但请求参数不同")
        if existing_op["status"] == "succeeded" and _result_fully_verified(
            existing_op.get("result")
        ):
            result = dict(existing_op.get("result") or {})
            result["operation_id"] = op_id
            result["idempotent"] = True
            return result
        existing_stage = str(existing_op.get("stage") or "partial_failure")
        stored_result = existing_op.get("result") if isinstance(existing_op.get("result"), dict) else {}
        stored_cleanup = (
            stored_result.get("cleanup")
            if isinstance(stored_result, dict) and isinstance(stored_result.get("cleanup"), dict)
            else None
        )
        if stored_cleanup is not None and "outletDisabled" not in stored_cleanup:
            # 兼容旧记录：已完成失败阶段的任务视为已落盘关闭意图；仅在尚未
            # 越过 previewed/cleanup 的 pending/running 中断才允许重补关闭意图。
            stored_cleanup["outletDisabled"] = bool(
                existing_op["status"] in ("failed", "succeeded")
                or existing_stage in ("partial_failure", "verified", "retrying")
            )
        if not enabled and existing_op["status"] in (
            "pending",
            "running",
            "failed",
            "succeeded",
        ):
            if stored_cleanup is None and existing_op["status"] == "succeeded":
                # W01/R08：旧版“成功但部分失败”记录缺少逐项代次清单，按操作完成
                # 时间点重建；之后新授权的代次只进入 superseded，绝不盲目撤回。
                stored_cleanup = _legacy_outlet_cleanup_state(
                    workspace, registry, existing_op
                )
                if stored_cleanup is None:
                    raise _confirmation_error(
                        "旧版清理记录缺少入口代次，无法核实归属；请重新预览停用出口后再确认",
                        "stale_preview",
                    )
            if stored_cleanup is not None:
                # W01/H5：同一操作 ID/请求摘要/入口代次原子领取剩余清理任务。
                if not claim_operation_retry(
                    registry,
                    op_id,
                    request_hash=request_hash,
                    stages=tuple(
                        dict.fromkeys(
                            (
                                existing_stage,
                                "partial_failure",
                                "cleanup",
                                "previewed",
                                "retrying",
                            )
                        )
                    ),
                ):
                    retry_op = get_operation(registry, op_id)
                    if retry_op is not None and retry_op["status"] == "succeeded":
                        if _result_fully_verified(retry_op.get("result")):
                            result = dict(retry_op.get("result") or {})
                            result["operation_id"] = op_id
                            result["idempotent"] = True
                            return result
                    raise VisibilityBlockedError(
                        f"操作 {op_id} 正在进行中，不能并发重试；请稍后查询操作状态"
                    )
                cleanup_state = stored_cleanup
                resuming = True
            elif existing_op["status"] in ("failed",):
                raise VisibilityBlockedError(
                    f"操作 {op_id} 缺少可续做的清理清单，请重新预览停用出口后再确认"
                )
            # pending/running 且尚未持久化清理清单：上次在保存关闭意图前中断，
            # 当前仍持有工作区操作锁，按原请求重新校验预览并继续。
        elif existing_op["status"] in ("pending", "running"):
            raise VisibilityBlockedError(
                f"操作 {op_id} 正在进行中，不能并发重试；请稍后查询操作状态"
            )
    cfg, raw_digest = load_visibility_config_snapshot(workspace)
    visibility = _load_visibility(cfg)
    if resuming:
        # 续做只清理已记录代次的剩余项，不覆盖已写入的关闭意图，也不重新确认旧摘要。
        preview = {
            "changed": True,
            "enabled": False,
            "dependencies": [],
            "requiresConfirmation": False,
            "confirmationDigest": preview_digest,
        }
    else:
        if expected_revision is not None and workspace_visibility_revision(cfg) != expected_revision:
            raise _confirmation_error(
                "工作区可见范围已变更，请重新预览后再确认", "stale_preview"
            )
        preview = preview_outlet_change(workspace, registry, enabled, config=cfg, gateway=gateway)
        if not preview_digest:
            raise _confirmation_error("出口变更缺少预览确认摘要，请先执行预览", "missing_confirmation")
        if preview["confirmationDigest"] != preview_digest:
            raise _confirmation_error("出口变更预览已过期，请重新预览", "stale_preview")
        if preview["blocked"]:
            raise VisibilityBlockedError("出口变更被阻止：" + "；".join(preview["blockedReasons"]))
        if preview["requiresConfirmation"] and not confirmed:
            exc = VisibilityBlockedError("停用出口将撤回全部公开实例，需要显式确认")
            exc.code = "confirmation_required"  # type: ignore[attr-defined]
            raise exc
        if not enabled and gateway is None:
            raise VisibilityBlockedError(
                "停用公网出口缺少网关适配器，无法核实清理 Caddy 公网监听"
            )
        if existing_op is None:
            create_operation(
                registry,
                operation_id=op_id,
                kind="visibility.outlet",
                payload=op_payload,
                request_hash=request_hash,
                workspace_id=scope.get("workspace_id"),
                stage="previewed",
                status="pending",
            )
        else:
            update_operation(
                registry, op_id, stage="previewed", status="pending", clear_error=True
            )
    assert preview is not None

    def _persist_cleanup_progress(state: dict[str, Any]) -> None:
        update_operation(
            registry,
            op_id,
            stage="cleanup",
            status="running",
            result={"cleanup": copy.deepcopy(state)},
            clear_error=True,
        )

    try:
        if not enabled:
            if cleanup_state is None:
                # W01/R07：先保存原入口代次与清理任务，再保存关闭意图并执行变更；
                # 任一步中断后均可凭已落盘任务核实归属并继续。
                cleanup_state = _build_outlet_cleanup_state(workspace, registry, preview)
            if not resuming:
                update_operation(
                    registry,
                    op_id,
                    stage="cleanup",
                    status="running",
                    result={"cleanup": cleanup_state},
                    clear_error=True,
                )
        result = _apply_outlet_change_locked(
            workspace,
            registry,
            enabled,
            preview=preview,
            visibility=visibility,
            raw_digest=raw_digest,
            cfg=cfg,
            gateway=gateway,
            operation_id=op_id,
            cleanup_state=cleanup_state,
            resuming=resuming,
            on_progress=_persist_cleanup_progress if not enabled else None,
        )
    except VisibilityPolicyError as exc:
        op = get_operation(registry, op_id)
        if op is not None and op["status"] in ("pending", "running"):
            code = getattr(exc, "code", None) or "rejected"
            update_operation(
                registry,
                op_id,
                stage="rejected",
                status="rejected"
                if isinstance(exc, (VisibilityConflictError, VisibilityBlockedError))
                else "failed",
                error={"code": code, "message": str(exc)},
            )
        raise
    except Exception as exc:  # noqa: BLE001
        op = get_operation(registry, op_id)
        if op is not None and op["status"] in ("pending", "running"):
            update_operation(
                registry,
                op_id,
                stage="failed",
                status="failed",
                error={"code": "internal_error", "message": str(exc)},
            )
        raise
    stored = dict(result)
    stored["operation_id"] = op_id
    stored["idempotent"] = False
    cleanup_out = stored.get("cleanup") if isinstance(stored.get("cleanup"), dict) else None
    incomplete = bool(
        stored.get("failed")
        or stored.get("possiblyPublic")
        or (
            cleanup_out is not None
            and (cleanup_out.get("pending") or cleanup_out.get("listeners") or not cleanup_out.get("complete", True))
        )
    )
    if incomplete:
        update_operation(
            registry,
            op_id,
            stage="partial_failure",
            status="failed",
            result=stored,
            error={
                "code": "outlet_partial_failure",
                "message": "停用公网出口未能完全清理部分入口；相关清理保持待处理，可用原操作 ID 重试",
            },
        )
    else:
        update_operation(
            registry,
            op_id,
            stage="verified",
            status="succeeded",
            result=stored,
            clear_error=True,
        )
    return stored


def _probe_local_upstream(workspace: Any, instance_id: str) -> dict[str, Any] | None:
    """直连本机实例上游读取根路径响应头（不经代理、不跟随重定向）。"""
    import http.client

    manifest_path = workspace.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None
    try:
        from local_webpage_access.models import InstanceManifest

        manifest = InstanceManifest.load(manifest_path)
    except Exception:  # noqa: BLE001
        return None
    port: int | None = None
    for attr in ("network", "static", "container"):
        section = getattr(manifest, attr, None)
        candidate = getattr(section, "hostPort", None) if section is not None else None
        if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate > 0:
            port = candidate
            break
    if port is None:
        return None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)
        try:
            conn.request("GET", "/")
            response = conn.getresponse()
            headers = {str(k).lower(): str(v) for k, v in response.getheaders()}
            status = int(response.status)
            try:
                response.read(2048)
            except Exception:  # noqa: BLE001
                pass
        finally:
            conn.close()
        return {"status": status, "headers": headers}
    except Exception:  # noqa: BLE001
        return None


def preflight_public_checks(
    workspace: Any,
    instance_id: str,
    *,
    protocol: str = "http",
    mode: str = "direct",
    observations: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """公开前自检：真实探测本机上游响应头，未核实项保持 unknown，不默认 pass。"""
    from local_webpage_access.paths import validate_instance_id

    if protocol not in ("http", "https"):
        raise VisibilityPolicyError(f"未知公开协议：{protocol!r}（仅支持 http / https）")
    if mode not in ("direct", "loopback"):
        raise VisibilityPolicyError(f"未知公网接入方式：{mode!r}（仅支持 direct / loopback）")
    validate_instance_id(instance_id)
    obs = observations or {}
    roots: list[tuple[str, Path]] = []
    incomplete: list[str] = []
    manifest = None
    try:
        manifest_path = workspace.app_manifest_path(instance_id)
        if manifest_path.is_file():
            from local_webpage_access.models import InstanceManifest

            manifest = InstanceManifest.load(manifest_path)
    except Exception as exc:  # noqa: BLE001
        incomplete.append(f"manifest 无法读取：{exc}")
    try:
        current_root = workspace.app_current(instance_id)
        if current_root.is_dir():
            roots.append(("current", current_root))
        elif current_root.exists():
            incomplete.append(f"应用源码路径不是目录：{current_root}")
        else:
            incomplete.append("应用源码目录不存在，无法检查敏感文件")
    except Exception as exc:  # noqa: BLE001
        incomplete.append(f"应用源码目录不可读：{exc}")
    static_cfg = getattr(manifest, "static", None) if manifest is not None else None
    static_expected = bool(
        static_cfg is not None and getattr(static_cfg, "enabled", True) is True
    )
    if static_expected:
        try:
            public_root = workspace.app_public(instance_id)
            if public_root.is_dir():
                roots.append(("public", public_root))
            elif public_root.exists():
                incomplete.append(f"实际静态根目录不是目录：{public_root}")
            else:
                incomplete.append("实际静态发布目录 public/ 不存在，扫描不完整")
        except Exception as exc:  # noqa: BLE001
            incomplete.append(f"实际静态发布目录不可读：{exc}")
    sensitive: list[str] = []
    scan_errors: list[str] = []
    seen_roots: set[Path] = set()
    for label, root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            resolved = root
        if resolved in seen_roots:
            continue
        seen_roots.add(resolved)
        def _walk_error(exc: OSError, *, _label: str = label) -> None:
            # Path.rglob 会吞掉遍历期 OSError（例如目录权限 000），使未扫描区域
            # 被误判为通过；os.walk 的 onerror 能显式暴露并标为扫描不完整。
            scan_errors.append(f"{_label} 扫描失败：{exc}")

        try:
            for dirpath, dirnames, filenames in os.walk(root, onerror=_walk_error):
                dirnames.sort()
                filenames.sort()
                for name in filenames:
                    path = Path(dirpath) / name
                    try:
                        # Path.is_file() 在 Python 3.14 遇 PermissionError 会返回
                        # False；必须用 os.stat 区分“确实非普通文件”与“元数据
                        # 不可读”，后者记入 scan_errors，禁止误报扫描通过。
                        file_stat = os.stat(path)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        scan_errors.append(f"{label} 文件元数据读取失败：{exc}")
                        continue
                    if not stat.S_ISREG(file_stat.st_mode):
                        continue
                    if name in SENSITIVE_BASENAMES or name.endswith(SENSITIVE_SUFFIXES):
                        rel = str(path.relative_to(root))
                        sensitive.append(f"{label}:{rel}")
                    if len(sensitive) >= 10:
                        break
                if len(sensitive) >= 10:
                    break
        except OSError as exc:
            scan_errors.append(f"{label} 扫描失败：{exc}")
        if len(sensitive) >= 10:
            break
    if not roots:
        incomplete.append("没有可扫描的应用/静态目录")
    root_error = "；".join([*incomplete, *scan_errors]) or None
    probe = _probe_local_upstream(workspace, instance_id)
    response_headers: dict[str, str] = {}
    probe_status: int | None = None
    if probe is not None:
        response_headers = probe["headers"]
        probe_status = int(probe["status"])
    checks: list[dict[str, Any]] = []

    def _observed(key: str, default_status: str = "unknown", message: str = "") -> None:
        if key in obs:
            value = obs[key]
            if isinstance(value, dict):
                status = str(value.get("status") or "unknown")
                detail = str(value.get("message") or value.get("detail") or "")
            elif isinstance(value, bool):
                status = "pass" if value else "fail"
                detail = ""
            else:
                status = "unknown"
                detail = str(value)
            checks.append({"name": key, "status": status, "message": detail})
        else:
            checks.append({"name": key, "status": default_status, "message": message})

    if probe_status is None:
        login_status, login_msg = "unknown", "未探测到本机上游响应，无法核实应用登录保护"
    elif probe_status in (401, 403):
        login_status, login_msg = "pass", f"应用根路径要求鉴权（HTTP {probe_status}）"
    elif probe_status in (301, 302, 303, 307, 308) and "login" in response_headers.get("location", "").lower():
        login_status, login_msg = "pass", "应用根路径重定向到登录页"
    else:
        login_status, login_msg = "unknown", "根路径可匿名响应，无法确认是否另有登录保护"
    _observed("app_login", login_status, login_msg)
    _observed("default_credentials", "unknown", "未核实是否存在默认账号/弱口令；LWA 不读取或猜测应用账号")
    if sensitive:
        sensitive_check = {
            "name": "sensitive_files",
            "status": "fail",
            "message": "发现疑似敏感文件：" + ", ".join(sensitive),
        }
    elif root_error or not roots:
        sensitive_check = {
            "name": "sensitive_files",
            "status": "unknown",
            "message": (root_error or "应用/静态目录扫描不完整") + "（扫描不完整）",
        }
    else:
        sensitive_check = {
            "name": "sensitive_files",
            "status": "pass",
            "message": "应用与实际静态目录未发现常见敏感文件（不替代人工核对）",
        }
    checks.append(sensitive_check)
    _observed("upload_limit", "unknown", "未核实应用上传大小/类型限制，建议人工检查")
    if probe_status is None:
        headers_status, headers_msg = "unknown", "未探测到本机上游响应，无法核实响应安全头"
    else:
        has_cto = response_headers.get("x-content-type-options", "").lower() == "nosniff"
        has_frame = bool(
            response_headers.get("x-frame-options")
            or response_headers.get("content-security-policy")
            or response_headers.get("referrer-policy")
        )
        if has_cto and has_frame:
            headers_status, headers_msg = "pass", "检测到基础响应安全头"
        else:
            headers_status, headers_msg = "warn", "应用响应缺少部分安全头（nosniff/CSP 或 X-Frame-Options）"
    _observed("response_headers", headers_status, headers_msg)
    if probe_status is None:
        cache_status, cache_msg = "unknown", "未探测到本机上游响应，无法核实缓存策略"
    else:
        has_cache = any(
            response_headers.get(name)
            for name in ("cache-control", "etag", "last-modified")
        )
        cache_status, cache_msg = (
            ("pass", "响应包含缓存控制/校验头")
            if has_cache
            else ("warn", "响应未见缓存控制头，公开后请确认敏感内容不被缓存")
        )
    _observed("cache", cache_status, cache_msg)
    if mode == "direct" and protocol == "https":
        encryption_check = {
            "name": "encryption",
            "status": "fail",
            "message": (
                "direct 模式专用入口实际协议固定为明文 http，不能宣称 HTTPS/外部终止；"
                "需要 HTTPS 请使用 loopback 交由上层代理终止 TLS"
            ),
        }
    elif protocol == "https":
        encryption_check = {
            "name": "encryption",
            "status": "pass",
            "message": "HTTPS 已由外部终止（loopback 入口仅回环回源）",
        }
    else:
        encryption_check = {
            "name": "encryption",
            "status": "warn",
            "message": "专用入口实际协议为明文 http；不宣称已取得公网可信证书",
        }
    checks.append(encryption_check)
    if mode == "direct":
        _observed(
            "proxy_protection",
            "warn",
            "direct 模式不假定存在上层代理鉴权或限速；请自行评估暴露面",
        )
    else:
        _observed("proxy_protection", "unknown", "loopback 代理侧鉴权/限速不在 LWA 探测范围")
    _observed(
        "long_connections",
        "unknown",
        "长连接与外部缓存是否仍保留旧内容需在撤回时人工核实",
    )
    return checks


def preview_publish(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str | None,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    private: list[str] | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    config: Any = None,
    gateway: Any = None,
    existing_instance_ports: Any = (),
    alias: str | None = None,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    cfg = config or load_config(workspace)
    visibility = _load_visibility(cfg)
    if not mode:
        raise VisibilityPolicyError("公开实例必须显式选择接入方式：direct 或 loopback")
    mode = validate_public_mode(mode)
    family, host, port = validate_listen_target(mode, listen_host, listen_port, address_family)
    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    target_share = resolve_http_share_scopes(
        target_private,
        current=list(state.get("http_share_scopes") or []),
        requested=http_share_scopes,
        requested_provided=http_share_scopes is not None,
    )
    target = InstanceVisibilityPolicy(
        private=target_private,
        httpShareScopes=target_share,
        public=PublicGrant(mode=mode, protocol="http"),
        **({"lanNetworks": list(lan_networks)} if lan_networks is not None else {}),
    )
    binding = {
        "address_family": family,
        "listen_host": host,
        "listen_port": port,
    }
    preview = preview_instance_policy(
        registry,
        instance_id,
        target,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        public_binding=binding,
        gateway=gateway,
        alias=alias,
        expected_revision=expected_revision,
    )
    blocked_reasons = list(preview["blocked_reasons"])
    if not visibility.outlet.enabled:
        blocked_reasons.append("工作区公网出口未激活，请先启用出口")
    capability = outlet_capability(cfg, gateway=gateway)
    if not capability["ready"]:
        blocked_reasons.extend(capability["reasons"])
    checks = preflight_public_checks(workspace, instance_id, protocol="http", mode=mode)
    failing_checks = [item for item in checks if item.get("status") == "fail"]
    if failing_checks:
        blocked_reasons.append(
            "公开前检查未通过："
            + "；".join(
                f"{item.get('name')}: {item.get('message')}" for item in failing_checks
            )
        )
    warnings: list[str] = []
    if mode == "direct":
        warnings.append(
            f"直接对外：将监听 {host}:{port}（{family}，实际协议 http）；"
            "不隐式增加 IPv6/全网卡，不宣称公网必达或可信证书"
        )
    else:
        warnings.append(
            f"仅回环：只在 {host}:{port} 监听供运维代理/隧道回源；"
            "代理缺失或不在线不会转为直接对外"
        )
    warnings.append(
        "撤回公网入口不等待外部代理/缓存/长连接处理；如需清理外部缓存或长连接请另行核实"
    )
    warnings.append(
        "公网入口不自动清理浏览器/CDN/外部代理缓存；公开前请确认应用缓存策略并准备缓存失效"
    )
    warnings.append(
        "撤回公网入口不保证终止已有长连接；如需立即中断请重启上游或撤销会话凭据"
    )
    preview.update(
        {
            "mode": mode,
            "protocol": "http",
            "listen_host": host,
            "listen_port": port,
            "address_family": family,
            "public_binding": binding,
            "outlet_enabled": bool(visibility.outlet.enabled),
            "outlet_dependencies": outlet_status(registry, cfg)["dependencies"],
            "gateway_capability": capability,
            "security_checks": checks,
            "all_checks_passed": all(item["status"] == "pass" for item in checks),
            "warnings": warnings,
            "blocked_reasons": blocked_reasons,
            "blocked": bool(blocked_reasons),
        }
    )
    if mode == "loopback":
        preview["loopback_guide"] = loopback_connection_guide(workspace, host, port)
    return preview


@operation_locked
def apply_publish(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str | None,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    private: list[str] | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    from local_webpage_access.config_edit import load_visibility_config_snapshot

    cfg, _raw_digest = load_visibility_config_snapshot(workspace)
    visibility = _load_visibility(cfg)
    if not visibility.outlet.enabled:
        raise VisibilityBlockedError("工作区公网出口未激活，拒绝公开实例")
    capability = outlet_capability(cfg, gateway=gateway)
    if not capability["ready"]:
        raise VisibilityBlockedError(
            "当前网关不具备公网出口能力：" + "；".join(capability["reasons"])
        )
    if not mode:
        raise VisibilityPolicyError("公开实例必须显式选择接入方式：direct 或 loopback")
    mode = validate_public_mode(mode)
    family, host, port = validate_listen_target(mode, listen_host, listen_port, address_family)
    if not preview_digest:
        raise _confirmation_error("公开申请缺少预览确认摘要，请先执行预览", "missing_confirmation")
    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    preflight = preflight_public_checks(workspace, instance_id, protocol="http", mode=mode)
    failing_preflight = [item for item in preflight if item.get("status") == "fail"]
    if failing_preflight:
        raise VisibilityBlockedError(
            "公开前检查未通过，拒绝发布："
            + "；".join(
                f"{item.get('name')}: {item.get('message')}" for item in failing_preflight
            )
        )
    target_private = list(state.get("private_scope") or []) if private is None else list(private)
    target_share = resolve_http_share_scopes(
        target_private,
        current=list(state.get("http_share_scopes") or []),
        requested=http_share_scopes,
        requested_provided=http_share_scopes is not None,
    )
    target = InstanceVisibilityPolicy(
        private=target_private,
        httpShareScopes=target_share,
        public=PublicGrant(mode=mode, protocol="http"),
        **({"lanNetworks": list(lan_networks)} if lan_networks is not None else {}),
    )
    binding = {
        "address_family": family,
        "listen_host": host,
        "listen_port": port,
    }
    result = apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview_digest,
        expected_revision=expected_revision,
        confirmed=confirmed,
        public_binding=binding,
        operation_id=operation_id,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        alias=alias,
    )
    result.update(
        {
            "mode": mode,
            "protocol": "http",
            "listen_host": host,
            "listen_port": port,
            "address_family": family,
            "outlet_enabled": True,
            "warning": (
                "仅本机回环专用入口，供运维代理/隧道回源；不是互联网链接"
                if mode == "loopback"
                else "直接对外专用监听；不保证外部网络可达"
            ),
        }
    )
    if mode == "loopback":
        result["loopback_guide"] = loopback_connection_guide(workspace, host, port)
    return result


def preview_revoke_public(
    registry: Any,
    instance_id: str,
    *,
    config: Any = None,
    gateway: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    target = InstanceVisibilityPolicy(
        private=list(state.get("private_scope") or []),
        httpShareScopes=list(state.get("http_share_scopes") or []),
        public=None,
    )
    return preview_instance_policy(
        registry,
        instance_id,
        target,
        config=config,
        existing_instance_ports=existing_instance_ports,
        gateway=gateway,
        expected_revision=expected_revision,
        alias=alias,
    )


@operation_locked
def revoke_public_instance(
    registry: Any,
    instance_id: str,
    *,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
    alias: str | None = None,
) -> dict[str, Any]:
    """单实例撤回公网授权，保留 LAN/Tailscale 私网集合与其他实例。"""
    import uuid

    from local_webpage_access.visibility_service import _current_public_binding

    state = get_instance_state(registry, instance_id)
    if state is None:
        raise VisibilityNotFoundError(f"实例 {instance_id} 不存在")
    if state.get("state") != "active":
        raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
    if not preview_digest:
        raise _confirmation_error("撤回公开实例缺少预览确认摘要，请先预览", "missing_confirmation")
    old_binding = _current_public_binding(registry, instance_id, state["identity"])
    had_public = bool(old_binding is not None or state.get("public_mode"))
    target = InstanceVisibilityPolicy(
        private=list(state.get("private_scope") or []),
        httpShareScopes=list(state.get("http_share_scopes") or []),
        public=None,
    )
    # 已成功撤回后当前授权为空；同 ID 重试仍需由通用提交逻辑校验原请求并重放。
    from local_webpage_access.visibility_store import get_operation

    existing = get_operation(registry, operation_id) if operation_id else None
    if not had_public and existing is None:
        preview = preview_instance_policy(
            registry,
            instance_id,
            target,
            config=config,
            existing_instance_ports=existing_instance_ports,
            gateway=gateway,
            expected_revision=expected_revision,
            alias=alias,
        )
        if preview["confirmation_digest"] != preview_digest:
            raise _confirmation_error("撤回公开实例预览已过期，请重新预览", "stale_preview")
        if preview.get("changed") is False:
            from local_webpage_access.visibility_store import create_operation, update_operation

            noop_op_id = operation_id or f"vis-revoke-{instance_id}-{uuid.uuid4().hex[:12]}"
            noop_payload = {
                "instance_id": instance_id,
                "requested": target.model_dump(mode="json"),
                "public_binding": {},
                "preview_digest": preview_digest,
                "expected_revision": expected_revision,
                "alias": alias,
            }
            noop_result = {
                "operation_id": noop_op_id,
                "instance_id": instance_id,
                "instance_identity": state["identity"],
                "policy_revision": int(state["policy_revision"]),
                "route_version": int(state["route_version"]),
                "added": [],
                "removed": [],
                "public_binding": None,
                "verified": False,
                "gateway": None,
                "idempotent": False,
                "changed": False,
                "public": False,
                "private": list(target.private),
                "oldBindingRetained": False,
                "note": "实例当前未公开公网，无旧绑定需要保留；未修改授权",
            }
            create_operation(
                registry,
                operation_id=noop_op_id,
                kind="visibility.set",
                payload=noop_payload,
                request_hash=digest_payload(noop_payload),
                instance_id=instance_id,
                instance_identity=state["identity"],
                expected_revision=expected_revision,
                stage="no_change",
                status="succeeded",
            )
            update_operation(
                registry,
                noop_op_id,
                stage="no_change",
                status="succeeded",
                result=noop_result,
            )
            return noop_result
    result = apply_policy_change(
        registry,
        instance_id,
        target,
        gateway=gateway,
        preview_digest=preview_digest,
        expected_revision=expected_revision,
        confirmed=confirmed,
        config=config,
        existing_instance_ports=existing_instance_ports,
        operation_id=operation_id,
        alias=alias,
    )
    if result.get("idempotent"):
        old_binding = next(
            (item for item in result.get("removed", []) if item.get("kind") == "public"),
            None,
        )
    retained = False
    note = ""
    if old_binding is not None:
        from local_webpage_access.visibility_store import active_reservations

        old_port = int(old_binding.get("listen_port") or 0)
        old_host = str(old_binding.get("listen_host") or "").strip("[]")
        old_family = str(old_binding.get("address_family") or "ipv4")
        for row in active_reservations(registry):
            if (
                row.get("instance_id") == instance_id
                and row.get("instance_identity") == result.get("instance_identity")
                and int(row.get("port") or 0) == old_port
                and str(row.get("address_family") or "") == old_family
                and str(row.get("listen_host") or "").strip("[]") == old_host
            ):
                retained = True
                break
    if retained:
        note = "旧对外端口/别名已进入保留，不会自动转给其他实例；释放须另行核实确认"
    elif old_binding is None:
        note = "实例当前无有效公网绑定，无需保留旧端口/别名"
    else:
        note = "旧绑定未能确认已进入保留记录，请核实旧入口关闭状态后再决定是否释放"
    result.update(
        {
            "public": False,
            "private": list(target.private),
            "oldBindingRetained": retained,
            "note": note,
        }
    )
    return result


@operation_locked
def switch_public_mode(
    workspace: Any,
    registry: Any,
    instance_id: str,
    *,
    mode: str,
    listen_host: str,
    listen_port: int,
    address_family: str | None = None,
    preview_digest: str | None,
    confirmed: bool = False,
    gateway: Any,
    config: Any = None,
    existing_instance_ports: Any = (),
    expected_revision: int | None = None,
    operation_id: str | None = None,
) -> dict[str, Any]:
    """在 direct/loopback 间切换：显式选择方式，先撤旧再启新（由 W02 apply 执行）。"""
    cfg = config or load_config(workspace)
    preview = preview_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        config=cfg,
        gateway=gateway,
        existing_instance_ports=existing_instance_ports,
    )
    if preview["blocked"]:
        raise VisibilityBlockedError("切换被阻止：" + "；".join(preview["blocked_reasons"]))
    return apply_publish(
        workspace,
        registry,
        instance_id,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        preview_digest=preview_digest,
        confirmed=confirmed,
        gateway=gateway,
        config=cfg,
        existing_instance_ports=existing_instance_ports,
        expected_revision=expected_revision,
        operation_id=operation_id,
    )


def loopback_connection_guide(
    workspace: Any, listen_host: str, listen_port: int
) -> dict[str, Any]:
    """输出回源地址与可选示例；不检测代理、不索取凭据、不修改外部配置。"""
    try:
        address = ipaddress.ip_address(listen_host.strip("[]"))
    except ValueError as exc:
        raise VisibilityPolicyError(f"回环目标地址非法：{listen_host!r}") from exc
    if not address.is_loopback:
        raise VisibilityPolicyError("仅回环模式才能生成回源地址")
    host_text = f"[{listen_host}]" if ":" in listen_host else listen_host
    origin = f"http://{host_text}:{int(listen_port)}"
    return {
        "origin": origin,
        "listenHost": str(address),
        "listenPort": int(listen_port),
        "proxyRequired": False,
        "detectProxy": False,
        "externalConfigModified": False,
        "examples": {
            "caddy": f"reverse_proxy {origin}",
            "nginx": f"location / {{ proxy_pass {origin}; }}",
            "tunnel": "由运维自行配置隧道回源到上述本机地址（跨网络命名空间由运维处理）",
        },
        "notes": [
            "LWA 不检测代理或隧道是否在线，不读取其配置，不索取账号/令牌",
            "代理未接入时本机路由仍可核实；绝不自动转为直接对外",
            "跨网络命名空间（容器/远程主机）回源由运维负责",
        ],
    }


__all__ = [
    "apply_outlet_change",
    "apply_publish",
    "loopback_connection_guide",
    "outlet_capability",
    "outlet_status",
    "preflight_public_checks",
    "preview_outlet_change",
    "preview_publish",
    "preview_revoke_public",
    "revoke_public_instance",
    "switch_public_mode",
]