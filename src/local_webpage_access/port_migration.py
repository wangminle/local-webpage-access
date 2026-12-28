"""P03：端口收敛迁移的只读预览。

只读取配置、路由清单、registry、容器映射、保留账本和监听快照，输出逐项
「保留 / 换号 / 冲突 / 归属未明」分类、新旧链接对照、容量与阻断原因，以及
可重放的摘要（digest）。本模块**不写入**任何文件、数据库或运行状态；实际
迁移执行（P06）必须在执行前重新计算预览并校验摘要。

目标固定端口与动态池（第 2 节）：
* 本机管理后端 17800（仅回环恢复通道）；
* HTTPS 网页 17843；HTTP 分享 17880；管理 HTTPS 17943；
* 动态池 18000~18999（含首尾 1000 个），后端与受限专口共享。
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import yaml

from local_webpage_access.config import (
    MANAGER_PORT_DEFAULT,
    NEW_GATEWAY_TLS_PORT,
    NEW_HTTP_SHARE_PORT,
    NEW_MANAGER_PORT,
    NEW_MANAGER_TLS_PORT,
    NEW_PORT_POOL_END,
    NEW_PORT_POOL_START,
    Config,
    http_share_port,
    load_config,
)
from local_webpage_access.ports import format_http_host
from local_webpage_access.visibility_policy import digest_payload
from local_webpage_access.visibility_routes import (
    _PRIVATE_PORT_META_KEY,
    _private_entry_purpose,
    _private_mapping_family,
    _private_port_family,
)

PREVIEW_VERSION = 1
_SHARE_SCOPE_META_PREFIX = "visibility_http_share_scopes:"
# 分类
KEEP = "retain"
RENUMBER = "renumber"
CONFLICT = "conflict"
UNKNOWN_OWNER = "unknown_owner"


def _sqlite_readonly_uri(path: Path) -> str:
    """无副作用只读 URI：无 WAL/journal 时用 immutable，避免创建旁路文件。"""
    wal = path.with_name(path.name + "-wal")
    journal = path.with_name(path.name + "-journal")
    has_sidecar = any(p.is_file() and p.stat().st_size > 0 for p in (wal, journal))
    base = f"{path.resolve().as_uri()}?mode=ro"
    return base if has_sidecar else base + "&immutable=1"


def _connect_ro(path: Path) -> sqlite3.Connection | None:
    if not path.is_file():
        return None
    conn = sqlite3.connect(_sqlite_readonly_uri(path), uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def _read_registry(workspace: Any) -> dict[str, Any]:
    """只读读取工作区数据库；不改 schema、不建 WAL。"""
    db_path = Path(getattr(workspace, "db_path", Path(workspace.root) / "registry" / "local-web.db"))
    snapshot: dict[str, Any] = {
        "available": False,
        "error": None,
        "instances": [],
        "containers": [],
        "static_sites": [],
        "ports": [],
        "identities": [],
        "grants": [],
        "reservations": [],
        "private_mapping_raw": None,
        "workspace_id": None,
        "share_scopes_meta": {},
    }
    if not db_path.is_file():
        snapshot["error"] = "registry_missing"
        return snapshot
    try:
        conn = _connect_ro(db_path)
        if conn is None:
            snapshot["error"] = "registry_missing"
            return snapshot
        try:
            tables = {
                str(row[0])
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "instances" not in tables:
                snapshot["error"] = "registry_unreadable: 缺少 instances 表"
                return snapshot

            def rows(sql: str) -> list[dict[str, Any]]:
                try:
                    return [dict(r) for r in conn.execute(sql).fetchall()]
                except sqlite3.Error:
                    return []

            snapshot["instances"] = rows("SELECT * FROM instances ORDER BY created_at ASC, id ASC")
            snapshot["containers"] = rows("SELECT * FROM containers ORDER BY instance_id ASC")
            snapshot["static_sites"] = rows("SELECT * FROM static_sites ORDER BY instance_id ASC")
            snapshot["ports"] = rows("SELECT port, instance_id, status FROM ports ORDER BY port ASC")
            snapshot["identities"] = rows(
                "SELECT instance_id, identity, policy_revision, route_version, state, "
                "private_scope_json FROM visibility_identities ORDER BY instance_id ASC"
            )
            snapshot["grants"] = rows(
                "SELECT * FROM visibility_grants WHERE status IN ('pending','active','revoking') "
                "ORDER BY instance_id, scope, grant_id"
            )
            snapshot["reservations"] = rows(
                "SELECT * FROM visibility_reservations WHERE state = 'reserved' "
                "ORDER BY port, address_family, listen_host, alias"
            )
            meta = rows("SELECT key, value FROM workspace_meta ORDER BY key")
            for item in meta:
                key = str(item.get("key") or "")
                if key == _PRIVATE_PORT_META_KEY:
                    snapshot["private_mapping_raw"] = item.get("value")
                elif key == "workspace_id":
                    snapshot["workspace_id"] = item.get("value")
                elif key.startswith(_SHARE_SCOPE_META_PREFIX):
                    snapshot["share_scopes_meta"][key[len(_SHARE_SCOPE_META_PREFIX) :]] = item.get(
                        "value"
                    )
            snapshot["available"] = True
        finally:
            conn.close()
    except sqlite3.Error as exc:
        snapshot["error"] = f"registry_unreadable: {exc}"
    return snapshot


def _read_host_reservations() -> tuple[list[dict[str, Any]], str | None]:
    """只读读取主机级保留账本；文件不存在时不创建。"""
    from local_webpage_access.visibility_store import host_ledger_path

    path = host_ledger_path()
    if not path.is_file():
        return [], None
    try:
        conn = _connect_ro(path)
        if conn is None:
            return [], None
        try:
            if not _table_exists(conn, "host_visibility_reservations"):
                return [], None
            return (
                [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM host_visibility_reservations WHERE state = 'reserved' "
                        "ORDER BY port, address_family, listen_host, alias"
                    ).fetchall()
                ],
                None,
            )
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return [], f"host_ledger_unreadable: {exc}"


def _parse_private_mapping(raw: Any) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    entries: list[dict[str, Any]] = []
    for key, value in data.items():
        if not isinstance(key, str):
            continue
        if isinstance(value, int) and not isinstance(value, bool):
            item: dict[str, Any] = {"port": value}
        elif isinstance(value, dict):
            item = dict(value)
        else:
            continue
        port = item.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            continue
        purpose = _private_entry_purpose(key, item)
        family = _private_mapping_family(item)
        entries.append(
            {
                "key": key,
                "port": port,
                "instance_id": str(item.get("instance_id") or ""),
                "instance_identity": str(item.get("instance_identity") or ""),
                "scope": str(item.get("scope") or ""),
                "address_family": family,
                "listen_host": str(item.get("listen_host") or ""),
                "purpose": purpose or "legacy_unscoped",
                "explicit_purpose": purpose,
                "legacy_key": purpose == "",
            }
        )
    entries.sort(key=lambda e: (e["port"], e["key"]))
    return entries


def _detect_listeners_lsof() -> list[dict[str, Any]]:
    """best-effort 用 lsof 读取 TCP LISTEN 快照；不可用返回空列表。"""
    if shutil.which("lsof") is None:
        return []
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode not in (0, 1):
        return []
    results: list[dict[str, Any]] = []
    pid: int | None = None
    command = ""
    for line in proc.stdout.splitlines():
        if line.startswith("p"):
            try:
                pid = int(line[1:])
            except ValueError:
                pid = None
        elif line.startswith("c"):
            command = line[1:]
        elif line.startswith("n"):
            name = line[1:].strip()
            if ":" not in name:
                continue
            host_raw, _, port_raw = name.rpartition(":")
            try:
                port = int(port_raw)
            except ValueError:
                continue
            host = host_raw.strip()
            if host.startswith("["):
                host = host.strip("[]")
            if host in ("*", ""):
                host = "0.0.0.0" if ":" not in host_raw else "::"
            results.append(
                {
                    "host": host,
                    "port": port,
                    "pid": pid,
                    "process": command,
                    "address_family": "ipv6" if ":" in host else "ipv4",
                }
            )
    results.sort(key=lambda r: (int(r["port"]), str(r["host"]), str(r.get("pid") or "")))
    return results


def _parse_compose_port_entry(entry: Any) -> tuple[int | None, int | None]:
    """解析 compose ``ports`` 条目，返回 ``(宿主机端口, 容器端口)``。

    支持短语法 ``CONTAINER`` / ``HOST:CONTAINER`` / ``IP:HOST:CONTAINER``
    （含 ``[::1]`` 形式与 ``/tcp``、``/udp`` 后缀）及长语法
    ``{target, published}``；端口范围等无法解析的形式返回 ``None``。
    """
    if isinstance(entry, dict):
        target = entry.get("target")
        published = entry.get("published")

        def _to_int(value: Any) -> int | None:
            if isinstance(value, bool):
                return None
            if isinstance(value, int):
                return value
            text = str(value).strip() if value is not None else ""
            return int(text) if text.isdigit() else None

        return _to_int(published), _to_int(target)
    text = str(entry).strip()
    if not text:
        return None, None
    text = text.split("/", 1)[0]
    if text.startswith("["):
        _, _, rest = text.partition("]:")
        parts = rest.split(":") if rest else []
    else:
        parts = text.split(":")

    def _port(value: str) -> int | None:
        value = value.strip()
        return int(value) if value.isdigit() else None

    if len(parts) == 1:
        return None, _port(parts[0])
    if len(parts) == 2:
        return _port(parts[0]), _port(parts[1])
    if len(parts) >= 3:
        return _port(parts[-2]), _port(parts[-1])
    return None, None


def _parse_compose_mappings(
    workspace: Any,
    instances: list[dict[str, Any]],
    containers: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """读取实例 compose 端口映射（只读）；不可解析时保留原行并标注。"""
    root = Path(workspace.root)
    container_by_id = {str(c.get("instance_id") or ""): c for c in containers}
    mappings: list[dict[str, Any]] = []
    for inst in instances:
        iid = str(inst.get("id") or "")
        if not iid:
            continue
        compose_path = root / "apps" / iid / "docker" / "compose.yaml"
        container = container_by_id.get(iid) or {}
        host_port = container.get("host_port")
        internal_port = container.get("internal_port")
        if compose_path.is_file():
            try:
                data = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError) as exc:
                mappings.append(
                    {
                        "instance_id": iid,
                        "path": str(compose_path),
                        "raw": None,
                        "hostPort": host_port,
                        "containerPort": internal_port,
                        "parsed": False,
                        "error": str(exc),
                    }
                )
                continue
            services = data.get("services") if isinstance(data, dict) else None
            if isinstance(services, dict):
                for service_name, service in sorted(services.items()):
                    ports = service.get("ports") if isinstance(service, dict) else None
                    if not isinstance(ports, list):
                        continue
                    for entry in ports:
                        raw = str(entry)
                        compose_host, compose_container = _parse_compose_port_entry(entry)
                        mappings.append(
                            {
                                "instance_id": iid,
                                "service": service_name,
                                "path": str(compose_path),
                                "raw": raw,
                                # compose 中声明的宿主机端口优先；无法解析/未发布时回退登记值。
                                "hostPort": (
                                    compose_host if compose_host is not None else host_port
                                ),
                                "registryHostPort": host_port,
                                "containerPort": (
                                    compose_container
                                    if compose_container is not None
                                    else internal_port
                                ),
                                "parsed": True,
                                "error": None,
                            }
                        )
        elif host_port is not None:
            mappings.append(
                {
                    "instance_id": iid,
                    "path": str(compose_path),
                    "raw": None,
                    "hostPort": host_port,
                    "containerPort": internal_port,
                    "parsed": False,
                    "error": "compose_missing",
                }
            )
    mappings.sort(key=lambda m: (m["instance_id"], m.get("service") or "", str(m.get("raw") or "")))
    return mappings


def _load_route_entries(workspace: Any) -> tuple[list[dict[str, Any]], str | None]:
    from local_webpage_access.visibility_routes import load_route_manifest

    path = Path(workspace.root) / "static-gateway" / "visibility-routes.json"
    if not path.is_file():
        return [], None
    try:
        plan = load_route_manifest(workspace)
    except Exception as exc:  # noqa: BLE001 — 清单损坏按阻断报告
        return [], f"route_manifest_unreadable: {exc}"
    if plan is None:
        return [], "route_manifest_unreadable"
    entries = [route.canonical() for route in plan.routes]
    entries.sort(
        key=lambda r: (
            str(r.get("scope")),
            str(r.get("access_mode")),
            str(r.get("listen_host")),
            int(r.get("listen_port") or 0),
            str(r.get("instance_id") or ""),
            tuple(r.get("aliases") or ()),
        )
    )
    return entries, None


def _target_url(
    scheme: str,
    host: str,
    port: int,
    path: str,
) -> str:
    host_text = format_http_host(host)
    default = 443 if scheme == "https" else 80
    port_part = "" if port == default else f":{port}"
    return f"{scheme}://{host_text}{port_part}{path}"


def _route_path(route: dict[str, Any]) -> str:
    aliases = route.get("aliases") or []
    if aliases:
        return f"/{aliases[0]}/"
    prefix = str(route.get("path_prefix") or "/")
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    if len(prefix) > 1 and not prefix.endswith("/"):
        prefix += "/"
    return prefix


def preview_port_migration(
    workspace: Any,
    config: Config | None = None,
    *,
    listeners: list[dict[str, Any]] | None = None,
    host_reservations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """生成只读端口收敛迁移预览；重复调用在输入不变时返回同一摘要。"""
    root = Path(getattr(workspace, "root", workspace))
    cfg = config if config is not None else load_config(workspace)
    target_start, target_end = NEW_PORT_POOL_START, NEW_PORT_POOL_END
    target_pool = range(target_start, target_end + 1)

    blockers: list[str] = []
    warnings: list[str] = []

    registry = _read_registry(workspace)
    if registry.get("error"):
        if str(registry["error"]).startswith("registry_unreadable"):
            blockers.append(str(registry["error"]))
        else:
            warnings.append(str(registry["error"]))
    if host_reservations is None:
        host_reservations, host_error = _read_host_reservations()
        if host_error:
            blockers.append(host_error)
    if listeners is None:
        listeners = _detect_listeners_lsof()
    listener_port_numbers = {int(item.get("port") or 0) for item in listeners}
    routes, route_error = _load_route_entries(workspace)
    if route_error:
        blockers.append(route_error)

    instances = list(registry.get("instances") or [])
    containers = list(registry.get("containers") or [])
    static_sites = list(registry.get("static_sites") or [])
    identity_by_id = {
        str(i.get("instance_id") or ""): str(i.get("identity") or "")
        for i in registry.get("identities") or []
    }
    workspace_id = str(registry.get("workspace_id") or "")
    dedicated = _parse_private_mapping(registry.get("private_mapping_raw"))
    compose_mappings = _parse_compose_mappings(workspace, instances, containers)

    # ---- 配置与旧全量明文 ------------------------------------------------
    visibility = getattr(cfg, "visibility", None)
    new_model = visibility is not None
    gateway_tls = str(getattr(cfg, "gatewayTls", "off") or "off")
    share_port_current = http_share_port(cfg)
    old_model_plain = (not new_model) and (
        (
            gateway_tls != "internal"
            and getattr(cfg, "staticGatewayPort", None) is not None
        )
        or getattr(cfg, "gatewayPlainPort", None) is not None
    )
    legacy_plaintext_detected = old_model_plain or (
        new_model
        and gateway_tls != "internal"
        and getattr(cfg, "gatewayPlainPort", None) is not None
    )
    # 旧模型全量明文：staticGatewayPort 是全体别名明文入口，不推断为逐实例分享。
    legacy_plaintext = {
        "detected": bool(legacy_plaintext_detected),
        "source": (
            "config.staticGatewayPort（旧模型全量明文别名入口）"
            if not new_model
            else "config.gatewayPlainPort（明文入口）"
            if getattr(cfg, "gatewayPlainPort", None) is not None
            else None
        ),
        "port": None if not legacy_plaintext_detected else share_port_current,
        "becomesShareAuthorization": False,
        "action": "requires_explicit_choice" if legacy_plaintext_detected else None,
    }
    if legacy_plaintext_detected:
        warnings.append(
            "检测到旧模型全量明文入口：预览不会把它转换为逐实例 HTTP 分享授权，"
            "迁移前需明确选择关闭或逐实例重新确认"
        )

    # ---- 各实例后端端口与专口 -------------------------------------------
    container_by_id = {str(c.get("instance_id") or ""): c for c in containers}
    static_by_id = {str(s.get("instance_id") or ""): s for s in static_sites}
    backend_port_by_instance: dict[str, int] = {}
    for inst in instances:
        iid = str(inst.get("id") or "")
        if not iid:
            continue
        container = container_by_id.get(iid) or {}
        static = static_by_id.get(iid) or {}
        host_port = container.get("host_port") or static.get("host_port")
        if host_port is None:
            manifest_path = root / "apps" / iid / "local-web.json"
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                static_cfg = manifest.get("static") if isinstance(manifest, dict) else None
                host_port = (static_cfg or {}).get("hostPort")
            except (OSError, ValueError, TypeError):
                host_port = None
        if isinstance(host_port, int) and not isinstance(host_port, bool):
            backend_port_by_instance[iid] = host_port

    dedicated_by_instance: dict[str, list[dict[str, Any]]] = {}
    for entry in dedicated:
        dedicated_by_instance.setdefault(entry["instance_id"], []).append(entry)

    registered_ports = list(registry.get("ports") or [])
    port_owner_map: dict[int, set[str]] = {}
    for row in registered_ports:
        port = int(row.get("port") or 0)
        iid = str(row.get("instance_id") or "")
        if port > 0:
            port_owner_map.setdefault(port, set()).add(iid)

    items: list[dict[str, Any]] = []

    def add_item(item: dict[str, Any]) -> dict[str, Any]:
        item.setdefault("classification", KEEP)
        item.setdefault("targetPort", item.get("currentPort"))
        item.setdefault("reason", None)
        item.setdefault("blocked", False)
        items.append(item)
        return item

    # 固定端口：管理后端、HTTPS 网关、管理 HTTPS、HTTP 分享
    fixed_specs = [
        ("manager", "managerPort", int(getattr(cfg, "managerPort", MANAGER_PORT_DEFAULT)), NEW_MANAGER_PORT, "本机管理后端（仅回环恢复通道）"),
        ("gateway_https", "gatewayTlsPort", int(getattr(cfg, "gatewayTlsPort", 8443)), NEW_GATEWAY_TLS_PORT, "HTTPS 网页入口"),
        ("manager_https", "managerTlsPort", int(getattr(cfg, "managerTlsPort", 9443)), NEW_MANAGER_TLS_PORT, "管理 HTTPS 入口"),
        ("http_share", "staticGatewayPort/gatewayPlainPort", share_port_current, NEW_HTTP_SHARE_PORT, "HTTP 网页分享入口"),
    ]
    fixed_items: dict[str, dict[str, Any]] = {}
    for name, source_key, current, target, label in fixed_specs:
        if current is None:
            # HTTP 分享入口被禁用：不分配目标端口，也不因未启用而监听。
            item = add_item(
                {
                    "id": f"fixed:{name}",
                    "kind": "fixed_port",
                    "name": name,
                    "label": label,
                    "source": source_key,
                    "currentPort": None,
                    "targetPort": None,
                    "classification": KEEP,
                    "reason": "入口禁用（未配置端口）",
                }
            )
            fixed_items[name] = item
            continue
        same = int(current) == int(target)
        item = add_item(
            {
                "id": f"fixed:{name}",
                "kind": "fixed_port",
                "name": name,
                "label": label,
                "source": source_key,
                "currentPort": int(current),
                "targetPort": int(target),
                "classification": KEEP if same else RENUMBER,
                "reason": "目标一致" if same else f"收敛到固定端口 {target}",
                "restart_required": (not same),
            }
        )
        fixed_items[name] = item
        if not same and (
            int(target) in listener_port_numbers
            or any(
                int(r.get("port") or 0) == int(target)
                and str(r.get("workspace_id") or "") == workspace_id
                for r in (registry.get("reservations") or [])
            )
            # 其他工作区的主机账本保留同样占用目标固定端口。
            or any(
                int(r.get("port") or 0) == int(target)
                and str(r.get("workspace_id") or "") != workspace_id
                for r in (host_reservations or [])
            )
        ):
            item["classification"] = CONFLICT
            item["blocked"] = True
            item["reason"] = f"目标固定端口 {target} 已被监听或保留，无法切换"
            blockers.append(f"target_occupied: {name} 目标端口 {target} 已被占用")

    # 后端端口项（按实例）
    backend_items: dict[str, dict[str, Any]] = {}
    seen_backend_ports: dict[int, list[str]] = {}
    for iid, port in sorted(backend_port_by_instance.items()):
        if port <= 0:
            continue
        seen_backend_ports.setdefault(port, []).append(iid)
        item = add_item(
            {
                "id": f"backend:{iid}",
                "kind": "backend",
                "instance_id": iid,
                "instance_identity": identity_by_id.get(iid, ""),
                "currentPort": int(port),
                "sources": ["registry"],
            }
        )
        backend_items[iid] = item
    for port, owners in sorted(seen_backend_ports.items()):
        if len(owners) > 1:
            for iid in owners:
                backend_items[iid]["classification"] = CONFLICT
                backend_items[iid]["blocked"] = True
                backend_items[iid]["reason"] = f"多个实例共用后端端口 {port}: {', '.join(sorted(owners))}"
            blockers.append(f"port_conflict: 后端端口 {port} 被多个实例登记")

    # 专口项（按实例身份、范围、地址族、用途逐项）
    dedicated_items: dict[str, dict[str, Any]] = {}
    for entry in dedicated:
        item = add_item(
            {
                "id": f"dedicated:{entry['key']}",
                "kind": "private_dedicated",
                "instance_id": entry["instance_id"],
                "instance_identity": entry["instance_identity"],
                "scope": entry["scope"],
                "address_family": entry["address_family"],
                "listen_host": entry["listen_host"],
                "purpose": entry["purpose"],
                "legacyKey": bool(entry["legacy_key"]),
                "mappingKey": entry["key"],
                "currentPort": int(entry["port"]),
                "sources": ["workspace_meta:visibility_private_gateway_ports"],
            }
        )
        dedicated_items[entry["key"]] = item
        if entry["legacy_key"]:
            item["reason"] = "无用途旧键：仅按原主入口兼容语义处理，不自动转为 HTTP 分享授权"

    # registry ports 未归属到后端/专口：视为未明用途登记
    accounted_ports = set(backend_port_by_instance.values()) | {
        int(d["port"]) for d in dedicated
    }
    for row in registered_ports:
        port = int(row.get("port") or 0)
        iid = str(row.get("instance_id") or "")
        if port <= 0 or port in accounted_ports:
            continue
        owner_unknown = len(port_owner_map.get(port, set())) > 1 or not iid
        item = add_item(
            {
                "id": f"registered:{port}:{iid}",
                "kind": "registered_port",
                "instance_id": iid,
                "instance_ports": sorted(port_owner_map.get(port, set())),
                "currentPort": port,
                "sources": ["registry.ports"],
                "classification": UNKNOWN_OWNER if owner_unknown else KEEP,
            }
        )
        if owner_unknown:
            item["blocked"] = True
            item["reason"] = "端口登记归属不唯一或缺少实例"
            blockers.append(f"unknown_owner: 登记端口 {port} 归属未明")

    # ---- 目标池容量与候选分配 -------------------------------------------
    occupied_target: dict[int, str] = {}
    for iid, item in backend_items.items():
        port = int(item["currentPort"])
        if port in target_pool:
            item["targetPort"] = port
            occupied_target.setdefault(port, f"backend:{iid}")
    for item in dedicated_items.values():
        port = int(item["currentPort"])
        if port in target_pool:
            item["targetPort"] = port
            occupied_target.setdefault(port, f"dedicated:{item['instance_id']}:{item.get('scope')}:{item.get('address_family')}:{item.get('purpose')}")
    # 其他工作区/主机保留（含本工作区已释放外保留）均计入占用，不随本预览释放
    other_reservations: list[dict[str, Any]] = []
    own_reservations: list[dict[str, Any]] = []
    for res in host_reservations or []:
        port = int(res.get("port") or 0)
        res_workspace = str(res.get("workspace_id") or "")
        is_own = bool(workspace_id) and res_workspace == workspace_id
        entry = {
            "port": port,
            "address_family": str(res.get("address_family") or ""),
            "listen_host": str(res.get("listen_host") or ""),
            "workspace_id": res_workspace,
            "instance_id": str(res.get("instance_id") or ""),
            "instance_identity": str(res.get("instance_identity") or ""),
            "purpose": str(res.get("purpose") or ""),
            "alias": str(res.get("alias") or ""),
            "mine": is_own,
        }
        (own_reservations if is_own else other_reservations).append(entry)
        if port in target_pool:
            occupied_target.setdefault(port, f"reservation:{res_workspace}:{entry['instance_id']}")
    # 本工作区池内保留端口与另一工作区主机保留撞号：不能静默保留，标记冲突。
    other_reserved_by_port: dict[int, list[dict[str, Any]]] = {}
    for res in other_reservations:
        other_reserved_by_port.setdefault(int(res["port"]), []).append(res)
    for item in items:
        if item.get("kind") not in ("backend", "private_dedicated"):
            continue
        port = int(item.get("currentPort") or 0)
        clashes = other_reserved_by_port.get(port) if port in target_pool else None
        if not clashes:
            continue
        owners = ", ".join(
            sorted({str(c.get("workspace_id") or "?") for c in clashes})
        )
        item["classification"] = CONFLICT
        item["blocked"] = True
        item["reason"] = f"端口 {port} 已被其他工作区主机保留占用（{owners}）"
        blockers.append(
            f"port_conflict: 池内端口 {port} 与其他工作区主机保留冲突（{owners}）"
        )
    for res in registry.get("reservations") or []:
        port = int(res.get("port") or 0)
        if port in target_pool:
            occupied_target.setdefault(port, f"workspace_reservation:{res.get('instance_id')}")
    # 监听占用：属于本工作区保留项（retain）的端口不视为冲突；其余池内监听归属未明
    own_retained_ports = set(occupied_target)
    for listener in listeners:
        port = int(listener.get("port") or 0)
        host = str(listener.get("host") or "")
        if port <= 0:
            continue
        if port in target_pool:
            if port not in own_retained_ports:
                add_item(
                    {
                        "id": f"listener:{host}:{port}",
                        "kind": "listener",
                        "listen_host": host,
                        "address_family": str(listener.get("address_family") or _private_port_family(host)),
                        "currentPort": port,
                        "targetPort": None,
                        "classification": UNKNOWN_OWNER,
                        "blocked": True,
                        "reason": "目标池内存在未被本工作区账本/保留记录归属的监听",
                        "sources": ["listener_snapshot"],
                        "pid": listener.get("pid"),
                        "process": listener.get("process"),
                    }
                )
                blockers.append(f"unknown_owner: 目标池端口 {host}:{port} 有监听但归属未明")
                # 归属未明的外部监听同样占用目标端口：候选分配不得选中。
                occupied_target.setdefault(port, f"listener:unknown:{host}:{port}")
            else:
                occupied_target.setdefault(port, "listener:retained")

    # 后端/专口在目标池外（含 19000、19999、池外自定义）需要换号
    renumber_items = [
        item
        for item in items
        if item["kind"] in ("backend", "private_dedicated")
        and item["classification"] not in (CONFLICT, UNKNOWN_OWNER)
        and item["currentPort"] is not None
        and int(item["currentPort"]) not in target_pool
    ]
    for item in renumber_items:
        item["classification"] = RENUMBER
        item["reason"] = f"当前端口 {item['currentPort']} 越出新池，需要换号到 {target_start}~{target_end}"
        item["targetPort"] = None

    # 确定性候选：按工作区/身份/范围/地址族/用途/端口排序，禁止按实例名合并
    def _candidate_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
        return (
            str(item.get("instance_id") or ""),
            str(item.get("instance_identity") or ""),
            str(item.get("kind") or ""),
            str(item.get("scope") or ""),
            str(item.get("address_family") or ""),
            str(item.get("purpose") or ""),
            int(item.get("currentPort") or 0),
            str(item.get("id") or ""),
        )

    # 分配循环会把计划新分配的端口写入 occupied_target；"原保留数"必须在此之前统计。
    retained_in_pool = len([p for p in occupied_target if p in target_pool])
    available = [p for p in target_pool if p not in occupied_target]
    for item in sorted(renumber_items, key=_candidate_sort_key):
        if available:
            chosen = available.pop(0)
            item["targetPort"] = chosen
            occupied_target[chosen] = str(item["id"])
        else:
            item["classification"] = CONFLICT
            item["blocked"] = True
            item["targetPort"] = None
            item["reason"] = "端口池容量不足，无法为越界对象分配新端口"
            blockers.append(
                f"capacity_insufficient: {item['id']} 无法在 {target_start}~{target_end} 内分配"
            )

    # 同实例跨范围/地址族/用途若落到同号仍需报冲突（防御性校验）
    target_ports_by_item: dict[int, list[str]] = {}
    for item in items:
        if item.get("targetPort") is not None and item["kind"] in (
            "backend",
            "private_dedicated",
        ):
            target_ports_by_item.setdefault(int(item["targetPort"]), []).append(item["id"])
    for port, ids in sorted(target_ports_by_item.items()):
        if len(ids) > 1:
            for item_id in ids:
                item = next(i for i in items if i["id"] == item_id)
                item["classification"] = CONFLICT
                item["blocked"] = True
                item["reason"] = f"多个对象选中同一目标端口 {port}"
            blockers.append(f"port_conflict: 目标端口 {port} 被多个对象重复分配")

    # ---- 新旧链接 --------------------------------------------------------
    # 专口当前端口 -> 目标端口（仅按实例+范围+地址族+用途匹配，不按实例名合并）
    dedicated_target_by_key: dict[tuple[str, str, str, int], int] = {}
    for item in dedicated_items.values():
        if item.get("targetPort") is not None:
            dedicated_target_by_key[
                (
                    str(item.get("instance_id") or ""),
                    str(item.get("scope") or ""),
                    str(item.get("address_family") or ""),
                    int(item.get("currentPort") or 0),
                )
            ] = int(item["targetPort"])

    share_meta_early = registry.get("share_scopes_meta") or {}

    def _explicit_share_scopes(route: dict[str, Any]) -> list[str]:
        """路由所属实例身份的逐实例 HTTP 分享显式授权范围（与 shares 判定同源）。"""
        iid_local = str(route.get("instance_id") or "")
        identity_local = str(route.get("instance_identity") or identity_by_id.get(iid_local, ""))
        raw = share_meta_early.get(identity_local)
        if not raw:
            return []
        try:
            parsed = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            return []
        return [str(x) for x in parsed] if isinstance(parsed, list) else []

    def map_route_target(route: dict[str, Any]) -> tuple[int | None, str]:
        scope = str(route.get("scope") or "")
        protocol = str(route.get("protocol") or "http")
        port = int(route.get("listen_port") or 0)
        iid = str(route.get("instance_id") or "")
        if scope == "public":
            return port, "独立公网授权端口不变"
        if scope == "management":
            if protocol == "http":
                return None, "远程管理明文路由必须继续报错"
            if port == NEW_MANAGER_TLS_PORT:
                return port, "已是目标管理 HTTPS 端口"
            return NEW_MANAGER_TLS_PORT, f"管理 HTTPS 收敛到 {NEW_MANAGER_TLS_PORT}"
        if scope == "private":
            family = str(route.get("address_family") or "ipv4")
            aliases = route.get("aliases") or []
            if aliases:
                if protocol == "https":
                    if port == NEW_GATEWAY_TLS_PORT:
                        return port, "已是目标 HTTPS 共享入口"
                    return NEW_GATEWAY_TLS_PORT, f"HTTPS 共享别名入口收敛到 {NEW_GATEWAY_TLS_PORT}"
                # HTTP 共享路径：仅保留显式分享，旧全量明文不自动转为分享
                if item_is_legacy_plain(route):
                    return None, "旧全量明文不自动转为 HTTP 分享授权，需重新确认"
                if share_port_current is None:
                    return None, "HTTP 分享入口已禁用（未配置端口），明文入口关闭"
                if not _explicit_share_scopes(route):
                    # 与 shares 结论保持一致：无逐实例显式授权即关闭，不宣称迁移。
                    return None, "当前无逐实例 HTTP 分享授权，HTTP 入口关闭"
                return NEW_HTTP_SHARE_PORT, f"HTTP 分享共享入口收敛到 {NEW_HTTP_SHARE_PORT}"
            # 根路径专口：按实例身份、范围、地址族、用途匹配
            # 优先匹配当前端口对应的专口项（可能是 share_http 专口）
            for item in dedicated_items.values():
                if (
                    str(item.get("instance_id") or "") == iid
                    and str(item.get("scope") or "")
                    == str(route.get("access_mode") or "")
                    and str(item.get("address_family") or "") == family
                    and int(item.get("currentPort") or 0) == port
                    and item.get("targetPort") is not None
                ):
                    return int(item["targetPort"]), "根路径专口按用途与地址族映射"
            if port == NEW_GATEWAY_TLS_PORT or port == NEW_HTTP_SHARE_PORT:
                return port, "固定共享端口"
            return port, "无匹配专口映射，保留原端口待复核"
        if scope == "local":
            if iid in backend_items and int(backend_items[iid].get("targetPort") or port) != port:
                return int(backend_items[iid]["targetPort"]), "回环静态/后端端口随实例换号"
            return port, "本机回环入口"
        return port, "保留"

    def item_is_legacy_plain(route: dict[str, Any]) -> bool:
        return bool(legacy_plaintext_detected) and str(route.get("protocol") or "") == "http"

    links: list[dict[str, Any]] = []
    for route in routes:
        scope = str(route.get("scope") or "")
        protocol = str(route.get("protocol") or "http")
        host = str(route.get("listen_host") or "127.0.0.1")
        old_port = int(route.get("listen_port") or 0)
        new_port, note = map_route_target(route)
        path = _route_path(route)
        old_url = _target_url(protocol, host, old_port, path) if old_port else None
        new_url = _target_url(protocol, host, new_port, path) if new_port else None
        status = (
            "retain"
            if new_port == old_port
            else "renumber"
            if new_port is not None
            else "closed_or_reconfirm"
        )
        if scope == "management" and protocol == "http":
            status = CONFLICT
            blockers.append(
                f"plaintext_management_route: 管理路由 {host}:{old_port}{path} 使用明文协议"
            )
        links.append(
            {
                "kind": "alias" if route.get("aliases") else "root",
                "scope": scope,
                "access_mode": str(route.get("access_mode") or ""),
                "protocol": protocol,
                "address_family": str(route.get("address_family") or _private_port_family(host)),
                "listen_host": host,
                "path": path,
                "instance_id": route.get("instance_id"),
                "instance_identity": route.get("instance_identity"),
                "aliases": list(route.get("aliases") or []),
                "oldPort": old_port,
                "newPort": new_port,
                "oldUrl": old_url,
                "newUrl": new_url,
                "status": status,
                "note": note,
                "bookmarkImpact": (
                    "unchanged"
                    if status == "retain"
                    else "update_required"
                    if status == "renumber"
                    else "must_reconfirm_or_invalidated"
                ),
                "proxyDependencies": (
                    ["外部反向代理/书签若引用旧端口需同步更新"]
                    if status == "renumber" and scope != "public"
                    else []
                ),
            }
        )
    links.sort(
        key=lambda link: (
            str(link.get("scope")),
            str(link.get("protocol")),
            str(link.get("listen_host")),
            str(link.get("path")),
            str(link.get("instance_id") or ""),
            int(link.get("oldPort") or 0),
        )
    )

    # 分享状态（按实例身份列出：保留 / 关闭 / 必须重新确认）
    shares: list[dict[str, Any]] = []
    share_meta = registry.get("share_scopes_meta") or {}
    identity_by_instance = {k: v for k, v in identity_by_id.items()}
    http_routes = [
        r
        for r in routes
        if str(r.get("scope") or "") == "private"
        and str(r.get("protocol") or "") == "http"
    ]
    share_instances: dict[str, dict[str, Any]] = {}
    for route in http_routes:
        iid = str(route.get("instance_id") or "")
        if not iid:
            continue
        entry = share_instances.setdefault(
            iid,
            {
                "instance_id": iid,
                "instance_identity": str(route.get("instance_identity") or identity_by_instance.get(iid, "")),
                "scopes": set(),
                "paths": [],
                "legacyPlaintext": item_is_legacy_plain(route),
            },
        )
        entry["scopes"].add(str(route.get("access_mode") or ""))
        entry["paths"].append(_route_path(route))
    for iid, entry in sorted(share_instances.items()):
        identity = str(entry["instance_identity"])
        explicit_raw = share_meta.get(identity)
        explicit_scopes: list[str] = []
        if explicit_raw:
            try:
                parsed = json.loads(explicit_raw) if isinstance(explicit_raw, str) else explicit_raw
                if isinstance(parsed, list):
                    explicit_scopes = [str(x) for x in parsed]
            except (TypeError, ValueError):
                explicit_scopes = []
        if entry["legacyPlaintext"] and not explicit_scopes:
            status = "reconfirm_required"
            reason = "旧全量明文配置不推导为逐实例 HTTP 分享授权"
        elif share_port_current is None:
            status = "closed"
            reason = "HTTP 分享入口已禁用（未配置端口），HTTP 入口关闭"
        elif explicit_scopes:
            status = "retain"
            reason = "存在逐实例显式分享授权，按最新授权保留"
        else:
            status = "closed"
            reason = "当前无逐实例 HTTP 分享授权，HTTP 入口关闭"
        shares.append(
            {
                "instance_id": iid,
                "instance_identity": identity,
                "scopes": sorted(entry["scopes"]),
                "authorizedScopes": sorted(explicit_scopes),
                "paths": sorted(set(entry["paths"])),
                "status": status,
                "reason": reason,
                "source": "workspace_meta" if explicit_scopes else "route_manifest",
            }
        )

    # 容器映射核对
    container_mapping_items: list[dict[str, Any]] = []
    for mapping in compose_mappings:
        iid = str(mapping.get("instance_id") or "")
        item = backend_items.get(iid)
        current_host = mapping.get("hostPort")
        container_mapping_items.append(
            {
                "instance_id": iid,
                "path": mapping.get("path"),
                "raw": mapping.get("raw"),
                "hostPort": current_host,
                "targetHostPort": item.get("targetPort") if item else current_host,
                "containerPort": mapping.get("containerPort"),
                "needsRemap": bool(
                    item is not None
                    and item.get("targetPort") is not None
                    and current_host is not None
                    and int(item["targetPort"]) != int(current_host)
                ),
                "parsed": mapping.get("parsed"),
                "error": mapping.get("error"),
            }
        )

    # ---- 汇总 ------------------------------------------------------------
    backend_retained = sum(1 for i in backend_items.values() if i["classification"] == KEEP)
    backend_renumber = sum(1 for i in backend_items.values() if i["classification"] == RENUMBER)
    dedicated_retained = sum(1 for i in dedicated_items.values() if i["classification"] == KEEP)
    dedicated_renumber = sum(1 for i in dedicated_items.values() if i["classification"] == RENUMBER)
    alias_links = [
        link
        for link in links
        if link["scope"] == "private"
        and link["protocol"] == "https"
        and link["kind"] == "alias"
    ]
    alias_renumber = sum(1 for link in alias_links if link["status"] == "renumber")
    alias_retained = sum(1 for link in alias_links if link["status"] == "retain")

    restart_objects: list[dict[str, Any]] = []
    for item in items:
        if item.get("kind") == "backend" and item["classification"] == RENUMBER:
            restart_objects.append(
                {
                    "kind": "instance_backend",
                    "instance_id": item.get("instance_id"),
                    "reason": f"后端端口 {item['currentPort']} → {item['targetPort']}",
                    "action": "重建容器端口映射并重启实例后端",
                }
            )
    for item in items:
        if item.get("kind") == "private_dedicated" and item["classification"] == RENUMBER:
            restart_objects.append(
                {
                    "kind": "private_dedicated",
                    "instance_id": item.get("instance_id"),
                    "scope": item.get("scope"),
                    "address_family": item.get("address_family"),
                    "purpose": item.get("purpose"),
                    "reason": f"专口 {item['currentPort']} → {item['targetPort']}",
                    "action": "重载网关路由并核实监听",
                }
            )
    gateway_restart = any(
        fixed_items[name]["classification"] == RENUMBER
        for name in ("gateway_https", "http_share", "manager_https")
    )
    if gateway_restart:
        restart_objects.append(
            {
                "kind": "gateway",
                "reason": "共享入口/管理端口变化，需要重载或重启网关",
                "action": "重载/重启 Caddy 并核实新入口",
            }
        )
    if fixed_items["manager"]["classification"] == RENUMBER:
        restart_objects.append(
            {
                "kind": "manager",
                "reason": "管理后端端口变化",
                "action": "重启管理服务并核实本机回环恢复入口",
            }
        )

    total_target = target_end - target_start + 1
    # 注：occupied_target 已包含新分配目标；retained_in_pool 为分配前原保留数
    remaining_free = max(0, total_target - len(occupied_target))
    capacity = {
        "targetPoolStart": target_start,
        "targetPoolEnd": target_end,
        "total": total_target,
        "occupiedAfterPlan": len(occupied_target),
        "retainedOrReserved": retained_in_pool,
        "renumberNeeded": len(renumber_items),
        "remainingFree": remaining_free,
        "otherWorkspaceReservationsInPool": sorted(
            {int(r["port"]) for r in other_reservations if int(r["port"]) in target_pool}
        ),
        "sufficient": not any(b.startswith("capacity_insufficient") for b in blockers),
    }

    recovery = {
        "localManagerPort": int(fixed_items["manager"].get("targetPort") or NEW_MANAGER_PORT),
        "localManagerUrl": f"http://127.0.0.1:{int(fixed_items['manager'].get('targetPort') or NEW_MANAGER_PORT)}/",
        "oldManagerUrl": f"http://127.0.0.1:{int(fixed_items['manager'].get('currentPort') or MANAGER_PORT_DEFAULT)}/",
        "note": "管理后端保持仅回环，远程管理失联时使用本机恢复入口",
    }

    # 未授权/旧明文清单
    legacy_plaintext["routes"] = (
        [link for link in links if link["scope"] == "private" and link["protocol"] == "http"]
        if legacy_plaintext_detected
        else []
    )
    # 已授权明文分享（逐实例）
    explicit_share_links = [
        link
        for link in links
        if link["scope"] == "private"
        and link["protocol"] == "http"
        and not legacy_plaintext_detected
    ]

    inventory = {
        "instances": [
            {
                "instance_id": str(i.get("id") or ""),
                "identity": identity_by_id.get(str(i.get("id") or ""), ""),
                "backendPort": backend_port_by_instance.get(str(i.get("id") or "")),
                "dedicatedPorts": [
                    {
                        "port": d["port"],
                        "scope": d["scope"],
                        "address_family": d["address_family"],
                        "purpose": d["purpose"],
                        "legacyKey": d["legacy_key"],
                    }
                    for d in dedicated_by_instance.get(str(i.get("id") or ""), [])
                ],
            }
            for i in sorted(instances, key=lambda r: str(r.get("id") or ""))
        ],
        "routes": routes,
        "listeners": sorted(
            listeners,
            key=lambda listener: (
                int(listener.get("port") or 0),
                str(listener.get("host") or ""),
                str(listener.get("pid") or ""),
            ),
        ),
        "reservations": {
            "workspace": [
                {
                    "port": int(r.get("port") or 0),
                    "instance_id": str(r.get("instance_id") or ""),
                    "scope": str(r.get("scope") or ""),
                    "purpose": str(r.get("purpose") or ""),
                    "state": str(r.get("state") or ""),
                }
                for r in sorted(
                    registry.get("reservations") or [],
                    key=lambda r: (int(r.get("port") or 0), str(r.get("instance_id") or "")),
                )
            ],
            "host": sorted(
                own_reservations + other_reservations,
                key=lambda r: (int(r["port"]), r["workspace_id"], r["instance_id"]),
            ),
        },
        "containerMappings": container_mapping_items,
        "privateDedicated": dedicated,
    }

    summary = {
        "backendRetained": backend_retained,
        "backendRenumber": backend_renumber,
        "dedicatedRetained": dedicated_retained,
        "dedicatedRenumber": dedicated_renumber,
        "httpsAliasRetained": alias_retained,
        "httpsAliasRenumber": alias_renumber,
        "linksTotal": len(links),
        "sharesRetained": sum(1 for s in shares if s["status"] == "retain"),
        "sharesClosed": sum(1 for s in shares if s["status"] == "closed"),
        "sharesReconfirm": sum(1 for s in shares if s["status"] == "reconfirm_required"),
        "legacyPlaintextDetected": legacy_plaintext_detected,
        "blocked": bool(blockers),
    }

    payload: dict[str, Any] = {
        "previewVersion": PREVIEW_VERSION,
        "readOnly": True,
        "workspace": str(root),
        "workspaceId": workspace_id,
        "model": "visibility-v1" if new_model else "legacy",
        "config": {
            "path": str(getattr(workspace, "config_path", root / "local-web.yml")),
            "model": "visibility-v1" if new_model else "legacy",
            "gatewayTls": gateway_tls,
            "staticGateway": str(getattr(cfg, "staticGateway", "caddy") or "caddy"),
            "fixedPorts": {
                "manager": fixed_items["manager"],
                "gatewayHttps": fixed_items["gateway_https"],
                "gatewayPlain": fixed_items["http_share"],
                "managerHttps": fixed_items["manager_https"],
                "pool": {
                    "currentStart": int(getattr(cfg.portPool, "start", 18000)),
                    "currentEnd": int(getattr(cfg.portPool, "end", 19999)),
                    "targetStart": target_start,
                    "targetEnd": target_end,
                    "targetSize": total_target,
                },
            },
            "legacyPlaintext": legacy_plaintext,
        },
        "inventory": inventory,
        "items": sorted(items, key=lambda i: str(i.get("id") or "")),
        "links": links,
        "shares": shares,
        "legacyPlaintextRoutes": legacy_plaintext["routes"],
        "explicitShareLinks": explicit_share_links,
        "restartObjects": restart_objects,
        "recovery": recovery,
        "capacity": capacity,
        "summary": summary,
        "blockers": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
    }
    payload["digest"] = digest_payload(payload)
    return payload


__all__ = [
    "CONFLICT",
    "KEEP",
    "PREVIEW_VERSION",
    "RENUMBER",
    "UNKNOWN_OWNER",
    "preview_port_migration",
]
