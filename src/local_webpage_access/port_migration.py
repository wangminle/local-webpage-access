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

import contextlib
import ipaddress
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import uuid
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
    listeners, _ok, _err = _detect_listeners_lsof_with_status()
    return listeners


def _detect_listeners_lsof_with_status() -> tuple[list[dict[str, Any]], bool, str | None]:
    """用 lsof 读取 TCP LISTEN 快照，返回 (列表, 探测可用, 错误原因)。"""
    if shutil.which("lsof") is None:
        return [], False, "缺少 lsof 命令"
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pcn"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], False, f"执行 lsof 失败：{exc}"
    if proc.returncode not in (0, 1):
        return [], False, f"lsof 退出码异常（{proc.returncode}）"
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
    return results, True, None


def _detect_listeners_ss_with_status() -> tuple[list[dict[str, Any]], bool, str | None]:
    """Linux 缺 lsof 时回退 ss 读取 TCP LISTEN 快照。"""
    if shutil.which("ss") is None:
        return [], False, "缺少 ss 命令"
    try:
        proc = subprocess.run(
            ["ss", "-H", "-ltnp"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return [], False, f"执行 ss 失败：{exc}"
    if proc.returncode != 0:
        return [], False, f"ss 退出码异常（{proc.returncode}）"
    results: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        local_addr = parts[3]
        if ":" not in local_addr:
            continue
        host_raw, _, port_raw = local_addr.rpartition(":")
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
                "pid": None,
                "process": "",
                "address_family": "ipv6" if ":" in host else "ipv4",
            }
        )
    results.sort(key=lambda r: (int(r["port"]), str(r["host"]), str(r.get("pid") or "")))
    return results, True, None


def _detect_listeners_with_status() -> tuple[list[dict[str, Any]], bool, str | None]:
    """依次尝试 lsof / ss 读取本机监听；全部不可用时显式返回失败，绝不静默跳过。"""
    listeners, ok, err = _detect_listeners_lsof_with_status()
    if ok:
        return listeners, True, None
    ss_listeners, ss_ok, ss_err = _detect_listeners_ss_with_status()
    if ss_ok:
        return ss_listeners, True, None
    return [], False, f"本机监听探测不可用（{err}；{ss_err}）"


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
    listener_probe_available = True
    listener_probe_error: str | None = None
    if listeners is None:
        listeners, listener_probe_available, listener_probe_error = (
            _detect_listeners_with_status()
        )
        if not listener_probe_available:
            reason = listener_probe_error or "缺少 lsof/ss，无法检测本机监听占用"
            warnings.append(f"listener_probe_unavailable: {reason}")
            blockers.append(f"listener_probe_unavailable: {reason}")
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
                and (
                    not str(r.get("workspace_id") or "")
                    or str(r.get("workspace_id") or "") == workspace_id
                )
                for r in (registry.get("reservations") or [])
            )
            # 本工作区或其他工作区的主机账本保留同样占用目标固定端口。
            or any(
                int(r.get("port") or 0) == int(target)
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
    known_instance_ids = {
        str(i.get("id") or "") for i in instances if str(i.get("id") or "")
    }
    dedicated_items: dict[str, dict[str, Any]] = {}
    for entry in dedicated:
        entry_iid = str(entry["instance_id"] or "")
        is_orphan = bool(entry_iid) and entry_iid not in known_instance_ids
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
        if is_orphan:
            item["classification"] = UNKNOWN_OWNER
            item["blocked"] = True
            item["orphan"] = True
            item["targetPort"] = None
            item["reason"] = (
                f"专口映射所属实例 {entry_iid} 已删除（残留映射），禁止纳入换号，"
                f"请先执行 `lwa access release-orphan-port --port {entry['port']}` 清理"
            )
            blockers.append(
                f"orphan_dedicated_port: 专口 {entry['port']} 属于已删除实例 {entry_iid}，"
                f"清理命令 lwa access release-orphan-port --port {entry['port']}"
            )
        elif entry["legacy_key"]:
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
                        "blocked": False,
                        "reason": "目标池内存在未被本工作区账本/保留记录归属的监听，已从候选端口排除（告警，不单独阻断迁移）",
                        "sources": ["listener_snapshot"],
                        "pid": listener.get("pid"),
                        "process": listener.get("process"),
                    }
                )
                warnings.append(
                    f"unknown_owner: 目标池端口 {host}:{port} 有监听但归属未明，已从候选端口排除"
                )
                # 归属未明的外部监听同样占用目标端口：候选分配不得选中，但仅告警不阻断。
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

    share_meta = registry.get("share_scopes_meta") or {}
    active_identities = {
        (item["instance_id"], item["identity"]): item
        for item in registry.get("identities") or []
        if item.get("state") == "active" and item.get("identity")
    }

    def _explicit_share_scopes(iid: str, identity: str) -> list[str]:
        # 链接和分享汇总共用同一判定。孤立元数据不能代替当前实例的私网授权。
        current = active_identities.get((iid, identity))
        if not current:
            return []
        try:
            private = json.loads(current["private_scope_json"])
            scopes = json.loads(share_meta.get(identity, "[]"))
        except (TypeError, ValueError):
            return []
        if not isinstance(scopes, list) or not isinstance(private, list):
            return []
        return [scope for scope in ("lan", "tailscale") if scope in private and scope in scopes]

    is_internal_tls = gateway_tls == "internal"

    def _route_explicit_share_authorized(route: dict[str, Any]) -> bool:
        return route.get("access_mode") in _explicit_share_scopes(
            str(route.get("instance_id") or ""), str(route.get("instance_identity") or "")
        )

    def map_route_target(route: dict[str, Any]) -> tuple[int | None, str]:
        scope = str(route.get("scope") or "")
        protocol = str(route.get("protocol") or "http")
        port = int(route.get("listen_port") or 0)
        iid = str(route.get("instance_id") or "")
        route_identity = str(route.get("instance_identity") or "")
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
                # 旧全量明文不自动转为分享
                if item_is_legacy_plain(route):
                    return None, "旧全量明文不自动转为 HTTP 分享授权，需重新确认"
                if share_port_current is None:
                    return None, "HTTP 入口已禁用（未配置端口），明文入口关闭"
                if new_model and not is_internal_tls:
                    # gatewayTls=off 下私网 HTTP 为实际主入口，而非额外 HTTP 分享。
                    if port == NEW_HTTP_SHARE_PORT:
                        return port, "已是目标私网 HTTP 主入口端口"
                    return (
                        NEW_HTTP_SHARE_PORT,
                        f"gatewayTls=off 私网 HTTP 主入口收敛到 {NEW_HTTP_SHARE_PORT}",
                    )
                if not _route_explicit_share_authorized(route):
                    # 按实例身份与网络范围逐项核对：未授权范围必须关闭。
                    return None, "当前网络范围无逐实例 HTTP 分享授权，HTTP 入口关闭"
                if port == NEW_HTTP_SHARE_PORT:
                    return port, "已是目标 HTTP 分享共享入口"
                return NEW_HTTP_SHARE_PORT, f"HTTP 分享共享入口收敛到 {NEW_HTTP_SHARE_PORT}"
            # 根路径专口：内部 HTTPS 下的 HTTP 专口须校验实例身份与网络范围授权
            if protocol == "http" and is_internal_tls:
                if item_is_legacy_plain(route):
                    return None, "旧全量明文不自动转为 HTTP 分享授权，需重新确认"
                if not _route_explicit_share_authorized(route):
                    return None, "当前网络范围无逐实例 HTTP 分享授权，HTTP 专口关闭"
            for item in dedicated_items.values():
                item_identity = str(item.get("instance_identity") or "")
                if (
                    str(item.get("instance_id") or "") == iid
                    and (not route_identity or not item_identity or item_identity == route_identity)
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

    # 分享状态（按实例身份与网络范围分别列出：保留 / 关闭 / 必须重新确认）
    shares: list[dict[str, Any]] = []
    http_routes = (
        [
            r
            for r in routes
            if str(r.get("scope") or "") == "private"
            and str(r.get("protocol") or "") == "http"
        ]
        if (is_internal_tls or legacy_plaintext_detected)
        else []
    )
    share_instances: dict[tuple[str, str], dict[str, Any]] = {}
    for route in http_routes:
        iid = str(route.get("instance_id") or "")
        if not iid:
            continue
        r_ident = str(route.get("instance_identity") or "")
        key_pair = (iid, r_ident)
        entry = share_instances.setdefault(
            key_pair,
            {
                "instance_id": iid,
                "instance_identity": r_ident,
                "scopes": set(),
                "paths_by_scope": {},
                "legacyPlaintext": item_is_legacy_plain(route),
            },
        )
        mode_s = str(route.get("access_mode") or "")
        entry["scopes"].add(mode_s)
        entry["paths_by_scope"].setdefault(mode_s, []).append(_route_path(route))
    for (iid, identity), entry in sorted(share_instances.items()):
        explicit_scopes = _explicit_share_scopes(iid, identity)
        all_scopes = sorted(entry["scopes"])
        authorized_hit = [s for s in all_scopes if s in explicit_scopes]
        unauthorized_hit = [s for s in all_scopes if s not in explicit_scopes]

        def _paths_for(scope_list: list[str]) -> list[str]:
            collected: list[str] = []
            for sc in scope_list:
                collected.extend(entry["paths_by_scope"].get(sc) or [])
            return sorted(set(collected))

        if entry["legacyPlaintext"] and not authorized_hit:
            shares.append(
                {
                    "instance_id": iid,
                    "instance_identity": identity,
                    "scopes": all_scopes,
                    "authorizedScopes": sorted(explicit_scopes),
                    "paths": _paths_for(all_scopes),
                    "status": "reconfirm_required",
                    "reason": "旧全量明文配置不推导为逐实例 HTTP 分享授权",
                    "source": "route_manifest",
                }
            )
            continue
        if share_port_current is None:
            shares.append(
                {
                    "instance_id": iid,
                    "instance_identity": identity,
                    "scopes": all_scopes,
                    "authorizedScopes": sorted(explicit_scopes),
                    "paths": _paths_for(all_scopes),
                    "status": "closed",
                    "reason": "HTTP 分享入口已禁用（未配置端口），HTTP 入口关闭",
                    "source": "workspace_meta" if explicit_scopes else "route_manifest",
                }
            )
            continue
        if authorized_hit:
            shares.append(
                {
                    "instance_id": iid,
                    "instance_identity": identity,
                    "scopes": authorized_hit,
                    "authorizedScopes": sorted(explicit_scopes),
                    "paths": _paths_for(authorized_hit),
                    "status": "retain",
                    "reason": "存在逐实例显式分享授权，按最新授权保留",
                    "source": "workspace_meta",
                }
            )
        if unauthorized_hit:
            shares.append(
                {
                    "instance_id": iid,
                    "instance_identity": identity,
                    "scopes": unauthorized_hit,
                    "authorizedScopes": sorted(explicit_scopes),
                    "paths": _paths_for(unauthorized_hit),
                    "status": "closed",
                    "reason": "未授权范围或身份不匹配的 HTTP 分享残留入口关闭",
                    "source": "route_manifest",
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
    # 已授权明文分享（仅收录已按实例身份与网络范围核准保留/换号的逐实例 HTTP 分享）
    explicit_share_links = [
        link
        for link in links
        if link["scope"] == "private"
        and link["protocol"] == "http"
        and is_internal_tls
        and not legacy_plaintext_detected
        and link.get("status") in ("retain", "renumber")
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
        "listenerProbe": {
            "available": listener_probe_available,
            "error": listener_probe_error,
        },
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




# ---------------------------------------------------------------------------
# P06：端口收敛迁移执行、快照、恢复与回滚
# ---------------------------------------------------------------------------

JOURNAL_VERSION = 1
JOURNAL_FILENAME = "port-migration.json"
SNAPSHOT_DIRNAME = "port-migration-snapshot"
LOCK_FILENAME = "port-migration.lock"
_STAGE_ORDER = (
    "prepared",
    "backup",
    "recovery_checked",
    "reserved",
    "backends",
    "dedicated",
    "config_written",
    "verified",
    "pool_committed",
    "committed",
)


class PortMigrationError(RuntimeError):
    """端口收敛迁移失败/拒绝；携带阶段、错误码与可审计上下文。"""

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        code: str | None = None,
        result: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.code = code
        self.result = result


class PortMigrationInterrupted(PortMigrationError):
    """测试/外部中断：保留 in_progress 日志供幂等续跑，不自动回滚。"""


def _journal_path(workspace: Any) -> Path:
    return Path(getattr(workspace, "root", workspace)) / "run" / JOURNAL_FILENAME


def _snapshot_root(workspace: Any) -> Path:
    return Path(getattr(workspace, "root", workspace)) / "run" / SNAPSHOT_DIRNAME


def read_port_migration_journal(workspace: Any) -> dict[str, Any] | None:
    """只读读取迁移日志；不存在或损坏返回 None。"""
    path = _journal_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_journal(workspace: Any, journal: dict[str, Any]) -> None:
    from local_webpage_access.atomic_io import atomic_write_text
    from local_webpage_access.logging import now_iso

    journal["updated_at"] = now_iso()
    path = _journal_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(journal, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def port_migration_status(workspace: Any) -> dict[str, Any]:
    """只读返回最近一次端口迁移日志与快照是否存在（不触网、不改状态）。"""
    journal = read_port_migration_journal(workspace)
    return {
        "present": journal is not None,
        "journal": journal,
        "snapshotPresent": _snapshot_root(workspace).is_dir(),
    }


@contextlib.contextmanager
def _port_migration_lock(workspace: Any):
    from local_webpage_access import file_lock

    root = Path(getattr(workspace, "root", workspace))
    run_dir = root / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / LOCK_FILENAME
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            file_lock.try_acquire_exclusive(fd)
        except BlockingIOError as exc:
            raise PortMigrationError(
                "另一个端口迁移/回滚操作正在进行，请稍后重试",
                code="lock_busy",
            ) from exc
        file_lock.ensure_lockable(fd)
        file_lock.write_lock_payload(fd, f"{os.getpid()}\n".encode("ascii"))
        try:
            yield
        finally:
            file_lock.release_exclusive(fd)
    finally:
        os.close(fd)


def _stage_done(journal: dict[str, Any], stage: str) -> bool:
    current = str(journal.get("stage") or "prepared")
    try:
        return _STAGE_ORDER.index(current) >= _STAGE_ORDER.index(stage)
    except ValueError:
        return False


def _stage_index(stage: str | None) -> int:
    try:
        return _STAGE_ORDER.index(str(stage or "prepared"))
    except ValueError:
        return 0


def _fault(fault_injector: Any, stage: str) -> None:
    if not callable(fault_injector):
        return
    result = fault_injector(stage)
    if isinstance(result, BaseException):
        raise result


def _inject_fault(fault_injector: Any, stage: str) -> None:
    try:
        _fault(fault_injector, stage)
    except PortMigrationInterrupted as exc:
        if not exc.stage:
            exc.stage = stage
        raise
    except PortMigrationError:
        raise
    except Exception as exc:  # noqa: BLE001 — 统一带阶段/错误码，供失败结果与测试核对
        raise PortMigrationError(
            f"端口迁移在 {stage} 阶段注入故障：{exc}",
            code="fault_injected",
            stage=stage,
        ) from exc


def _backup_sqlite(src: Path, dst: Path) -> None:
    if not src.is_file():
        raise PortMigrationError(f"数据库不存在：{src}", code="backup_failed")
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src), timeout=3.0)
    dst_conn = sqlite3.connect(str(dst), timeout=3.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    check = sqlite3.connect(str(dst), timeout=3.0)
    try:
        row = check.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise PortMigrationError(
                f"数据库备份完整性检查失败：{row[0] if row else 'unknown'}",
                code="backup_failed",
            )
    finally:
        check.close()


def _restore_sqlite_file(snapshot: Path, target: Path) -> None:
    """用 SQLite backup 写回现有数据库文件，避免替换 inode 使已有连接读到旧库。"""
    if not snapshot.is_file():
        raise PortMigrationError("迁移快照缺少数据库备份", code="rollback_failed")
    src_conn = sqlite3.connect(str(snapshot), timeout=3.0)
    target.parent.mkdir(parents=True, exist_ok=True)
    dst_conn = sqlite3.connect(str(target), timeout=3.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()


def _copy_atomic_bytes(src: Path, dst: Path) -> None:
    from local_webpage_access.atomic_io import atomic_write_text

    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix in {".yml", ".yaml", ".json", ".md", ".txt"} or src.name.startswith(".env"):
        try:
            atomic_write_text(dst, src.read_text(encoding="utf-8"))
            return
        except (UnicodeDecodeError, OSError):
            pass
    tmp = dst.with_name(dst.name + ".migrate.tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _read_migration_metadata(workspace: Any) -> dict[str, Any]:
    """读取逐身份分享/source/专口用途/未完成操作，供受控快照审计。"""
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    metadata: dict[str, Any] = {
        "identities": [],
        "shares": {},
        "privateSources": {},
        "lanNetworks": {},
        "privateMapping": {},
        "operations": [],
        "reservations": [],
        "workspaceErrors": [],
    }
    try:
        conn = _connect_ro(db_path)
        if conn is None:
            metadata["workspaceErrors"].append("registry_missing")
            return metadata
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "visibility_identities" in tables:
                metadata["identities"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM visibility_identities ORDER BY instance_id"
                    ).fetchall()
                ]
            if "workspace_meta" in tables:
                for row in conn.execute(
                    "SELECT key, value FROM workspace_meta ORDER BY key"
                ).fetchall():
                    key = str(row["key"] or "")
                    value = row["value"]
                    if key.startswith(_SHARE_SCOPE_META_PREFIX):
                        metadata["shares"][key[len(_SHARE_SCOPE_META_PREFIX) :]] = value
                    elif key.startswith("visibility_private_source:"):
                        metadata["privateSources"][key.split(":", 1)[1]] = value
                    elif key.startswith("visibility_lan_networks:"):
                        metadata["lanNetworks"][key.split(":", 1)[1]] = value
                    elif key == _PRIVATE_PORT_META_KEY:
                        try:
                            decoded = json.loads(value) if isinstance(value, str) else value
                        except (TypeError, ValueError):
                            decoded = value
                        metadata["privateMapping"] = decoded
            if "visibility_operations" in tables:
                metadata["operations"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM visibility_operations "
                        "WHERE status IN ('pending','running') ORDER BY created_at"
                    ).fetchall()
                ]
            if "visibility_reservations" in tables:
                metadata["reservations"] = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM visibility_reservations WHERE state = 'reserved' "
                        "ORDER BY port"
                    ).fetchall()
                ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        metadata["workspaceErrors"].append(str(exc))
    return metadata


def _create_snapshot(
    workspace: Any, config: Config, preview: dict[str, Any], operation_id: str
) -> tuple[Path, dict[str, Any]]:
    """保存配置/Registry/路由/实例/服务/分享元数据快照；任何失败中止迁移。"""
    from local_webpage_access.logging import now_iso
    from local_webpage_access.visibility_store import host_ledger_path

    root = Path(getattr(workspace, "root", workspace))
    snap_dir = _snapshot_root(workspace)
    existing_journal = read_port_migration_journal(workspace)
    if (
        snap_dir.exists()
        and existing_journal
        and str(existing_journal.get("status") or "") in ("rolling_back", "rollback_failed")
    ):
        raise PortMigrationError(
            "上次迁移回滚未完成，禁止覆盖唯一迁移前快照",
            code="rollback_incomplete",
            stage="backup",
        )
    tmp_dir = snap_dir.with_name(snap_dir.name + ".tmp-" + uuid.uuid4().hex[:8])
    try:
        tmp_dir.mkdir(parents=True, exist_ok=False)
        files: dict[str, str] = {}
        sources: list[tuple[Path, str]] = [
            (root / "local-web.yml", "local-web.yml"),
            (root / "static-gateway" / "visibility-routes.json", "static-gateway/visibility-routes.json"),
            (root / "run" / "visibility-apply.json", "run/visibility-apply.json"),
            (root / "run" / "gateway.json", "run/gateway.json"),
            (root / "run" / "manager.json", "run/manager.json"),
            (root / "run" / "daemon.json", "run/daemon.json"),
        ]
        apps_dir = root / "apps"
        if apps_dir.is_dir():
            for app_dir in sorted(p for p in apps_dir.iterdir() if p.is_dir()):
                for rel in (
                    Path("local-web.json"),
                    Path("docker") / "compose.yaml",
                    Path("docker") / ".env",
                ):
                    candidate = app_dir / rel
                    if candidate.is_file():
                        sources.append((candidate, str(candidate.relative_to(root))))
        for src, rel in sources:
            if not src.is_file():
                continue
            dst = tmp_dir / "files" / rel
            _copy_atomic_bytes(src, dst)
            if not dst.is_file():
                raise PortMigrationError(f"快照文件写入失败：{rel}", code="backup_failed")
            files[rel] = str(dst.relative_to(tmp_dir))
        db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
        db_snapshot = tmp_dir / "registry.db"
        _backup_sqlite(db_path, db_snapshot)
        host_path = host_ledger_path()
        host_snapshot: str | None = None
        if host_path.is_file():
            host_snapshot = "host-ledger.sqlite"
            try:
                _backup_sqlite(host_path, tmp_dir / host_snapshot)
            except Exception as exc:  # noqa: BLE001 — 主机账本快照失败须中止
                raise PortMigrationError(
                    f"主机保留账本备份失败：{exc}", code="backup_failed"
                ) from exc
        metadata = _read_migration_metadata(workspace)
        metadata["listeners"] = list((preview.get("inventory") or {}).get("listeners") or [])
        metadata["hostReservations"] = list(
            ((preview.get("inventory") or {}).get("reservations") or {}).get("host") or []
        )
        metadata["previewDigest"] = preview.get("digest")
        snapshot_manifest = {
            "version": JOURNAL_VERSION,
            "operationId": operation_id,
            "createdAt": now_iso(),
            "previewDigest": preview.get("digest"),
            "configPath": str(getattr(workspace, "config_path", root / "local-web.yml")),
            "dbFile": "registry.db",
            "hostLedgerFile": host_snapshot,
            "files": files,
            "metadata": metadata,
        }
        manifest_path = tmp_dir / "snapshot.json"
        manifest_path.write_text(
            json.dumps(snapshot_manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        if snap_dir.exists():
            shutil.rmtree(snap_dir)
        os.replace(tmp_dir, snap_dir)
        return snap_dir, snapshot_manifest
    except Exception:
        with contextlib.suppress(Exception):
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
        raise


def _capture_live_auth_state(workspace: Any) -> dict[str, Any]:
    """回滚前读取当前授权/分享与实例启停状态，用于保留迁移期间发生的撤销与停止意图。"""
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    captured: dict[str, Any] = {"identities": {}, "instanceStates": {}}
    # 采集磁盘 manifest 中的启停意图（避免回滚覆盖 local-web.json 后重新拉起已停容器）
    apps_dir = root / "apps"
    if apps_dir.is_dir():
        for app_dir in sorted(p for p in apps_dir.iterdir() if p.is_dir()):
            mpath = app_dir / "local-web.json"
            if not mpath.is_file():
                continue
            try:
                mdata = json.loads(mpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(mdata, dict):
                captured["instanceStates"][app_dir.name] = {
                    "desiredState": mdata.get("desiredState"),
                    "status": mdata.get("status"),
                }
    try:
        conn = _connect_ro(db_path)
        if conn is None:
            return captured
        try:
            tables = {
                str(r[0])
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "instances" in tables:
                for irow in conn.execute(
                    "SELECT id, desired_state, status FROM instances"
                ).fetchall():
                    iid_k = str(irow["id"] or "")
                    if not iid_k:
                        continue
                    slot = captured["instanceStates"].setdefault(iid_k, {})
                    slot.setdefault("desiredState", irow["desired_state"])
                    slot.setdefault("status", irow["status"])
                    slot["db_desired_state"] = irow["desired_state"]
                    slot["db_status"] = irow["status"]
            if "visibility_identities" not in tables:
                return captured
            metas: dict[str, str] = {}
            if "workspace_meta" in tables:
                for row in conn.execute(
                    "SELECT key, value FROM workspace_meta "
                    "WHERE key LIKE ? OR key LIKE ?",
                    (_SHARE_SCOPE_META_PREFIX + "%", "visibility_lan_networks:%"),
                ).fetchall():
                    metas[str(row["key"])] = str(row["value"])
            public_grants_by_identity: dict[str, list[dict[str, Any]]] = {}
            if "visibility_grants" in tables:
                for grow in conn.execute(
                    "SELECT * FROM visibility_grants "
                    "WHERE scope = 'public' AND status IN ('pending','active','revoking')"
                ).fetchall():
                    gdict = dict(grow)
                    public_grants_by_identity.setdefault(
                        str(gdict.get("instance_identity") or ""), []
                    ).append(gdict)
            for row in conn.execute("SELECT * FROM visibility_identities").fetchall():
                item = dict(row)
                identity = str(item.get("identity") or "")
                instance_id = str(item.get("instance_id") or "")
                try:
                    private = json.loads(item.get("private_scope_json") or "[]")
                except (TypeError, ValueError):
                    private = []
                share_key_present = _SHARE_SCOPE_META_PREFIX + identity in metas
                share_scopes: list[str] = []
                if share_key_present:
                    try:
                        parsed = json.loads(
                            metas.get(_SHARE_SCOPE_META_PREFIX + identity) or "[]"
                        )
                        if isinstance(parsed, list):
                            share_scopes = [str(x) for x in parsed]
                    except (TypeError, ValueError):
                        share_scopes = []
                lan_key = "visibility_lan_networks:" + identity
                lan_key_present = lan_key in metas
                lan_networks: list[str] = []
                if lan_key_present:
                    try:
                        parsed_lan = json.loads(metas.get(lan_key) or "[]")
                        if isinstance(parsed_lan, list):
                            lan_networks = [str(x) for x in parsed_lan]
                    except (TypeError, ValueError):
                        lan_networks = []
                captured["identities"][instance_id] = {
                    "identity": identity,
                    "state": item.get("state"),
                    "policy_revision": int(item.get("policy_revision") or 0),
                    "route_version": int(item.get("route_version") or 0),
                    "private_scope": [str(x) for x in private] if isinstance(private, list) else [],
                    "share_key_present": share_key_present,
                    "share_scopes": share_scopes,
                    "lan_networks_key_present": lan_key_present,
                    "lan_networks": lan_networks,
                    "public_mode": item.get("public_mode"),
                    "operation_stage": item.get("operation_stage"),
                    "public_grants": public_grants_by_identity.get(identity, []),
                }
        finally:
            conn.close()
    except sqlite3.Error:
        return captured
    return captured


def _common_lan_networks(snapshot: list[str], live: list[str]) -> list[str]:
    """只保留快照和现场共同允许的网段，空交集显式拒绝 LAN。"""
    import ipaddress

    try:
        previous = [ipaddress.ip_network(net, strict=False) for net in snapshot]
        current = [ipaddress.ip_network(net, strict=False) for net in live]
    except ValueError:
        return []
    # CIDR 相交时一定是包含关系，按现场顺序去重，避免凭空增加来源。
    return list(dict.fromkeys(
        str(a if a.subnet_of(b) else b)
        for a in current
        for b in previous
        if a.version == b.version and a.overlaps(b)
    ))


def _public_grant_binding_key(grant: dict[str, Any]) -> tuple[str, str, str, str, int]:
    return (
        str(grant.get("public_mode") or ""),
        str(grant.get("protocol") or "http"),
        str(grant.get("address_family") or ""),
        str(grant.get("listen_host") or ""),
        int(grant.get("listen_port") or 0),
    )


def _snapshot_default_lan_networks(workspace: Any, snap_dir: Path | None = None) -> list[str]:
    """读取快照配置对应的默认有效 LAN 网段，用于钳制迁移后的实例级放宽覆盖。"""
    from local_webpage_access.visibility_routes import (
        resolve_effective_default_lan_networks,
    )

    cfg_obj: Any = None
    if snap_dir is not None:
        snap_yml = snap_dir / "files" / "local-web.yml"
        if snap_yml.is_file():
            try:
                raw = yaml.safe_load(snap_yml.read_text(encoding="utf-8")) or {}
                if isinstance(raw, dict):
                    cfg_obj = Config.from_dict(raw)
            except Exception:  # noqa: BLE001
                cfg_obj = None
    if cfg_obj is None:
        with contextlib.suppress(Exception):
            cfg_obj = load_config(workspace)
    if cfg_obj is None:
        return []
    try:
        return resolve_effective_default_lan_networks(cfg_obj)
    except Exception:  # noqa: BLE001
        vis = getattr(cfg_obj, "visibility", None)
        if vis is not None and hasattr(vis, "application_lan_networks"):
            with contextlib.suppress(Exception):
                return list(vis.application_lan_networks())
        return []


def _preserve_live_revocations(
    workspace: Any,
    live: dict[str, Any],
    *,
    snapshot_default_lan: list[str] | None = None,
) -> list[str]:
    """在恢复快照后应用迁移期间撤销：分享/私网/公网授权不得被回滚复活。"""
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import _http_share_scopes_meta_key

    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    applied: list[str] = []
    live_identities = live.get("identities") if isinstance(live, dict) else {}
    if not isinstance(live_identities, dict):
        return applied
    from local_webpage_access.logging import now_iso

    # W17.2：visibility_* 的 updated_at 统一用与 visibility_store 相同的
    # now_iso()（带本地偏移），避免混入 UTC naive 的 datetime('now') 导致
    # visibility_publish 的字符串 cutoff 比较错序。
    now = now_iso()
    reg = Registry(db_path)
    reg.open()
    try:
        with reg.txn() as tx:
            tables = {
                str(r["name"])
                for r in tx.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "visibility_identities" not in tables:
                return applied
            rows = tx.execute("SELECT * FROM visibility_identities").fetchall()
            for row in rows:
                iid = str(row["instance_id"])
                identity = str(row["identity"])
                live_row = live_identities.get(iid)
                if not isinstance(live_row, dict) or live_row.get("identity") != identity:
                    # 当前现场不存在/身份已换：不得恢复快照里的旧授权。
                    tx.execute(
                        "UPDATE visibility_identities SET private_scope_json = '[]', "
                        "public_mode = NULL, policy_revision = MAX(policy_revision + 1, ?), "
                        "updated_at = ? WHERE instance_id = ?",
                        (
                            int(live_row.get("policy_revision") or 0)
                            if isinstance(live_row, dict)
                            else 0,
                            now,
                            iid,
                        ),
                    )
                    share_key = _http_share_scopes_meta_key(identity)
                    tx.execute(
                        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, '[]')",
                        (share_key,),
                    )
                    tx.execute(
                        "UPDATE visibility_grants SET status = 'revoked', "
                        "updated_at = ? WHERE instance_identity = ? "
                        "AND status IN ('pending','active','revoking')",
                        (now, identity),
                    )
                    applied.append(f"{iid}: identity missing/changed during migration; restored grants revoked")
                    continue
                try:
                    restored_private = json.loads(row["private_scope_json"] or "[]")
                except (TypeError, ValueError):
                    restored_private = []
                if not isinstance(restored_private, list):
                    restored_private = []
                live_private = list(live_row.get("private_scope") or [])
                kept_private = [
                    scope for scope in restored_private if scope in live_private
                ]
                revoked_private = [
                    scope for scope in restored_private if scope not in live_private
                ]
                share_key = _http_share_scopes_meta_key(identity)
                share_row = tx.execute(
                    "SELECT value FROM workspace_meta WHERE key = ?", (share_key,)
                ).fetchone()
                restored_share: list[str] = []
                if share_row is not None:
                    try:
                        parsed_share = json.loads(share_row["value"] or "[]")
                        if isinstance(parsed_share, list):
                            restored_share = [str(x) for x in parsed_share]
                    except (TypeError, ValueError):
                        restored_share = []
                live_share = (
                    list(live_row.get("share_scopes") or [])
                    if live_row.get("share_key_present")
                    else []
                )
                kept_share = [
                    scope
                    for scope in restored_share
                    if scope in live_share and scope in kept_private
                ]
                from local_webpage_access.visibility_store import _lan_networks_meta_key

                lan_key = _lan_networks_meta_key(identity)
                restored_lan_row = tx.execute(
                    "SELECT value FROM workspace_meta WHERE key = ?", (lan_key,)
                ).fetchone()
                restored_lan_networks: list[str] | None = None
                if restored_lan_row is not None:
                    try:
                        parsed_lan = json.loads(restored_lan_row["value"] or "[]")
                        if isinstance(parsed_lan, list):
                            restored_lan_networks = [str(x) for x in parsed_lan]
                    except (TypeError, ValueError):
                        restored_lan_networks = None
                live_lan_present = bool(live_row.get("lan_networks_key_present"))
                live_lan_networks = list(live_row.get("lan_networks") or [])
                # 未设置覆盖与显式空集合不同。两侧都有覆盖时求交；
                # 若快照未设置实例级覆盖，用快照默认有效 LAN 网段钳制，避免回滚保留更宽覆盖。
                if restored_lan_row is not None and live_lan_present:
                    clamped_lan = _common_lan_networks(
                        restored_lan_networks or [], live_lan_networks
                    )
                    if clamped_lan != restored_lan_networks:
                        tx.execute(
                            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                            (lan_key, json.dumps(clamped_lan, ensure_ascii=False)),
                        )
                        applied.append(f"{iid}: live LAN network restrictions preserved")
                elif restored_lan_row is None and live_lan_present:
                    base_default = (
                        list(snapshot_default_lan)
                        if snapshot_default_lan is not None
                        else _snapshot_default_lan_networks(workspace)
                    )
                    if not live_lan_networks:
                        # 现场显式设为空列表（拒绝 LAN）：必须保留。
                        tx.execute(
                            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                            (lan_key, "[]"),
                        )
                        applied.append(f"{iid}: live empty LAN network restriction preserved")
                    elif base_default:
                        clamped_lan = _common_lan_networks(base_default, live_lan_networks)
                        if clamped_lan != base_default:
                            tx.execute(
                                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                                (lan_key, json.dumps(clamped_lan, ensure_ascii=False)),
                            )
                            applied.append(f"{iid}: live LAN network narrowing preserved")
                changed_private = kept_private != restored_private
                changed_share = kept_share != restored_share
                if changed_private:
                    tx.execute(
                        "UPDATE visibility_identities SET private_scope_json = ?, "
                        "policy_revision = policy_revision + 1, updated_at = ? "
                        "WHERE instance_id = ?",
                        (json.dumps(kept_private, ensure_ascii=False), now, iid),
                    )
                    if revoked_private:
                        tx.execute(
                            "UPDATE visibility_grants SET status = 'revoked', "
                            "updated_at = ? "
                            "WHERE instance_identity = ? AND scope IN (%s) "
                            "AND status IN ('pending','active','revoking')"
                            % ",".join("?" for _ in revoked_private),
                            (now, identity, *revoked_private),
                        )
                        applied.append(
                            f"{iid}: revoked private scopes kept revoked: {', '.join(revoked_private)}"
                        )
                if changed_share or revoked_private:
                    tx.execute(
                        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                        (share_key, json.dumps(kept_share, ensure_ascii=False, sort_keys=True)),
                    )
                    if restored_share and kept_share != restored_share:
                        applied.append(
                            f"{iid}: revoked HTTP share scopes kept revoked: "
                            + (", ".join(sorted(set(restored_share) - set(kept_share))) or "all")
                        )
                # 比较完整有效公网绑定（mode/protocol/family/host/port），避免回滚
                # 复活已被撤销或已被 loopback 替代的旧 direct 公网直连授权。
                live_public_grants = [
                    g for g in (live_row.get("public_grants") or []) if isinstance(g, dict)
                ]
                live_bindings = {
                    _public_grant_binding_key(g): g for g in live_public_grants
                    if g.get("public_mode") == live_row.get("public_mode")
                }
                restored_public_rows = tx.execute(
                    "SELECT * FROM visibility_grants "
                    "WHERE instance_identity = ? AND scope = 'public' "
                    "AND status IN ('pending','active','revoking')",
                    (identity,),
                ).fetchall()
                revoked_any_public = False
                kept_public_modes: list[str] = []
                for prow in restored_public_rows:
                    pdict = dict(prow)
                    current = live_bindings.get(_public_grant_binding_key(pdict))
                    if current is None:
                        tx.execute(
                            "UPDATE visibility_grants SET status = 'revoked', "
                            "updated_at = ? WHERE grant_id = ?",
                            (now, pdict["grant_id"]),
                        )
                        revoked_any_public = True
                        continue
                    # 撤回尚未核实关闭时，旧绑定只可用于重试，不能重新编译为活动路由。
                    if current.get("status") == "revoking":
                        tx.execute(
                            "UPDATE visibility_grants SET status='revoking', updated_at=? "
                            "WHERE grant_id=?", (now, pdict["grant_id"]),
                        )
                        applied.append(f"{iid}: public retraction in progress preserved")
                    kept_public_modes.append(str(pdict.get("public_mode") or ""))
                if any(g.get("status") == "revoking" for g in live_bindings.values()):
                    tx.execute(
                        "UPDATE visibility_identities SET operation_stage=? WHERE instance_id=?",
                        (live_row.get("operation_stage") or "retracting", iid),
                    )
                if (
                    revoked_any_public
                    or (row["public_mode"] is not None and live_row.get("public_mode") is None)
                    or (
                        row["public_mode"] == "direct"
                        and live_row.get("public_mode") == "loopback"
                    )
                ):
                    live_loopback_grants = [
                        g
                        for g in live_bindings.values()
                        if g.get("public_mode") == "loopback"
                    ]
                    if live_loopback_grants and row["public_mode"] == "direct":
                        # direct 已被收紧替换为 loopback：撤销旧 direct，保留更安全的 loopback。
                        for lgrant in live_loopback_grants:
                            cols = [k for k in lgrant.keys()]
                            placeholders = ",".join("?" for _ in cols)
                            tx.execute(
                                f"INSERT OR REPLACE INTO visibility_grants({','.join(cols)}) "
                                f"VALUES ({placeholders})",
                                tuple(lgrant[c] for c in cols),
                            )
                        new_public_mode: str | None = "loopback"
                        applied.append(
                            f"{iid}: direct public grant replaced by loopback kept revoked"
                        )
                    elif kept_public_modes:
                        new_public_mode = kept_public_modes[0] or None
                        applied.append(f"{iid}: superseded public grant kept revoked")
                    else:
                        new_public_mode = None
                        applied.append(f"{iid}: revoked public grant kept revoked")
                    tx.execute(
                        "UPDATE visibility_identities SET public_mode = ?, "
                        "policy_revision = policy_revision + 1, updated_at = ? "
                        "WHERE instance_id = ?",
                        (new_public_mode, now, iid),
                    )
                tx.execute(
                    "UPDATE visibility_identities SET "
                    "policy_revision = MAX(policy_revision, ?), "
                    "route_version = MAX(route_version, ?) WHERE instance_id = ?",
                    (int(live_row.get("policy_revision") or 0),
                     int(live_row.get("route_version") or 0), iid),
                )
    finally:
        reg.close()
    return applied




def _render_yaml_scalar(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return json.dumps(str(value), ensure_ascii=False)


_CONFIG_DELETE = object()


def _apply_config_updates_to_dict(
    data: dict[str, Any], updates: list[tuple[tuple[str, ...], Any]]
) -> dict[str, Any]:
    import copy

    result = copy.deepcopy(data)
    for keys, value in updates:
        if len(keys) == 1:
            if value is _CONFIG_DELETE:
                result.pop(keys[0], None)
            else:
                result[keys[0]] = value
        elif len(keys) == 2:
            top = keys[0]
            if value is _CONFIG_DELETE:
                sub = result.get(top)
                if isinstance(sub, dict):
                    sub.pop(keys[1], None)
                    if not sub:
                        result.pop(top, None)
            else:
                if not isinstance(result.get(top), dict):
                    result[top] = {}
                result[top][keys[1]] = value
    return result


def _rewrite_config_values_with_deletes(
    path: Path, updates: list[tuple[tuple[str, ...], Any]]
) -> str:
    """含键删除的配置回写：按当前现场 YAML 合并后校验并原子替换。"""
    from local_webpage_access.atomic_io import atomic_write_text

    try:
        original = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise PortMigrationError(f"配置读取失败：{exc}", code="config_invalid") from exc
    if not isinstance(original, dict):
        raise PortMigrationError("配置文件顶层不是映射", code="config_invalid")
    updated_data = _apply_config_updates_to_dict(original, updates)
    try:
        Config.from_dict(dict(updated_data))
    except Exception as exc:  # noqa: BLE001
        raise PortMigrationError(f"配置回写后未通过校验：{exc}", code="config_invalid") from exc
    updated = yaml.safe_dump(
        updated_data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    atomic_write_text(path, updated)
    return updated


def _rewrite_config_values(path: Path, updates: list[tuple[tuple[str, ...], Any]]) -> str:
    """保格式写入配置端口字段；无法安全定位时回退 YAML 安全序列化并逐项校验。"""
    if any(value is _CONFIG_DELETE for _keys, value in updates):
        return _rewrite_config_values_with_deletes(path, updates)
    from local_webpage_access.atomic_io import atomic_write_text
    from local_webpage_access.config_edit import (
        apply_edits,
        compose_mapping,
        mapping_pair,
        replace_span_edit,
    )
    from yaml.nodes import MappingNode

    import yaml as _yaml

    text = path.read_text(encoding="utf-8")
    original = _yaml.safe_load(text) or {}
    if not isinstance(original, dict):
        raise PortMigrationError("配置文件顶层不是映射，无法写入迁移端口", code="config_invalid")
    edits: list[tuple[int, int, str]] = []
    root = compose_mapping(text)
    missing_top: list[tuple[str, Any]] = []
    missing_pool: dict[str, Any] = {}
    for keys, value in updates:
        if root is None:
            break
        if len(keys) == 1:
            pair = mapping_pair(root, keys[0])
            if pair is None:
                missing_top.append((keys[0], value))
            else:
                edits.append(replace_span_edit(pair[1], _render_yaml_scalar(value)))
        elif len(keys) == 2:
            top = mapping_pair(root, keys[0])
            if (
                top is None
                or not isinstance(top[1], MappingNode)
            ):
                if keys[0] == "portPool":
                    # 顶层缺失 portPool 时整体补齐 start/end
                    missing_pool[keys[1]] = value
                continue
            child = mapping_pair(top[1], keys[1])
            if child is None:
                missing_pool[keys[1]] = value
            else:
                edits.append(replace_span_edit(child[1], _render_yaml_scalar(value)))
    updated = apply_edits(text, edits) if edits else text
    # 缺失字段补齐：行内 flow 根映射或缺失 portPool 子键时，必须基于已应用 edits
    # 后的解析结果补键并统一序列化，绝不拿 original 旧值覆盖或混拼块状语法。
    if missing_top or missing_pool:
        is_flow_root = bool(root is not None and root.flow_style)
        if is_flow_root or missing_pool:
            parsed_now = _yaml.safe_load(updated) or {}
            if not isinstance(parsed_now, dict):
                raise PortMigrationError("迁移配置改写后不是映射", code="config_invalid")
            for key, value in missing_top:
                parsed_now[key] = value
            if missing_pool:
                current_pool = parsed_now.get("portPool")
                base_pool = dict(current_pool) if isinstance(current_pool, dict) else {}
                base_pool.update(missing_pool)
                parsed_now["portPool"] = base_pool
            updated = _yaml.safe_dump(
                parsed_now,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=is_flow_root,
            )
        else:
            addition = "".join(
                f"{key}: {_render_yaml_scalar(value)}\n" for key, value in missing_top
            )
            updated = updated.rstrip("\n") + "\n" + addition
    try:
        reparsed = _yaml.safe_load(updated) or {}
    except _yaml.YAMLError as exc:
        raise PortMigrationError(f"迁移配置改写后无法解析：{exc}", code="config_invalid") from exc
    if not isinstance(reparsed, dict):
        raise PortMigrationError("迁移配置改写后不是映射", code="config_invalid")

    def _same(current: Any, target: Any) -> bool:
        return current == target

    for keys, value in updates:
        cursor: Any = reparsed
        for key in keys:
            if not isinstance(cursor, dict) or key not in cursor:
                cursor = None
                break
            cursor = cursor[key]
        if not _same(cursor, value):
            raise PortMigrationError(
                f"迁移配置校验失败：{'/'.join(keys)} 期望 {value!r}，实际 {cursor!r}",
                code="config_invalid",
            )
    # 未涉及的其他配置字段不得漂移（允许 visibility 等对象原样）。
    try:
        from local_webpage_access.config import Config

        Config.from_dict(dict(reparsed))
    except Exception as exc:  # noqa: BLE001
        raise PortMigrationError(f"迁移后的配置未通过校验：{exc}", code="config_invalid") from exc
    atomic_write_text(path, updated)
    return updated


def _plan_fixed_items(plan: dict[str, Any]) -> dict[str, dict[str, Any]]:
    fixed = ((plan.get("config") or {}).get("fixedPorts") or {})
    return {
        name: fixed.get(name) or {}
        for name in ("manager", "gatewayHttps", "gatewayPlain", "managerHttps")
    }


def _config_updates_for_plan(
    plan: dict[str, Any],
    *,
    include_pool: bool,
    legacy_plaintext_choice: str | None,
    current_config: Config,
) -> list[tuple[tuple[str, ...], Any]]:
    fixed = _plan_fixed_items(plan)
    updates: list[tuple[tuple[str, ...], Any]] = []

    def _target(item: dict[str, Any]) -> Any:
        target = item.get("targetPort")
        return int(target) if isinstance(target, int) and not isinstance(target, bool) else None

    model = str(plan.get("model") or "legacy")
    legacy_plaintext = bool(((plan.get("config") or {}).get("legacyPlaintext") or {}).get("detected"))
    manager_target = _target(fixed.get("manager") or {})
    if manager_target is not None:
        updates.append((("managerPort",), manager_target))
        updates.append((("managerHost",), "127.0.0.1"))
    gateway_target = _target(fixed.get("gatewayHttps") or {})
    if gateway_target is not None:
        updates.append((("gatewayTlsPort",), gateway_target))
    manager_https_target = _target(fixed.get("managerHttps") or {})
    if manager_https_target is not None:
        updates.append((("managerTlsPort",), manager_https_target))
    http_share_target = _target(fixed.get("gatewayPlain") or {})
    if legacy_plaintext and model == "legacy":
        # 旧模型全量明文必须显式关闭，绝不改名为新端口继续明文。
        updates.append((("staticGatewayPort",), None))
        updates.append((("gatewayPlainPort",), None))
    else:
        if http_share_target is not None:
            updates.append((("staticGatewayPort",), http_share_target))
        elif (fixed.get("gatewayPlain") or {}).get("currentPort") is None:
            # 入口本就禁用：保持关闭，不新增。
            if current_config.staticGatewayPort is not None:
                updates.append((("staticGatewayPort",), None))
        updates.append((("gatewayPlainPort",), None))
    if include_pool:
        updates.append((("portPool", "start"), NEW_PORT_POOL_START))
        updates.append((("portPool", "end"), NEW_PORT_POOL_END))
    return updates


def _rewrite_compose_entry_text(text: str, old: int, new: int) -> str:
    suffix = ""
    base = text
    if "/" in base:
        base, proto = base.rsplit("/", 1)
        suffix = "/" + proto
    if base.startswith("["):
        end = base.find("]")
        if end < 0:
            return text
        prefix = base[: end + 1]
        rest = base[end + 1 :]
        if rest.startswith(":"):
            rest = rest[1:]
        tokens = rest.split(":")
        if len(tokens) >= 2:
            tokens[-2] = str(new)
            return f"{prefix}:{':'.join(tokens)}{suffix}"
        return text
    tokens = base.split(":")
    if len(tokens) >= 2 and tokens[-2].isdigit() and int(tokens[-2]) == old:
        tokens[-2] = str(new)
        return ":".join(tokens) + suffix
    return text


def _rewrite_compose_host_port(path: Path, old: int, new: int) -> bool:
    if not path.is_file():
        return False
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raise PortMigrationError(f"compose 文件无法解析：{path}", code="compose_invalid")
    changed = False
    services = data.get("services") if isinstance(data, dict) else None
    if isinstance(services, dict):
        for service in services.values():
            if not isinstance(service, dict):
                continue
            ports = service.get("ports")
            if not isinstance(ports, list):
                continue
            for index, entry in enumerate(ports):
                host, _container = _parse_compose_port_entry(entry)
                if host != old:
                    continue
                if isinstance(entry, dict):
                    updated_entry = dict(entry)
                    published = entry.get("published")
                    updated_entry["published"] = (
                        int(new)
                        if isinstance(published, int) and not isinstance(published, bool)
                        else str(new)
                    )
                    ports[index] = updated_entry
                else:
                    ports[index] = _rewrite_compose_entry_text(str(entry), old, new)
                changed = True
    if changed:
        from local_webpage_access.atomic_io import atomic_write_text

        atomic_write_text(
            path,
            yaml.safe_dump(
                data,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ),
        )
    return changed


def _update_manifest_host_port(path: Path, old: int, new: int) -> bool:
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortMigrationError(f"local-web.json 无法读取：{path}: {exc}", code="manifest_invalid") from exc
    if not isinstance(data, dict):
        raise PortMigrationError(f"local-web.json 顶层不是对象：{path}", code="manifest_invalid")
    changed = False
    for section in ("container", "static"):
        block = data.get(section)
        if isinstance(block, dict) and (
            block.get("hostPort") in (old, None) or block.get("hostPort") == new
        ):
            if block.get("hostPort") != new:
                block["hostPort"] = new
                changed = True
    network = data.get("network")
    if isinstance(network, dict):
        if network.get("hostPort") in (old, None) or network.get("hostPort") == new:
            if network.get("hostPort") != new:
                network["hostPort"] = new
                changed = True
    if changed:
        from local_webpage_access.atomic_io import atomic_write_text

        atomic_write_text(
            path, json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        )
    return changed


def _update_env_host_port(path: Path, old: int, new: int) -> bool:
    if not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    import re

    updated = re.sub(
        rf"(?m)^([A-Za-z_][A-Za-z0-9_]*PORT[A-Za-z0-9_]*)(\s*=\s*){old}(?=\s*$)",
        rf"\g<1>\g<2>{new}",
        text,
    )
    if updated == text:
        return False
    from local_webpage_access.atomic_io import atomic_write_text

    atomic_write_text(path, updated)
    return True


def _port_bindable(host: str, port: int) -> bool:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with contextlib.closing(socket.socket(family, socket.SOCK_STREAM)) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, int(port)))
            return True
        except OSError:
            return False


def _validate_recovery_channel(
    workspace: Any, config: Config, plan: dict[str, Any], journal: dict[str, Any]
) -> None:
    recovery = plan.get("recovery") or {}
    target_port = int(recovery.get("localManagerPort") or NEW_MANAGER_PORT)
    current_port = int(getattr(config, "managerPort", MANAGER_PORT_DEFAULT))
    if getattr(config, "managerEnabled", True) is False:
        raise PortMigrationError(
            "本机管理恢复通道未启用（managerEnabled=false），拒绝迁移",
            code="recovery_channel_unavailable",
        )
    if not (1 <= target_port <= 65535):
        raise PortMigrationError("本机恢复通道端口非法", code="recovery_channel_unavailable")
    if target_port != current_port and not _port_bindable("127.0.0.1", target_port):
        raise PortMigrationError(
            f"本机恢复通道目标端口 127.0.0.1:{target_port} 无法绑定，已中止迁移",
            code="recovery_channel_unavailable",
        )
    journal["recovery"] = {
        "localManagerUrl": recovery.get("localManagerUrl"),
        "oldManagerUrl": recovery.get("oldManagerUrl"),
        "verifiedTargetBindable": True,
    }


def _reserve_targets(workspace: Any, journal: dict[str, Any], config: Config) -> None:
    """只为本迁移需要的 targetPort 做临时占用；失败时记录足够信息供补偿释放。"""
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import reserve_resource

    plan = journal.get("plan") or {}
    items = [
        item
        for item in (plan.get("items") or [])
        if item.get("kind") in ("backend", "private_dedicated")
        and item.get("classification") == RENUMBER
        and isinstance(item.get("targetPort"), int)
    ]
    reserved = journal.setdefault("reserved", [])
    done_ids = {str(entry.get("itemId")) for entry in reserved if isinstance(entry, dict)}
    if not items:
        return
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    reg = Registry(db_path)
    reg.open()
    try:
        for item in sorted(items, key=lambda it: str(it.get("id") or "")):
            item_id = str(item.get("id") or "")
            if item_id in done_ids:
                continue
            target = int(item["targetPort"])
            old = int(item.get("currentPort") or 0)
            if target == old:
                continue
            iid = str(item.get("instance_id") or "")
            if item.get("kind") == "backend":
                bind_host = str(getattr(config, "instanceBindHost", "127.0.0.1") or "127.0.0.1")
                if bind_host in ("0.0.0.0", "::", ""):
                    bind_host = "127.0.0.1"
                if bind_host not in ("127.0.0.1", "::1") and ":" in bind_host:
                    bind_host = "::1"
                if not _port_bindable(bind_host, target):
                    raise PortMigrationError(
                        f"目标端口 {bind_host}:{target} 已被占用，迁移中止",
                        code="port_race",
                        stage="reserve",
                    )
                existing_owner = reg.port_owner(target)
                if existing_owner is not None and existing_owner != iid:
                    raise PortMigrationError(
                        f"目标端口 {target} 已被实例 {existing_owner} 登记",
                        code="port_race",
                        stage="reserve",
                    )
                newly_created = existing_owner is None
                if not reg.allocate_port(iid, target):
                    raise PortMigrationError(
                        f"目标端口 {target} 无法登记给实例 {iid}",
                        code="port_race",
                        stage="reserve",
                    )
                entry = {
                    "itemId": item_id,
                    "kind": "backend",
                    "port": target,
                    "instance_id": iid,
                    "newly_created": newly_created,
                }
            else:
                family = str(item.get("address_family") or "ipv4")
                listen_host = str(item.get("listen_host") or "")
                identity = str(item.get("instance_identity") or "")
                existing = reg._fetchone(
                    "SELECT * FROM visibility_reservations WHERE port = ? "
                    "AND address_family = ? AND listen_host = ? AND alias = '' "
                    "AND state = 'reserved'",
                    (target, family, listen_host),
                )
                if existing is not None and (
                    existing["instance_id"] != iid
                    or (identity and existing["instance_identity"] != identity)
                ):
                    raise PortMigrationError(
                        f"目标专口 {listen_host}:{target} 已被其他实例保留",
                        code="port_race",
                        stage="reserve",
                    )
                newly_created = existing is None
                # 双账本契约：专口除保留记录外还须登记到 ports 表（与
                # _allocate_private_gateway_port 一致），否则新专口缺失于实例端口账本。
                ports_owner = reg.port_owner(target)
                if ports_owner is not None and ports_owner != iid:
                    raise PortMigrationError(
                        f"目标专口端口 {target} 已被实例 {ports_owner} 登记",
                        code="port_race",
                        stage="reserve",
                    )
                ports_newly_created = ports_owner is None
                try:
                    reserve_resource(
                        reg,
                        port=target,
                        address_family=family,
                        listen_host=listen_host,
                        instance_id=iid,
                        instance_identity=identity or None,
                        purpose="private_dedicated",
                        reason=f"port migration temporary reservation ({journal.get('operationId')})",
                        workspace_id=plan.get("workspaceId") or None,
                    )
                except Exception as exc:  # noqa: BLE001 — 预留竞态统一归类 port_race
                    raise PortMigrationError(
                        f"目标专口 {listen_host}:{target} 预留失败：{exc}",
                        code="port_race",
                        stage="reserve",
                    ) from exc
                entry = {
                    "itemId": item_id,
                    "kind": "private_dedicated",
                    "port": target,
                    "address_family": family,
                    "listen_host": listen_host,
                    "instance_id": iid,
                    "instance_identity": identity,
                    "newly_created": newly_created,
                    "ports_newly_created": False,
                }
                if ports_newly_created and iid:
                    alloc_exc: Exception | None = None
                    try:
                        allocated = bool(reg.allocate_port(iid, target))
                    except Exception as exc:  # noqa: BLE001 — 并发登记竞态归类 port_race
                        allocated = False
                        alloc_exc = exc
                    if not allocated:
                        # 保留记录已落盘但 ports 登记失败：登记到 journal.reserved 后再抛错，
                        # 确保自动回滚与崩溃后人工回滚均可回收本地及主机临时保留。
                        if newly_created:
                            reserved.append(entry)
                            _write_journal(workspace, journal)
                        msg = f"目标专口端口 {target} 无法登记给实例 {iid}"
                        if alloc_exc is not None:
                            msg = f"{msg}：{alloc_exc}"
                        raise PortMigrationError(
                            msg,
                            code="port_race",
                            stage="reserve",
                        ) from alloc_exc
                    entry["ports_newly_created"] = True
            reserved.append(entry)
            done_ids.add(item_id)
            _write_journal(workspace, journal)
    finally:
        reg.close()


def _recreate_migrated_container(workspace: Any, instance_id: str, expected_port: int) -> None:
    from local_webpage_access.models import DesiredState, InstanceManifest, Runtime, Status

    root = Path(getattr(workspace, "root", workspace))
    manifest_path = root / "apps" / instance_id / "local-web.json"
    manifest = InstanceManifest.load(manifest_path)
    container = manifest.container
    if (
        manifest.runtime != Runtime.DOCKER_COMPOSE
        or container is None
        or manifest.desiredState != DesiredState.RUNNING
        # M20：运行/降级/验证中的容器按运行意图均可能持有旧端口映射，需要重建；
        # 已停/待处理现场不调用 Docker。
        or manifest.status not in (Status.RUNNING, Status.DEGRADED, Status.VERIFYING)
    ):
        return
    project = str(container.projectName or instance_id)
    service = str(container.serviceName or "app")
    internal_port = int(container.internalPort or 0)
    if internal_port <= 0:
        raise PortMigrationError(
            f"实例 {instance_id} 缺少容器内部端口，无法重建端口映射",
            code="backend_recreate_failed",
        )
    compose_path = root / "apps" / instance_id / "docker" / "compose.yaml"
    env_path = root / "apps" / instance_id / "docker" / ".env"
    # 与 hosting.py 重建路径一致：force-recreate 替换旧容器前先执行可写层数据救援。
    try:
        from local_webpage_access.docker_runtime import DockerRuntime
        from local_webpage_access.hosting import _rescue_container_data_before_rebuild
        from local_webpage_access.paths import Workspace
        from local_webpage_access.registry import Registry

        ws_obj = workspace if isinstance(workspace, Workspace) else Workspace(root)
        db_path = Path(getattr(ws_obj, "db_path", root / "registry" / "local-web.db"))
        rescue_reg: Any = None
        if db_path.is_file():
            rescue_reg = Registry(db_path)
            rescue_reg.open()
        try:
            runtime = DockerRuntime(ws_obj, rescue_reg)
            _rescue_container_data_before_rebuild(ws_obj, manifest, instance_id, runtime)
        finally:
            if rescue_reg is not None:
                rescue_reg.close()
    except Exception as exc:  # noqa: BLE001 — 救援失败必须中止，避免丢库
        raise PortMigrationError(
            f"实例 {instance_id} 容器重建前数据救援失败：{exc}",
            code="backend_recreate_failed",
        ) from exc
    base = ["docker", "compose"]
    if env_path.is_file():
        base += ["--env-file", str(env_path)]
    base += ["-f", str(compose_path), "-p", project]
    try:
        result = subprocess.run(
            [*base, "up", "--force-recreate", "-d"],
            cwd=root / "apps" / instance_id,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PortMigrationError(
            f"实例 {instance_id} 容器重建失败：{exc}",
            code="backend_recreate_failed",
        ) from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:500]
        raise PortMigrationError(
            f"实例 {instance_id} 容器重建失败：{detail}",
            code="backend_recreate_failed",
        )
    try:
        published = subprocess.run(
            [*base, "port", service, str(internal_port)],
            cwd=root / "apps" / instance_id,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PortMigrationError(
            f"实例 {instance_id} 新容器端口核实失败：{exc}",
            code="backend_recreate_failed",
        ) from exc
    mappings = [line.strip() for line in published.stdout.splitlines() if line.strip()]
    actual_ports: set[int] = set()
    for mapping in mappings:
        try:
            actual_ports.add(int(mapping.rsplit(":", 1)[1]))
        except (IndexError, ValueError):
            continue
    if published.returncode != 0 or expected_port not in actual_ports:
        detail = (published.stderr or published.stdout or "").strip()[:500]
        raise PortMigrationError(
            f"实例 {instance_id} 容器未发布目标端口 {expected_port}：{detail}",
            code="backend_recreate_failed",
        )


def _apply_backend_changes(workspace: Any, journal: dict[str, Any], config: Config) -> None:
    from local_webpage_access.registry import Registry

    plan = journal.get("plan") or {}
    items = [
        item
        for item in (plan.get("items") or [])
        if item.get("kind") == "backend"
        and item.get("classification") == RENUMBER
        and isinstance(item.get("targetPort"), int)
    ]
    if not items:
        return
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    reg = Registry(db_path)
    reg.open()
    try:
        for item in sorted(items, key=lambda it: str(it.get("id") or "")):
            iid = str(item.get("instance_id") or "")
            old = int(item.get("currentPort") or 0)
            new = int(item["targetPort"])
            if not iid or not old or old == new:
                continue
            manifest_path = root / "apps" / iid / "local-web.json"
            _update_manifest_host_port(manifest_path, old, new)
            compose_path = root / "apps" / iid / "docker" / "compose.yaml"
            _rewrite_compose_host_port(compose_path, old, new)
            env_path = root / "apps" / iid / "docker" / ".env"
            _update_env_host_port(env_path, old, new)
            with reg.txn() as tx:
                tx.execute(
                    "UPDATE containers SET host_port = ? WHERE instance_id = ?",
                    (new, iid),
                )
                tx.execute(
                    "UPDATE static_sites SET host_port = ? WHERE instance_id = ?",
                    (new, iid),
                )
                if reg.port_owner(new) != iid:
                    from local_webpage_access.logging import now_iso as _now_iso

                    tx.execute(
                        "INSERT OR IGNORE INTO ports(port, instance_id, status, created_at) "
                        "VALUES (?, ?, 'allocated', ?)",
                        (new, iid, _now_iso()),
                    )
            recreated = list(journal.get("recreatedInstances") or [])
            if iid not in recreated:
                recreated.append(iid)
                journal["recreatedInstances"] = recreated
                _write_journal(workspace, journal)
            _recreate_migrated_container(workspace, iid, new)
    finally:
        reg.close()


def _apply_dedicated_changes(workspace: Any, journal: dict[str, Any], config: Config) -> None:
    from local_webpage_access.registry import Registry

    plan = journal.get("plan") or {}
    items = [
        item
        for item in (plan.get("items") or [])
        if item.get("kind") == "private_dedicated"
        and item.get("classification") == RENUMBER
        and isinstance(item.get("targetPort"), int)
    ]
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    reg = Registry(db_path)
    reg.open()
    try:
        for item in sorted(items, key=lambda it: str(it.get("id") or "")):
            old = int(item.get("currentPort") or 0)
            new = int(item["targetPort"])
            if not old or old == new:
                continue
            key = str(item.get("mappingKey") or "")
            if not key:
                continue
            with reg.txn() as tx:
                row = tx.execute(
                    "SELECT value FROM workspace_meta WHERE key = ?",
                    (_PRIVATE_PORT_META_KEY,),
                ).fetchone()
                try:
                    mapping = json.loads(row["value"]) if row is not None else {}
                except (TypeError, ValueError):
                    mapping = {}
                if not isinstance(mapping, dict):
                    mapping = {}
                current = mapping.get(key)
                if isinstance(current, int) and not isinstance(current, bool):
                    entry: dict[str, Any] = {"port": new}
                elif isinstance(current, dict):
                    entry = dict(current)
                    entry["port"] = new
                else:
                    entry = {
                        "port": new,
                        "instance_id": item.get("instance_id"),
                        "instance_identity": item.get("instance_identity"),
                        "scope": item.get("scope"),
                        "listen_host": item.get("listen_host"),
                        "address_family": item.get("address_family"),
                    }
                if not entry.get("instance_id"):
                    entry["instance_id"] = item.get("instance_id")
                if not entry.get("instance_identity"):
                    entry["instance_identity"] = item.get("instance_identity")
                if not entry.get("scope"):
                    entry["scope"] = item.get("scope")
                if not entry.get("listen_host"):
                    entry["listen_host"] = item.get("listen_host")
                if not entry.get("address_family"):
                    entry["address_family"] = item.get("address_family")
                purpose = str(item.get("purpose") or "")
                if purpose and purpose != "legacy_unscoped":
                    entry["purpose"] = purpose
                mapping[key] = entry
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    (
                        _PRIVATE_PORT_META_KEY,
                        json.dumps(mapping, ensure_ascii=False, sort_keys=True),
                    ),
                )
    finally:
        reg.close()




def _mark_temp_dedicated_released(
    workspace: Any,
    entry: dict[str, Any],
    *,
    workspace_id: str | None = None,
) -> dict[str, Any]:
    """释放本迁移临时创建的专口保留（本地 + 主机账本），分库回读确认。

    M20：归属核对以 registry.get_workspace_id 为准确认；任一分库写失败或
    回读不一致都返回待处理问题，调用方不得把 ``entry['released']`` 置真。
    """
    from local_webpage_access.logging import now_iso
    from local_webpage_access.visibility_store import host_ledger_path

    port = int(entry.get("port") or 0)
    family = str(entry.get("address_family") or "ipv4")
    host = str(entry.get("listen_host") or "")
    iid = str(entry.get("instance_id") or "")
    identity = str(entry.get("instance_identity") or "")
    result: dict[str, Any] = {
        "ok": False,
        "local": "pending",
        "host": "pending",
        "issues": [],
    }
    if not port:
        result.update({"ok": True, "local": "skipped", "host": "skipped"})
        return result
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    reason = f"port migration temporary reservation release ({entry.get('itemId')})"
    now = now_iso()
    issues: list[dict[str, Any]] = result["issues"]

    local_state = "no_db"
    if db_path.is_file():
        local_state = "unconfirmed"
        try:
            conn = sqlite3.connect(str(db_path), timeout=3.0)
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "visibility_reservations" not in tables:
                    local_state = "no_table"
                else:
                    row = conn.execute(
                        "SELECT instance_id, instance_identity, state, reserved_at "
                        "FROM visibility_reservations WHERE port = ? AND address_family = ? "
                        "AND listen_host = ? AND alias = ''",
                        (port, family, host),
                    ).fetchone()
                    if row is None:
                        local_state = "absent"
                    elif str(row[0]) != iid:
                        local_state = "other_owner"
                        issues.append(
                            {
                                "port": port,
                                "reason": "本地保留记录归属其他实例，未释放",
                                "occupancyKept": True,
                            }
                        )
                    elif str(row[2]) == "released":
                        local_state = "released"
                    else:
                        reserved_at = str(row[3])
                        sql = (
                            "UPDATE visibility_reservations SET state = 'released', "
                            "released_at = ?, release_confirmed_by = 'port-migration', "
                            "release_reason = ? WHERE port = ? AND address_family = ? "
                            "AND listen_host = ? AND alias = '' AND instance_id = ? "
                            "AND state = 'reserved' AND reserved_at = ?"
                        )
                        params: list[Any] = [now, reason, port, family, host, iid, reserved_at]
                        if identity:
                            sql = sql.replace(
                                "AND reserved_at = ?",
                                "AND instance_identity = ? AND reserved_at = ?",
                            )
                            params.insert(len(params) - 1, identity)
                        conn.execute(sql, params)
                        conn.commit()
                        check = conn.execute(
                            "SELECT instance_id, state FROM visibility_reservations "
                            "WHERE port = ? AND address_family = ? AND listen_host = ? "
                            "AND alias = ''",
                            (port, family, host),
                        ).fetchone()
                        if check is not None and str(check[0]) == iid and str(check[1]) == "released":
                            local_state = "released"
                        else:
                            issues.append(
                                {
                                    "port": port,
                                    "scope": "local",
                                    "reason": "本地保留释放回读未确认",
                                    "occupancyKept": True,
                                }
                            )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            local_state = "error"
            issues.append(
                {
                    "port": port,
                    "scope": "local",
                    "reason": f"本地保留释放失败：{exc}",
                    "occupancyKept": True,
                }
            )
    result["local"] = local_state

    host_state = "no_ledger"
    host_path = host_ledger_path()
    if host_path.is_file():
        host_state = "unconfirmed"
        try:
            conn = sqlite3.connect(str(host_path), timeout=3.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "host_visibility_reservations" not in tables:
                    host_state = "no_table"
                else:
                    row = conn.execute(
                        "SELECT workspace_id, instance_id, instance_identity, state, reserved_at "
                        "FROM host_visibility_reservations WHERE port = ? AND address_family = ? "
                        "AND listen_host = ? AND alias = ''",
                        (port, family, host),
                    ).fetchone()
                    if row is None:
                        host_state = "absent"
                    elif not workspace_id or str(row["workspace_id"]) != str(workspace_id):
                        host_state = "other_workspace"
                        issues.append(
                            {
                                "port": port,
                                "scope": "host",
                                "reason": "主机保留记录归属其他工作区，未释放",
                                "occupancyKept": True,
                            }
                        )
                    elif str(row["instance_id"]) != iid:
                        host_state = "other_owner"
                        issues.append(
                            {
                                "port": port,
                                "scope": "host",
                                "reason": "主机保留记录归属其他实例，未释放",
                                "occupancyKept": True,
                            }
                        )
                    elif str(row["state"]) == "released":
                        host_state = "released"
                    else:
                        sql = (
                            "UPDATE host_visibility_reservations SET state = 'released', "
                            "released_at = ?, release_confirmed_by = 'port-migration', "
                            "release_reason = ? WHERE port = ? AND address_family = ? "
                            "AND listen_host = ? AND alias = '' AND workspace_id = ? "
                            "AND instance_id = ? AND state = 'reserved' AND reserved_at = ?"
                        )
                        params = [
                            now,
                            reason,
                            port,
                            family,
                            host,
                            str(workspace_id),
                            iid,
                            str(row["reserved_at"]),
                        ]
                        if identity:
                            sql = sql.replace(
                                "AND reserved_at = ?",
                                "AND instance_identity = ? AND reserved_at = ?",
                            )
                            params.insert(len(params) - 1, identity)
                        conn.execute(sql, params)
                        conn.commit()
                        check = conn.execute(
                            "SELECT workspace_id, instance_id, state "
                            "FROM host_visibility_reservations WHERE port = ? "
                            "AND address_family = ? AND listen_host = ? AND alias = ''",
                            (port, family, host),
                        ).fetchone()
                        if (
                            check is not None
                            and str(check["workspace_id"]) == str(workspace_id)
                            and str(check["instance_id"]) == iid
                            and str(check["state"]) == "released"
                        ):
                            host_state = "released"
                        else:
                            issues.append(
                                {
                                    "port": port,
                                    "scope": "host",
                                    "reason": "主机保留释放回读未确认",
                                    "occupancyKept": True,
                                }
                            )
            finally:
                conn.close()
        except sqlite3.Error as exc:
            host_state = "error"
            issues.append(
                {
                    "port": port,
                    "scope": "host",
                    "reason": f"主机保留释放失败：{exc}",
                    "occupancyKept": True,
                }
            )
    result["host"] = host_state
    local_ok = local_state in ("released", "absent", "no_db", "no_table")
    host_ok = host_state in ("released", "absent", "no_ledger", "no_table")
    result["ok"] = local_ok and host_ok and not issues
    return result


def _release_tracked_reservations(
    workspace: Any, journal: dict[str, Any]
) -> list[dict[str, Any]]:
    """清理尚未提交的临时目标保留；失败项保留为风险而非静默吞掉。"""
    from local_webpage_access.registry import Registry

    issues: list[dict[str, Any]] = []
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    planned_ws = str((journal.get("plan") or {}).get("workspaceId") or "")
    if not planned_ws:
        issues.append(
            {
                "reason": "迁移记录缺少工作区 ID，停止释放资源",
                "expectedWorkspaceId": "",
                "actualWorkspaceId": None,
                "workspaceIdentity": True,
                "occupancyKept": True,
            }
        )
        return issues
    actual_ws: str | None = None
    if db_path.is_file():
        try:
            reg_meta = Registry(db_path)
            reg_meta.open()
            try:
                actual_ws = reg_meta.get_workspace_id()
            finally:
                reg_meta.close()
        except Exception as exc:  # noqa: BLE001
            issues.append(
                {
                    "reason": f"无法核对工作区身份，停止释放资源：{exc}",
                    "workspaceIdentity": True,
                    "occupancyKept": True,
                }
            )
            return issues
    if not actual_ws or planned_ws != actual_ws:
        issues.append(
            {
                "reason": "工作区 ID 与迁移记录不符，停止释放资源",
                "expectedWorkspaceId": planned_ws,
                "actualWorkspaceId": actual_ws,
                "workspaceIdentity": True,
                "occupancyKept": True,
            }
        )
        return issues
    for entry in reversed(journal.get("reserved") or []):
        if not isinstance(entry, dict) or not (
            entry.get("newly_created") or entry.get("ports_newly_created")
        ):
            continue
        port = int(entry.get("port") or 0)
        iid = str(entry.get("instance_id") or "")
        entry_issues: list[dict[str, Any]] = []

        def _release_backend_port() -> None:
            if not db_path.is_file():
                return
            try:
                reg = Registry(db_path)
                reg.open()
                try:
                    owner = reg.port_owner(port)
                    if owner is None or owner != iid:
                        # 已释放或已被其他归属接管：不删除他人登记，视为本项清理完成。
                        return
                    with reg.txn() as tx:
                        tx.execute(
                            "DELETE FROM ports WHERE port = ? AND instance_id = ?",
                            (port, iid),
                        )
                    after = reg.port_owner(port)
                    if after is not None:
                        entry_issues.append(
                            {
                                "port": port,
                                "reason": "端口登记释放回读未确认",
                                "occupancyKept": True,
                            }
                        )
                finally:
                    reg.close()
            except Exception as exc:  # noqa: BLE001
                entry_issues.append(
                    {
                        "port": port,
                        "reason": f"端口登记释放失败：{exc}",
                        "occupancyKept": True,
                    }
                )

        if entry.get("kind") == "backend":
            _release_backend_port()
        elif entry.get("kind") == "private_dedicated":
            if entry.get("newly_created"):
                res = _mark_temp_dedicated_released(
                    workspace, entry, workspace_id=actual_ws
                )
                entry["releaseResults"] = {
                    "local": res.get("local"),
                    "host": res.get("host"),
                }
                entry_issues.extend(res.get("issues") or [])
            if entry.get("ports_newly_created"):
                _release_backend_port()
        if entry_issues:
            entry["released"] = False
            entry["releaseErrors"] = entry_issues
            issues.extend(entry_issues)
        else:
            entry["released"] = True
            entry.pop("releaseErrors", None)
    return issues


def _default_route_applier(
    workspace: Any, config: Config, gateway: Any = None
) -> dict[str, Any]:
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        if gateway is not None and callable(getattr(gateway, "sync_workspace_routes", None)):
            return gateway.sync_workspace_routes()
        from local_webpage_access.visibility_gateway_adapter import (
            StaticVisibilityGateway,
        )

        return StaticVisibilityGateway(workspace, config).sync_workspace_routes()
    from local_webpage_access.models import InstanceManifest
    from local_webpage_access.registry import Registry
    from local_webpage_access.static_gateway import StaticGateway

    gw = StaticGateway(workspace, config)
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    # 旧模型迁移必须按新配置/新端口重新生成站点与别名片段，避免残留旧端口监听。
    if db_path.is_file():
        reg = Registry(db_path)
        reg.open()
        try:
            for row in reg.list_instances():
                iid = str(row.get("id") or "")
                if not iid:
                    continue
                mpath = root / "apps" / iid / "local-web.json"
                if not mpath.is_file():
                    continue
                try:
                    manifest = InstanceManifest.load(mpath)
                except Exception:  # noqa: BLE001
                    continue
                # 迁移只改端口，不改启停状态：已停止/未确认的实例不得借此上线。
                status = str(row.get("status") or manifest.status.value)
                desired = str(row.get("desired_state") or manifest.desiredState.value)
                stopped = desired == "stopped" or status in ("stopped", "pending")
                running = not stopped and status == "running"
                has_alias = workspace.app_alias_config(iid).is_file()
                static_cfg = getattr(manifest, "static", None)
                if static_cfg is not None and static_cfg.hostPort:
                    if stopped:
                        # 与 StaticGateway.disable 一致，连同残留片段一起移除。
                        gw.remove_site_config(iid)
                        gw.remove_alias_config(iid)
                        continue
                    public_dir = root / "apps" / iid / "public"
                    if public_dir.is_dir() and (running or gw.site_config_path(iid).is_file()):
                        entry_cfg = getattr(manifest, "entry", None)
                        gw.generate_site_config(
                            iid,
                            int(static_cfg.hostPort),
                            public_dir,
                            # BUG-1651：StaticConfig 无 spaFallback 字段；与其他路径一致，
                            # 前端构建 SPA 依据 manifest.entry.build 判定。
                            spa_fallback=bool(getattr(entry_cfg, "build", None)),
                            precompressed=bool(getattr(static_cfg, "precompressed", False)),
                        )
                    if getattr(static_cfg, "routeHost", None) and (running or has_alias):
                        gw.generate_alias_config(
                            iid, str(static_cfg.routeHost), int(static_cfg.hostPort)
                        )
                container_cfg = getattr(manifest, "container", None)
                if (
                    container_cfg is not None
                    and container_cfg.hostPort
                    and getattr(container_cfg, "routeHost", None)
                    # 容器停止时别名片段按既定语义保留，仅更新已有片段的端口。
                    and (running or has_alias)
                ):
                    gw.generate_alias_config(
                        iid, str(container_cfg.routeHost), int(container_cfg.hostPort)
                    )
        finally:
            reg.close()
    gw.write_main_config()
    if gw._admin_alive():
        # 旧模型重载错误绝不能静默吞掉，必须上抛触发回滚。
        gw.reload_all()
    return {"ok": True, "status": "verified", "legacy": True}


def _route_result_ok(result: Any) -> bool:
    if isinstance(result, bool):
        return result
    if not isinstance(result, dict):
        return False
    if result.get("ok") is False or result.get("verified") is False:
        return False
    if str(result.get("status") or "") in {
        "failed",
        "error",
        "mismatch",
        "blocked",
        "rolled_back",
    }:
        return False
    return bool(
        result.get("ok") is True
        or result.get("verified") is True
        or result.get("status") == "verified"
        or result.get("applied") is True
    )


def _apply_routes_for_config(
    workspace: Any,
    config: Config,
    *,
    route_applier: Any = None,
    gateway: Any = None,
    stage: str = "reload",
) -> dict[str, Any]:
    if callable(route_applier):
        result = route_applier(workspace, config)
    else:
        result = _default_route_applier(workspace, config, gateway=gateway)
    if not _route_result_ok(result):
        detail = ""
        if isinstance(result, dict):
            detail = str(
                result.get("detail")
                or result.get("error")
                or result.get("status")
                or result.get("unverifiedRoutes")
                or ""
            )
        raise PortMigrationError(
            f"路由重载/核实失败{('：' + detail) if detail else ''}",
            code="route_apply_failed",
            stage=stage,
        )
    return result if isinstance(result, dict) else {"ok": True, "status": "verified"}


def _default_service_restarter(name: str, workspace: Any, config: Config) -> bool:
    if name == "manager":
        from local_webpage_access import manager_service as ms

        state = ms.read_state(workspace)
        if state is not None and state.enabled:
            if not ms.stop_manager_internal(workspace):
                return False
            ms.start_manager(workspace, config)
        return True
    return True


def _switch_services(
    workspace: Any,
    journal: dict[str, Any],
    config: Config,
    *,
    service_restarter: Any = None,
) -> list[str]:
    restarted = list(journal.get("restartedServices") or [])
    fixed = _plan_fixed_items(journal.get("plan") or {})
    needs_manager = (
        (fixed.get("manager") or {}).get("classification") == RENUMBER
        or (fixed.get("managerHttps") or {}).get("classification") == RENUMBER
    )
    if needs_manager and not journal.get("servicesSwitched"):
        # restartedServices 记录回滚责任，只有 servicesSwitched 能证明切换已完成。
        if "manager" not in restarted:
            restarted.append("manager")
            journal["restartedServices"] = restarted
            _write_journal(workspace, journal)
        if callable(service_restarter):
            result = service_restarter("manager", workspace, config)
        else:
            result = _default_service_restarter("manager", workspace, config)
        if result is False or (
            isinstance(result, dict)
            and (result.get("ok") is False or result.get("verified") is False)
        ):
            raise PortMigrationError(
                "管理服务切换新端口失败，未能核实本机恢复通道",
                code="service_switch_failed",
                stage="commit",
            )
    return restarted


def _plan_new_endpoints(plan: dict[str, Any]) -> dict[tuple[str, int], dict[str, Any]]:
    endpoints: dict[tuple[str, int], dict[str, Any]] = {}
    for link in plan.get("links") or []:
        host = str(link.get("listen_host") or "")
        port = link.get("newPort")
        if (
            host
            and isinstance(port, int)
            and port > 0
            and link.get("status") != "closed_or_reconfirm"
        ):
            endpoints[(host, int(port))] = {
                **link,
                "endpointKind": "route",
                "address_family": link.get("address_family")
                or ("ipv6" if ":" in host else "ipv4"),
            }
    for item in plan.get("items") or []:
        if item.get("classification") != RENUMBER:
            continue
        target = item.get("targetPort")
        if not isinstance(target, int) or not (1 <= target <= 65535):
            continue
        if item.get("kind") == "backend":
            host = "127.0.0.1"
            endpoints.setdefault(
                (host, int(target)),
                {
                    "host": host,
                    "listen_host": host,
                    "newPort": int(target),
                    "scope": "backend",
                    "protocol": "tcp",
                    "kind": "backend",
                    "instance_id": item.get("instance_id"),
                    "instance_identity": item.get("instance_identity"),
                    "address_family": "ipv4",
                    "endpointKind": "backend",
                },
            )
        elif item.get("kind") == "private_dedicated":
            host = str(item.get("listen_host") or "")
            if not host:
                continue
            endpoints.setdefault(
                (host, int(target)),
                {
                    "host": host,
                    "listen_host": host,
                    "newPort": int(target),
                    "scope": "private",
                    "protocol": "tcp",
                    "kind": "private_dedicated",
                    "purpose": item.get("purpose"),
                    "instance_id": item.get("instance_id"),
                    "instance_identity": item.get("instance_identity"),
                    "address_family": item.get("address_family")
                    or ("ipv6" if ":" in host else "ipv4"),
                    "endpointKind": "private_dedicated",
                },
            )
    return endpoints


def _plan_old_endpoints(plan: dict[str, Any]) -> set[tuple[str, int]]:
    endpoints: set[tuple[str, int]] = set()
    for link in plan.get("links") or []:
        host = str(link.get("listen_host") or "")
        old_port = link.get("oldPort")
        if (
            host
            and isinstance(old_port, int)
            and old_port > 0
            and link.get("status") != "closed_or_reconfirm"
        ):
            endpoints.add((host, int(old_port)))
    for item in plan.get("items") or []:
        if item.get("classification") != RENUMBER:
            continue
        old = item.get("currentPort")
        if not isinstance(old, int) or old <= 0:
            continue
        if item.get("kind") == "backend":
            endpoints.add(("127.0.0.1", int(old)))
        elif item.get("kind") == "private_dedicated" and item.get("listen_host"):
            endpoints.add((str(item.get("listen_host")), int(old)))
    return endpoints


def _new_endpoint_set(plan: dict[str, Any]) -> set[tuple[str, int]]:
    return set(_plan_new_endpoints(plan))


def _is_local_host(host: str) -> bool:
    raw = str(host or "").strip().strip("[]")
    if not raw:
        return False
    if raw.lower() == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    try:
        import psutil

        for addrs in psutil.net_if_addrs().values():
            for addr in addrs:
                if str(addr.address).split("%")[0] == raw:
                    return True
    except Exception:  # noqa: BLE001
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            if isinstance(info[4], tuple) and str(info[4][0]).split("%")[0] == raw:
                return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _migration_listener_state(host: str, port: int) -> str:
    """迁移核实用监听状态：本机地址 fail-closed；非本机地址不存在本机监听。"""
    from local_webpage_access.visibility_apply import listener_socket_state

    state = listener_socket_state(host, port)
    if state != "unknown" or _is_local_host(host):
        return state
    wildcard = {"", "*", "0.0.0.0", "::", "[::]"}
    for item in _detect_listeners_lsof():
        if int(item.get("port") or 0) != int(port):
            continue
        item_host = str(item.get("host") or "").strip().strip("[]")
        if item_host in wildcard or item_host == str(host).strip().strip("[]"):
            return "open"
    return "closed"


def _check_old_listeners_closed(plan: dict[str, Any]) -> list[str]:
    new_endpoints = _new_endpoint_set(plan)
    still_open: list[str] = []
    checked: set[tuple[str, int]] = set()
    old_candidates: list[tuple[str, int]] = []
    for link in plan.get("links") or []:
        host = str(link.get("listen_host") or "")
        old_port = link.get("oldPort")
        if host and isinstance(old_port, int) and old_port > 0:
            old_candidates.append((host, int(old_port)))
    for item in plan.get("items") or []:
        if item.get("classification") != RENUMBER:
            continue
        old = item.get("currentPort")
        if not isinstance(old, int) or old <= 0:
            continue
        if item.get("kind") == "backend":
            old_candidates.append(("127.0.0.1", int(old)))
        elif item.get("kind") == "private_dedicated" and item.get("listen_host"):
            old_candidates.append((str(item.get("listen_host")), int(old)))
    # 旧模型或固定端口变更/关闭时，独立核查旧固定端口（如旧明文 8080、旧 TLS 8443/9443）。
    fixed_ports = ((plan.get("config") or {}).get("fixedPorts") or {})
    new_fixed_ports: set[int] = set()
    for fname in ("manager", "gatewayHttps", "gatewayPlain", "managerHttps"):
        fitem = fixed_ports.get(fname) or {}
        tport = fitem.get("targetPort")
        if isinstance(tport, int) and tport > 0:
            new_fixed_ports.add(int(tport))
    legacy_plain_detected = bool(
        ((plan.get("config") or {}).get("legacyPlaintext") or {}).get("detected")
    )
    for fname in ("manager", "gatewayHttps", "gatewayPlain", "managerHttps"):
        fitem = fixed_ports.get(fname) or {}
        cport = fitem.get("currentPort")
        tport = fitem.get("targetPort")
        if not isinstance(cport, int) or cport <= 0:
            continue
        closing_plain = (
            fname == "gatewayPlain" and legacy_plain_detected and plan.get("model") == "legacy"
        )
        if cport in new_fixed_ports and not closing_plain:
            continue
        if (
            fitem.get("classification") == RENUMBER
            or tport is None
            or (fname == "gatewayPlain" and legacy_plain_detected)
        ):
            old_candidates.append(("127.0.0.1", int(cport)))
            # 旧网关可能仅绑定某个私网 IP，回环连接被拒绝不能证明该监听也已关闭。
            for listener in (plan.get("inventory") or {}).get("listeners") or []:
                if listener.get("port") == cport:
                    host = str(listener.get("host") or "").strip("[]")
                    if host and host != "*":
                        old_candidates.append((host, cport))
    for host, old_port in old_candidates:
        key = (host, int(old_port))
        if key in new_endpoints or key in checked:
            continue
        checked.add(key)
        state = _migration_listener_state(host, int(old_port))
        if state != "closed":
            still_open.append(f"{host}:{old_port} ({state})")
    return still_open


def _verify_migration_result(
    workspace: Any,
    journal: dict[str, Any],
    plan: dict[str, Any],
    config: Config,
    result: dict[str, Any],
    *,
    verification_hook: Any = None,
) -> dict[str, Any]:
    still_open = _check_old_listeners_closed(plan)
    if still_open:
        raise PortMigrationError(
            "迁移后旧监听仍未关闭：" + ", ".join(still_open[:5]),
            code="old_listener_still_open",
            stage="verify",
        )
    # 再次核对未变更授权保持原样：不新增分享/远程管理。
    if callable(verification_hook):
        verdict = verification_hook(
            {
                "workspace": workspace,
                "config": config,
                "plan": plan,
                "result": result,
            }
        )
        if verdict is False or (
            isinstance(verdict, dict)
            and (
                verdict.get("ok") is False
                or verdict.get("verified") is False
            )
        ):
            detail = verdict.get("detail") if isinstance(verdict, dict) else ""
            raise PortMigrationError(
                f"迁移后地址核实未通过{('：' + str(detail)) if detail else ''}",
                code="verification_failed",
                stage="verify",
            )
    # 旧分享/需要关闭的 HTTP 链接：旧端口必须已经核实关闭（上面的 old listener 检查）。
    closed_links = [
        link
        for link in plan.get("links") or []
        if link.get("status") == "closed_or_reconfirm" and link.get("oldPort")
    ]
    for link in closed_links:
        host = str(link.get("listen_host") or "")
        port = int(link.get("oldPort") or 0)
        if host and port and _migration_listener_state(host, port) != "closed":
            raise PortMigrationError(
                f"已关闭/需重新确认的入口仍在监听：{host}:{port}",
                code="closed_entry_still_open",
                stage="verify",
            )
    return {"verified": True, "oldListenersClosed": True}


def _cleanup_old_resources(workspace: Any, journal: dict[str, Any]) -> dict[str, Any]:
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import release_reservation

    plan = journal.get("plan") or {}
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    cleanup: dict[str, Any] = {
        "releasedOldBackendPorts": [],
        "releasedOldDedicatedReservations": [],
        "risks": [],
    }
    reg = Registry(db_path)
    reg.open()
    try:
        planned_ws = str(plan.get("workspaceId") or "")
        actual_ws = reg.get_workspace_id()
        if not planned_ws or str(actual_ws or "") != planned_ws:
            cleanup["risks"].append(
                {
                    "reason": "工作区 ID 与迁移记录不符或缺失，停止释放旧资源",
                    "expectedWorkspaceId": planned_ws,
                    "actualWorkspaceId": actual_ws,
                    "workspaceIdentity": True,
                    "occupancyKept": True,
                }
            )
            return cleanup
        for item in plan.get("items") or []:
            if item.get("classification") != RENUMBER or not isinstance(item.get("targetPort"), int):
                continue
            old = int(item.get("currentPort") or 0)
            new = int(item["targetPort"])
            if not old or old == new:
                continue
            iid = str(item.get("instance_id") or "")
            if item.get("kind") == "backend":
                try:
                    released_here = False
                    with reg.txn() as tx:
                        row = tx.execute(
                            "SELECT instance_id FROM ports WHERE port = ?", (old,)
                        ).fetchone()
                        if row is not None and str(row["instance_id"]) == iid:
                            tx.execute(
                                "DELETE FROM ports WHERE port = ? AND instance_id = ?",
                                (old, iid),
                            )
                            released_here = True
                    # M20：提交后回读确认才计为已释放。
                    if released_here and reg.port_owner(old) is None:
                        cleanup["releasedOldBackendPorts"].append(
                            {"instance_id": iid, "port": old}
                        )
                    elif released_here:
                        cleanup["risks"].append(
                            {
                                "port": old,
                                "instance_id": iid,
                                "reason": "旧后端端口登记释放回读未确认",
                                "occupancyKept": True,
                            }
                        )
                except Exception as exc:  # noqa: BLE001
                    cleanup["risks"].append(
                        {
                            "port": old,
                            "instance_id": iid,
                            "reason": f"旧后端端口登记释放失败：{exc}",
                            "occupancyKept": True,
                        }
                    )
            elif item.get("kind") == "private_dedicated":
                family = str(item.get("address_family") or "ipv4")
                listen_host = str(item.get("listen_host") or "")
                try:
                    row = reg._fetchone(
                        "SELECT * FROM visibility_reservations WHERE port = ? "
                        "AND address_family = ? AND listen_host = ? AND alias = '' "
                        "AND state = 'reserved' AND instance_id = ?",
                        (old, family, listen_host, iid),
                    )
                    if row is not None:
                        released_row = release_reservation(
                            reg,
                            port=old,
                            address_family=family,
                            listen_host=listen_host,
                            verified_clear=True,
                            confirmed_by="port-migration",
                            release_reason=f"port migration old dedicated port cleanup ({journal.get('operationId')})",
                            release_evidence={
                                "active_connections": 0,
                                "backend_clear": True,
                                "external_mapping": "confirmed_removed",
                            },
                        )
                        if str(released_row.get("state") or "") != "released":
                            raise RuntimeError("保留记录回读未确认 released")
                        cleanup["releasedOldDedicatedReservations"].append(
                            {
                                "instance_id": iid,
                                "scope": item.get("scope"),
                                "purpose": item.get("purpose"),
                                "port": old,
                            }
                        )
                    if iid and reg.port_owner(old) == iid:
                        with reg.txn() as tx:
                            tx.execute(
                                "DELETE FROM ports WHERE port = ? AND instance_id = ?",
                                (old, iid),
                            )
                        if reg.port_owner(old) is not None:
                            cleanup["risks"].append(
                                {
                                    "port": old,
                                    "instance_id": iid,
                                    "reason": "旧专口端口登记释放回读未确认",
                                    "occupancyKept": True,
                                }
                            )
                except Exception as exc:  # noqa: BLE001 — 未核实清理保留占用与风险
                    cleanup["risks"].append(
                        {
                            "port": old,
                            "instance_id": iid,
                            "scope": item.get("scope"),
                            "purpose": item.get("purpose"),
                            "reason": f"旧专口保留未释放：{exc}",
                            "occupancyKept": True,
                        }
                    )
    finally:
        reg.close()
    return cleanup


_PORT_CONFIG_RESTORE_KEYS: tuple[tuple[str, ...], ...] = (
    ("managerPort",),
    ("managerHost",),
    ("gatewayTlsPort",),
    ("managerTlsPort",),
    ("staticGatewayPort",),
    ("gatewayPlainPort",),
    ("portPool", "start"),
    ("portPool", "end"),
)

def _config_field_state(data: dict[str, Any], keys: tuple[str, ...]) -> tuple[bool, Any]:
    cursor: Any = data
    for key in keys:
        if not isinstance(cursor, dict) or key not in cursor:
            return False, None
        cursor = cursor[key]
    return True, cursor


def _config_field_states_from_dict(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = {}
    for keys in _PORT_CONFIG_RESTORE_KEYS:
        present, value = _config_field_state(data, keys)
        states["/".join(keys)] = {"present": present, "value": value}
    return states


def _config_field_states_from_path(path: Path) -> dict[str, dict[str, Any]] | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return _config_field_states_from_dict(data) if isinstance(data, dict) else None


def _record_migrated_config_states(workspace: Any, journal: dict[str, Any]) -> None:
    """记录本次迁移写入后的端口字段状态，供回滚区分迁移改动与迁移后的人工更新。"""
    root = Path(getattr(workspace, "root", workspace))
    cfg_path = Path(getattr(workspace, "config_path", root / "local-web.yml"))
    states = _config_field_states_from_path(cfg_path)
    if states is not None:
        journal["migratedConfigFields"] = states
        _write_journal(workspace, journal)


_LIVE_SERVICE_STATE_FILES: frozenset[str] = frozenset(
    {
        "run/gateway.json",
        "run/manager.json",
        "run/daemon.json",
    }
)


def _validate_snapshot_for_journal(
    workspace: Any, journal: dict[str, Any]
) -> tuple[Path, dict[str, Any]]:
    """校验本次操作确实完成了备份且快照与当前 operationId / previewDigest 严格匹配。"""
    if journal.get("backupFailed") or not _stage_done(journal, "backup"):
        raise PortMigrationError(
            "本次迁移尚未完成备份，拒绝使用其他操作的快照执行回滚",
            code="snapshot_mismatch",
            stage="rollback",
        )
    snap_dir = Path(str(journal.get("snapshotDir") or _snapshot_root(workspace)))
    manifest_path = snap_dir / "snapshot.json"
    if not manifest_path.is_file():
        raise PortMigrationError("迁移快照缺失，无法回滚", code="rollback_failed", stage="rollback")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PortMigrationError(
            f"迁移快照清单损坏：{exc}", code="rollback_failed", stage="rollback"
        ) from exc
    if not isinstance(manifest, dict):
        raise PortMigrationError("迁移快照清单格式无效", code="rollback_failed", stage="rollback")
    expected_op = str(journal.get("operationId") or "")
    actual_op = str(manifest.get("operationId") or "")
    expected_digest = str(journal.get("previewDigest") or "")
    actual_digest = str(manifest.get("previewDigest") or "")
    if not expected_op or actual_op != expected_op:
        raise PortMigrationError(
            f"迁移快照操作标识不匹配（期望 {expected_op}，快照为 {actual_op or '空'}），拒绝使用异操作快照",
            code="snapshot_mismatch",
            stage="rollback",
        )
    if not expected_digest or actual_digest != expected_digest:
        raise PortMigrationError(
            "迁移快照预览摘要不匹配，拒绝使用异操作快照",
            code="snapshot_mismatch",
            stage="rollback",
        )
    return snap_dir, manifest


_INSTANCE_STABLE_COLUMNS: tuple[str, ...] = (
    "name",
    "version",
    "kind",
    "runtime",
    "serving_mode",
    "resource_profile",
    "stack_json",
    "has_database",
    "database_type",
    "database_json",
    "app_path",
    "source_zip_path",
)

# 运行期观测/自愈为了刷新状态会改写这些字段；不视为迁移后用户对实例的实质更新。
_MANIFEST_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "updatedAt",
        "status",
        "desiredState",
        "lastStartedAt",
        "lastHealthCheckAt",
        "lastError",
        "lastOperation",
        "aliasLiveVerifiedAt",
        "aliasLiveVerifiedFor",
        "aliasGuardCheckedAt",
        "aliasGuardResult",
        "aliasGuardError",
        "aliasProbeCoverage",
        "consecutiveReconcileFailures",
        "reconcileNextRetryAt",
        "reconcileCircuitManual",
    }
)


_NETWORK_VOLATILE_KEYS: frozenset[str] = frozenset(
    {
        "hostPort",
        "localhostUrl",
        "lanUrl",
        "routeUrl",
        "hostLanUrl",
        "healthUrl",
        "externalLanObservation",
    }
)


def _manifest_compare_view(data: Any) -> Any:
    """扣除迁移改写的 hostPort 与运行期观测/派生 URL 字段后，返回可比较的 manifest 视图。"""
    if not isinstance(data, dict):
        return data
    cleaned: dict[str, Any] = {
        key: value for key, value in data.items() if key not in _MANIFEST_VOLATILE_KEYS
    }
    for section in ("static", "container", "network"):
        block = cleaned.get(section)
        if isinstance(block, dict):
            block = dict(block)
            block.pop("hostPort", None)
            if section == "container":
                # BUG-1655：迁移阶段 --force-recreate 与后续 start/restart 都会更换
                # 运行期 containerId，不视为迁移后配置/镜像变更（imageId 仍参与比对）。
                block.pop("containerId", None)
            if section == "network":
                for volatile_key in _NETWORK_VOLATILE_KEYS:
                    block.pop(volatile_key, None)
            cleaned[section] = block
    return cleaned


def _check_no_post_migration_instances(
    workspace: Any, snap_dir: Path, manifest: dict[str, Any]
) -> None:
    """检测迁移后对现场实例的新增/删除/重建或配置更新；存在则拒绝整库回滚覆盖。"""
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    db_snapshot = snap_dir / str(manifest.get("dbFile") or "registry.db")
    stable_select = ", ".join(f"i.{col}" for col in _INSTANCE_STABLE_COLUMNS)

    def instance_states(path: Path) -> dict[str, tuple[Any, ...]]:
        conn = _connect_ro(path)
        if conn is None:
            raise FileNotFoundError(path)
        with contextlib.closing(conn):
            # 单次读取实例身份与稳定配置列。旧版 Registry 没有身份表时以创建时间区分重建。
            if _table_exists(conn, "visibility_identities"):
                query = (
                    f"SELECT i.id, i.created_at, v.identity, {stable_select} "
                    "FROM instances i "
                    "LEFT JOIN visibility_identities v ON i.id = v.instance_id"
                )
            else:
                query = f"SELECT i.id, i.created_at, NULL, {stable_select} FROM instances i"
            return {str(row[0]): tuple(row[1:]) for row in conn.execute(query)}

    try:
        snapshot = instance_states(db_snapshot)
        live = instance_states(db_path)
    except (sqlite3.Error, OSError) as exc:
        raise PortMigrationError(
            f"无法比对现场与快照的实例身份，拒绝整库回滚：{exc}",
            code="rollback_failed",
            stage="rollback",
        ) from exc
    changed = {
        iid for iid in live.keys() | snapshot.keys() if live.get(iid) != snapshot.get(iid)
    }

    # BUG-1649：仅比对 id/created_at/identity 会漏掉迁移后的重命名、版本/配置更新，
    # 整库回滚会静默覆盖这些实例数据；同时检查 manifest 的稳定配置字段。
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    for iid in live.keys() & snapshot.keys():
        rel = files.get(f"apps/{iid}/local-web.json")
        snap_manifest = snap_dir / str(rel) if rel else None
        live_manifest = root / "apps" / iid / "local-web.json"
        snap_exists = bool(snap_manifest and snap_manifest.is_file())
        live_exists = live_manifest.is_file()
        if snap_exists != live_exists:
            changed.add(iid)
            continue
        if not snap_exists or snap_manifest is None:
            continue
        try:
            snap_view = _manifest_compare_view(
                json.loads(snap_manifest.read_text(encoding="utf-8"))
            )
            live_view = _manifest_compare_view(
                json.loads(live_manifest.read_text(encoding="utf-8"))
            )
        except (OSError, ValueError):
            changed.add(iid)
            continue
        if snap_view != live_view:
            changed.add(iid)

    ordered = sorted(changed)
    if ordered:
        raise PortMigrationError(
            "检测到迁移后新增、删除、重建或更新的实例（"
            + ", ".join(ordered[:5])
            + "），拒绝整库回滚覆盖迁移外数据",
            code="post_migration_writes_detected",
            stage="rollback",
        )


def _strip_port_config_fields(data: dict[str, Any]) -> dict[str, Any]:
    copied = dict(data)
    for keys in _PORT_CONFIG_RESTORE_KEYS:
        if len(keys) == 1:
            copied.pop(keys[0], None)
        elif len(keys) == 2 and isinstance(copied.get(keys[0]), dict):
            sub = dict(copied[keys[0]])
            sub.pop(keys[1], None)
            if sub:
                copied[keys[0]] = sub
            else:
                copied.pop(keys[0], None)
    return copied


def _restore_config_port_fields_from_snapshot(
    snap_cfg_path: Path,
    live_cfg_path: Path,
    *,
    migrated_fields: dict[str, Any] | None = None,
    preserve_tightened: bool = True,
) -> None:
    """回滚 local-web.yml 时只还原端口相关字段，保留迁移后修改的非端口配置与安全收紧。"""
    if not live_cfg_path.is_file():
        _copy_atomic_bytes(snap_cfg_path, live_cfg_path)
        return
    try:
        snap_data = yaml.safe_load(snap_cfg_path.read_text(encoding="utf-8"))
        live_data = yaml.safe_load(live_cfg_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        _copy_atomic_bytes(snap_cfg_path, live_cfg_path)
        return
    if not isinstance(snap_data, dict) or not isinstance(live_data, dict):
        _copy_atomic_bytes(snap_cfg_path, live_cfg_path)
        return
    if snap_data == live_data:
        # 数据完全一致（如迁移途中自动回滚），按快照原字节还原以保留格式/注释。
        _copy_atomic_bytes(snap_cfg_path, live_cfg_path)
        return

    def migrated_state(keys: tuple[str, ...]) -> tuple[bool, Any] | None:
        if not isinstance(migrated_fields, dict):
            return None
        entry = migrated_fields.get("/".join(keys))
        if not isinstance(entry, dict) or "present" not in entry:
            return None
        return bool(entry.get("present")), entry.get("value")

    updates: list[tuple[tuple[str, ...], Any]] = []
    for keys in _PORT_CONFIG_RESTORE_KEYS:
        snap_present, snap_value = _config_field_state(snap_data, keys)
        live_present, live_value = _config_field_state(live_data, keys)
        if keys == ("managerHost",) and preserve_tightened:
            # BUG-1650：回滚不得把迁移后收紧的管理监听地址放宽回 0.0.0.0。
            snap_host = str(snap_value) if snap_present and snap_value is not None else "0.0.0.0"
            live_host = str(live_value) if live_present and live_value is not None else "0.0.0.0"
            if "127.0.0.1" in (snap_host, live_host):
                target_present, target_value = True, "127.0.0.1"
            else:
                target_present, target_value = snap_present, snap_value
        else:
            migrated = migrated_state(keys)
            if migrated is not None and (live_present, live_value) != migrated:
                # 该字段在迁移后又被人为修改：保留现场值，不回退覆盖。
                continue
            target_present, target_value = snap_present, snap_value
        if target_present:
            if not live_present or live_value != target_value:
                updates.append((keys, target_value))
        elif live_present:
            # 快照缺省该键：删除迁移新增键，让读取层默认值生效；绝不写成 null。
            updates.append((keys, _CONFIG_DELETE))
    if not updates:
        return
    merged = _apply_config_updates_to_dict(live_data, updates)
    if merged == snap_data:
        _copy_atomic_bytes(snap_cfg_path, live_cfg_path)
        return
    # BUG-1657：回滚局部还原后的配置必须先通过 Config.from_dict 校验；
    # 校验失败直接中止，绝不把 LWA 无法加载的冲突 local-web.yml 写回磁盘。
    try:
        Config.from_dict(dict(merged))
    except Exception as exc:  # noqa: BLE001
        raise PortMigrationError(
            f"回滚局部还原后的配置未通过校验：{exc}",
            code="config_invalid",
            stage="rollback",
        ) from exc
    try:
        _rewrite_config_values(live_cfg_path, updates)
    except PortMigrationError:
        raise
    except Exception:  # noqa: BLE001 — 仅格式局部改写失败时用已校验的 merged 回写，不覆盖非端口配置
        from local_webpage_access.atomic_io import atomic_write_text

        atomic_write_text(
            live_cfg_path,
            yaml.safe_dump(
                merged,
                allow_unicode=True,
                sort_keys=False,
                default_flow_style=False,
            ),
        )


def _preserve_stopped_instance_states(workspace: Any, live_auth: dict[str, Any]) -> None:
    """保留迁移后已被主动停止的实例状态，避免回滚覆盖 manifest 后把已停容器重新拉起。"""
    from local_webpage_access.atomic_io import atomic_write_text
    from local_webpage_access.registry import Registry

    instance_states = (
        live_auth.get("instanceStates") if isinstance(live_auth, dict) else None
    )
    if not isinstance(instance_states, dict) or not instance_states:
        return
    root = Path(getattr(workspace, "root", workspace))
    stopped_ids: dict[str, dict[str, Any]] = {}
    for iid, st in instance_states.items():
        if not isinstance(st, dict):
            continue
        desired = str(st.get("desiredState") or "").lower()
        status = str(st.get("status") or "").lower()
        db_desired = str(st.get("db_desired_state") or "").lower()
        db_status = str(st.get("db_status") or "").lower()
        if desired == "stopped" or status == "stopped" or db_desired == "stopped" or db_status == "stopped":
            stopped_ids[str(iid)] = st
    if not stopped_ids:
        return
    for iid, st in stopped_ids.items():
        mpath = root / "apps" / iid / "local-web.json"
        if mpath.is_file():
            try:
                mdata = json.loads(mpath.read_text(encoding="utf-8"))
                if isinstance(mdata, dict):
                    if str(st.get("desiredState") or "").lower() == "stopped":
                        mdata["desiredState"] = "stopped"
                    if str(st.get("status") or "").lower() == "stopped":
                        mdata["status"] = "stopped"
                    atomic_write_text(
                        mpath,
                        json.dumps(mdata, ensure_ascii=False, indent=2) + "\n",
                    )
            except (OSError, ValueError):
                pass
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    if db_path.is_file():
        reg = Registry(db_path)
        reg.open()
        try:
            with reg.txn() as tx:
                for iid, st in stopped_ids.items():
                    if str(st.get("db_desired_state") or st.get("desiredState") or "").lower() == "stopped":
                        tx.execute(
                            "UPDATE instances SET desired_state = 'stopped' WHERE id = ?",
                            (iid,),
                        )
                    if str(st.get("db_status") or st.get("status") or "").lower() == "stopped":
                        tx.execute(
                            "UPDATE instances SET status = 'stopped' WHERE id = ?",
                            (iid,),
                        )
        finally:
            reg.close()


def _restore_snapshot_files(
    workspace: Any,
    snap_dir: Path,
    manifest: dict[str, Any],
    *,
    journal: dict[str, Any] | None = None,
    preserve_tightened: bool = True,
) -> None:
    root = Path(getattr(workspace, "root", workspace))
    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    # 先校验并还原 local-web.yml：若存在端口冲突（BUG-1657）在改动其他文件前即中止。
    ordered_items = sorted(
        files.items(),
        key=lambda item: (0 if str(item[0]).replace("\\", "/") == "local-web.yml" else 1, str(item[0])),
    )
    for rel, snap_rel in ordered_items:
        rel_norm = str(rel).replace("\\", "/")
        src = snap_dir / str(snap_rel)
        dst = root / str(rel)
        if not src.is_file():
            raise PortMigrationError(
                f"快照缺少文件 {rel}，无法回滚", code="rollback_failed"
            )
        if rel_norm == "local-web.yml":
            # 仅还原端口迁移涉及的字段，保留迁移后收紧的可见范围与工作区配置。
            _restore_config_port_fields_from_snapshot(
                src,
                dst,
                migrated_fields=(
                    journal.get("migratedConfigFields") if isinstance(journal, dict) else None
                ),
                preserve_tightened=preserve_tightened,
            )
            continue
        if rel_norm in _LIVE_SERVICE_STATE_FILES and dst.is_file():
            # 保留现场服务启停意图与当前 PID，不把旧 PID 或已停服务的 enabled=true 覆盖回来。
            continue
        _copy_atomic_bytes(src, dst)
    db_snapshot = snap_dir / str(manifest.get("dbFile") or "registry.db")
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    _restore_sqlite_file(db_snapshot, db_path)


def _close_legacy_plaintext_after_restore(workspace: Any, journal: dict[str, Any]) -> None:
    plan = journal.get("plan") or {}
    if journal.get("legacy_plaintext_choice") != "close":
        return
    if not bool(((plan.get("config") or {}).get("legacyPlaintext") or {}).get("detected")):
        return
    cfg = load_config(workspace)
    updates: list[tuple[tuple[str, ...], Any]] = [(("gatewayPlainPort",), None)]
    if getattr(cfg, "visibility", None) is None and cfg.staticGatewayPort is not None:
        updates.append((("staticGatewayPort",), None))
    _rewrite_config_values(Path(workspace.config_path), updates)


def _reserve_new_port_risk(workspace: Any, journal: dict[str, Any], link: dict[str, Any]) -> bool:
    """回滚后新端口仍开放时保留占用，防止其他分配复用同一风险端口。"""
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_store import reserve_resource

    port = link.get("newPort")
    if not isinstance(port, int) or port <= 0:
        return False
    host = str(link.get("listen_host") or "")
    iid = str(link.get("instance_id") or "")
    identity = str(link.get("instance_identity") or "")
    plan = journal.get("plan") or {}
    root = Path(getattr(workspace, "root", workspace))
    db_path = Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
    reg = Registry(db_path)
    reg.open()
    try:
        if link.get("scope") == "private":
            reserve_resource(
                reg,
                port=int(port),
                address_family=str(link.get("address_family") or ("ipv6" if ":" in host else "ipv4")),
                listen_host=host,
                instance_id=iid or "port-migration-risk",
                instance_identity=identity or None,
                purpose="migration_risk",
                reason=f"回滚后端口仍被监听，保留占用待人工核实 ({journal.get('operationId')})",
                workspace_id=plan.get("workspaceId") or None,
            )
        elif iid:
            if reg.port_owner(int(port)) is None:
                reg.allocate_port(iid, int(port))
        return True
    finally:
        reg.close()


def _begin_rollback_journal(
    workspace: Any,
    journal: dict[str, Any],
    *,
    reason: str,
    source: str,
    preserve_tightened: bool = False,
) -> dict[str, Any]:
    """W02/H8：先把回滚操作 ID、阶段与待恢复资源持久化，再执行可重入步骤。

    写日志失败直接上抛，调用方不得继续执行任何回滚资源改写。
    """
    from local_webpage_access.logging import now_iso

    if preserve_tightened:
        journal["preserveTightenedOnRollback"] = True
    all_steps = [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ]
    previous = journal.get("rollback") if isinstance(journal.get("rollback"), dict) else {}
    resumable = bool(
        previous
        and previous.get("operationId") == journal.get("operationId")
        and (
            str(previous.get("status") or "")
            in ("rolling_back", "rollback_failed")
            or previous.get("completedSteps")
        )
    )
    completed_steps = list(previous.get("completedSteps") or []) if resumable else []
    results = dict(previous.get("results") or {}) if resumable else {}
    pending_steps = [step for step in all_steps if step not in completed_steps]
    resources = (
        previous.get("resources")
        if resumable and isinstance(previous.get("resources"), dict)
        else {
            "reserved": list(journal.get("reserved") or []),
            "recreatedInstances": list(journal.get("recreatedInstances") or []),
            "restartedServices": list(journal.get("restartedServices") or []),
            "routeApplied": bool(journal.get("routeApplied")),
            "forwardStage": journal.get("stage"),
        }
    )
    rollback_state = {
        "status": "rolling_back",
        "operationId": journal.get("operationId"),
        "reason": reason,
        "source": source,
        "startedAt": (
            previous.get("startedAt")
            if resumable and previous.get("startedAt")
            else now_iso()
        ),
        "stage": str(previous.get("stage") or "begin") if resumable else "begin",
        "pendingSteps": pending_steps,
        "completedSteps": completed_steps,
        "results": results,
        "resources": resources,
    }
    if resumable:
        rollback_state["resumed"] = True
    journal["status"] = "rolling_back"
    journal["rollback"] = rollback_state
    _write_journal(workspace, journal)
    return rollback_state


def _mark_rollback_step(
    workspace: Any, journal: dict[str, Any], step: str, payload: Any = None
) -> None:
    rollback_state = journal.get("rollback")
    if not isinstance(rollback_state, dict):
        return
    completed = rollback_state.setdefault("completedSteps", [])
    if step not in completed:
        completed.append(step)
    pending = rollback_state.get("pendingSteps")
    if isinstance(pending, list) and step in pending:
        pending.remove(step)
    rollback_state["stage"] = step
    if payload is not None:
        rollback_state.setdefault("results", {})[step] = payload
    _write_journal(workspace, journal)


def _record_rollback_attempt(
    workspace: Any, journal: dict[str, Any], step: str, payload: Any = None
) -> None:
    """记录未通过核实/失败的尝试但不放入 completedSteps，供重试重做该步。"""
    rollback_state = journal.get("rollback")
    if not isinstance(rollback_state, dict):
        return
    pending = rollback_state.get("pendingSteps")
    if not isinstance(pending, list):
        pending = []
        rollback_state["pendingSteps"] = pending
    if step not in pending and step not in (rollback_state.get("completedSteps") or []):
        pending.append(step)
    rollback_state["stage"] = step
    if payload is not None:
        rollback_state.setdefault("results", {})[step] = payload
    _write_journal(workspace, journal)


def _rollback_runtime_and_files(
    workspace: Any,
    journal: dict[str, Any],
    *,
    route_applier: Any = None,
    gateway: Any = None,
    service_restarter: Any = None,
    preserve_tightened: bool = False,
) -> dict[str, Any]:
    snap_dir, manifest = _validate_snapshot_for_journal(workspace, journal)
    _check_no_post_migration_instances(workspace, snap_dir, manifest)
    rollback_state = (
        journal.get("rollback") if isinstance(journal.get("rollback"), dict) else {}
    )
    completed = set(str(x) for x in (rollback_state.get("completedSteps") or []))
    results = rollback_state.get("results") if isinstance(rollback_state.get("results"), dict) else {}
    all_steps = [
        "reservations_released",
        "files_restored",
        "containers_recreated",
        "routes_restored",
        "services_restarted",
        "listeners_verified",
    ]
    stage_idx = _stage_index(str(journal.get("stage") or "prepared"))
    need_route_rollback = bool(
        journal.get("routeApplied") or stage_idx >= _stage_index("config_written")
    )
    # W02/R04：只把已核实的步骤视为完成；失败/带风险步骤及其所有下游必须重做，
    # 旧日志中“尝试过但未核实”的 routes_restored 也在此剔除。
    sanitized = False
    blocked_downstream = False
    for step in all_steps:
        if step not in completed:
            blocked_downstream = True
            continue
        payload = results.get(step)
        verified = isinstance(payload, dict)
        if step == "routes_restored":
            verified = (
                verified
                and not payload.get("route_error")
                and (bool(payload.get("route_applied")) or not need_route_rollback)
            )
        elif step == "reservations_released":
            verified = verified and not payload.get("temp_issues")
        elif step == "containers_recreated":
            verified = verified and not payload.get("container_risks")
        elif step == "services_restarted":
            verified = verified and not payload.get("service_risks")
        elif step == "listeners_verified":
            verified = verified and not payload.get("listener_risks")
        if blocked_downstream or not verified:
            if step in completed:
                completed.discard(step)
                sanitized = True
            if step in results:
                results.pop(step, None)
                sanitized = True
            blocked_downstream = True
    if sanitized and isinstance(journal.get("rollback"), dict):
        journal["rollback"]["completedSteps"] = [
            step for step in all_steps if step in completed
        ]
        journal["rollback"]["pendingSteps"] = [
            step for step in all_steps if step not in completed
        ]
        journal["rollback"]["results"] = results
        _write_journal(workspace, journal)

    def _step(step: str, payload: Any = None) -> None:
        if isinstance(journal.get("rollback"), dict):
            _mark_rollback_step(workspace, journal, step, payload)

    # 1) 释放本次新建的临时保留（旧保留从未释放，保持原样）
    if "reservations_released" in completed:
        temp_issues = list((results.get("reservations_released") or {}).get("temp_issues") or [])
    else:
        temp_issues = _release_tracked_reservations(workspace, journal)
        if temp_issues:
            # M20：仍有未释放风险时该步骤不得标记 completed，保留待重试。
            _record_rollback_attempt(
                workspace, journal, "reservations_released", {"temp_issues": temp_issues}
            )
        else:
            _step("reservations_released", {"temp_issues": []})
    # 2) 捕获现场授权撤销与实例停止意图，恢复快照后保留撤销与停止优先
    if "files_restored" in completed:
        revocations = list((results.get("files_restored") or {}).get("revocations") or [])
        snap_default_lan = None
    else:
        live_auth = _capture_live_auth_state(workspace)
        snap_default_lan = _snapshot_default_lan_networks(workspace, snap_dir)
        _restore_snapshot_files(
            workspace,
            snap_dir,
            manifest,
            journal=journal,
            preserve_tightened=preserve_tightened,
        )
        _preserve_stopped_instance_states(workspace, live_auth)
        revocations = _preserve_live_revocations(
            workspace, live_auth, snapshot_default_lan=snap_default_lan
        )
        _close_legacy_plaintext_after_restore(workspace, journal)
        _step("files_restored", {"revocations": revocations})
    restored_config = load_config(workspace)
    backend_old_ports = {
        str(item.get("instance_id") or ""): int(item.get("currentPort") or 0)
        for item in (journal.get("plan") or {}).get("items") or []
        if item.get("kind") == "backend"
    }
    if "containers_recreated" in completed:
        container_risks = list(
            (results.get("containers_recreated") or {}).get("container_risks") or []
        )
    else:
        container_risks = []
        for iid in journal.get("recreatedInstances") or []:
            old_port = backend_old_ports.get(str(iid), 0)
            if not old_port:
                continue
            try:
                _recreate_migrated_container(workspace, str(iid), old_port)
            except Exception as exc:  # noqa: BLE001 — 回滚风险须显式保留
                container_risks.append(
                    {
                        "instance_id": str(iid),
                        "port": old_port,
                        "reason": f"回滚后容器旧端口映射恢复失败：{exc}",
                        "occupancyKept": True,
                    }
                )
        _step("containers_recreated", {"container_risks": container_risks})
    route_error: str | None = None
    route_applied = False
    if "routes_restored" in completed:
        stored_route = results.get("routes_restored") or {}
        route_applied = bool(stored_route.get("route_applied"))
        route_error = stored_route.get("route_error")
    else:
        if need_route_rollback:
            try:
                _apply_routes_for_config(
                    workspace,
                    restored_config,
                    route_applier=route_applier,
                    gateway=gateway,
                    stage="rollback",
                )
                route_applied = True
            except Exception as exc:  # noqa: BLE001
                route_error = str(exc)
            if route_applied:
                _step(
                    "routes_restored",
                    {"route_applied": True, "route_error": None},
                )
            elif isinstance(journal.get("rollback"), dict):
                _record_rollback_attempt(
                    workspace,
                    journal,
                    "routes_restored",
                    {"route_applied": False, "route_error": route_error},
                )
        else:
            _step(
                "routes_restored",
                {"route_applied": False, "route_error": None},
            )
    restarted = list(journal.get("restartedServices") or [])
    if "services_restarted" in completed:
        service_risks = list(
            (results.get("services_restarted") or {}).get("service_risks") or []
        )
    elif route_error:
        service_risks = []
    else:
        service_risks = []
        if restarted:
            for name in restarted:
                try:
                    if callable(service_restarter):
                        result = service_restarter(name, workspace, restored_config)
                    else:
                        result = _default_service_restarter(name, workspace, restored_config)
                    if result is False or (
                        isinstance(result, dict)
                        and (result.get("ok") is False or result.get("verified") is False)
                    ):
                        service_risks.append(
                            {"service": name, "reason": "回滚后服务切换旧端口失败"}
                        )
                except Exception as exc:  # noqa: BLE001
                    service_risks.append({"service": name, "reason": str(exc)})
        if service_risks:
            if isinstance(journal.get("rollback"), dict):
                _record_rollback_attempt(
                    workspace, journal, "services_restarted", {"service_risks": service_risks}
                )
        else:
            _step("services_restarted", {"service_risks": []})
    # 3) 核对新入口是否已关闭；未关闭则保留风险与占用
    plan_obj = journal.get("plan") or {}
    new_endpoint_map = _plan_new_endpoints(plan_obj)
    old_endpoints = _plan_old_endpoints(plan_obj)
    if "listeners_verified" in completed:
        listener_risks = list(
            (results.get("listeners_verified") or {}).get("listener_risks") or []
        )
    elif route_error:
        listener_risks = []
    else:
        listener_risks = []
        pre_open = {
            str(x) for x in (journal.get("preOpenNewEndpoints") or [])
        }
        for host, port in sorted(set(new_endpoint_map) - old_endpoints):
            if f"{host}:{port}" in pre_open:
                # 迁移开始前既有的其他进程监听不属于本次残留，不错误占用/标记风险
                continue
            state = _migration_listener_state(host, port)
            if state == "closed":
                continue
            context = new_endpoint_map[(host, port)]
            reserved = False
            try:
                reserved = _reserve_new_port_risk(workspace, journal, context)
            except Exception:  # noqa: BLE001
                reserved = False
            listener_risks.append(
                {
                    "host": host,
                    "port": port,
                    "scope": context.get("scope"),
                    "protocol": context.get("protocol"),
                    "kind": context.get("endpointKind") or context.get("kind"),
                    "reason": f"回滚后新监听仍未关闭（{state}），已保留风险与占用",
                    "occupancyKept": reserved,
                }
            )
        if listener_risks:
            if isinstance(journal.get("rollback"), dict):
                _record_rollback_attempt(
                    workspace, journal, "listeners_verified", {"listener_risks": listener_risks}
                )
        else:
            _step("listeners_verified", {"listener_risks": []})
    risks: list[dict[str, Any]] = list(container_risks)
    risks.extend(listener_risks)
    risks.extend(
        {"port": item.get("port"), "reason": item.get("reason"), "occupancyKept": True}
        for item in temp_issues
        if isinstance(item, dict)
    )
    risks.extend(service_risks)
    if route_error:
        rolled_status = "rollback_failed"
    elif risks:
        rolled_status = "rolled_back_with_risk"
    else:
        rolled_status = "rolled_back"
    final_state = (
        journal.get("rollback") if isinstance(journal.get("rollback"), dict) else {}
    )
    return {
        "status": rolled_status,
        "operationId": final_state.get("operationId") or journal.get("operationId"),
        "completedSteps": list(final_state.get("completedSteps") or []),
        "pendingSteps": list(final_state.get("pendingSteps") or []),
        "results": dict(final_state.get("results") or {}),
        "resources": dict(final_state.get("resources") or {}),
        "restoredConfig": str(getattr(workspace, "config_path", "")),
        "revocationsPreserved": revocations,
        "routeRollbackApplied": route_applied,
        "routeRollbackError": route_error,
        "risks": risks,
        "oldLinksRestored": sorted(
            f"{host}:{port}" for host, port in old_endpoints
        ),
    }


__all__ = [
    "CONFLICT",
    "JOURNAL_FILENAME",
    "JOURNAL_VERSION",
    "KEEP",
    "LOCK_FILENAME",
    "PREVIEW_VERSION",
    "PortMigrationError",
    "PortMigrationInterrupted",
    "RENUMBER",
    "SNAPSHOT_DIRNAME",
    "UNKNOWN_OWNER",
    "apply_port_migration",
    "port_migration_status",
    "preview_port_migration",
    "read_port_migration_journal",
    "rollback_port_migration",
]


def _restore_host_reservations_for_workspace(
    workspace: Any,
    snap_dir: Path,
    manifest: dict[str, Any],
    journal: dict[str, Any],
) -> list[dict[str, Any]]:
    """回滚快照后恢复本工作区旧主机保留；已被其他工作区占用的端口保留风险。"""
    from local_webpage_access.visibility_store import host_ledger_path

    issues: list[dict[str, Any]] = []
    host_file = manifest.get("hostLedgerFile")
    if not host_file:
        return issues
    snapshot = snap_dir / str(host_file)
    if not snapshot.is_file():
        return issues
    plan = journal.get("plan") or {}
    workspace_id = str(plan.get("workspaceId") or "")
    if not workspace_id:
        issues.append(
            {
                "port": 0,
                "host": "",
                "scope": "private",
                "reason": "迁移记录缺少工作区 ID，停止恢复主机保留",
                "expectedWorkspaceId": "",
                "actualWorkspaceId": None,
                "workspaceIdentity": True,
                "occupancyKept": True,
            }
        )
        return issues
    host_path = host_ledger_path()
    if not host_path.is_file():
        return issues
    attempted_workspace_check = False
    try:
        from local_webpage_access.registry import Registry

        root = Path(getattr(workspace, "root", workspace))
        reg = Registry(
            Path(getattr(workspace, "db_path", root / "registry" / "local-web.db"))
        )
        reg.open()
        try:
            actual_workspace_id = reg.get_workspace_id()
            attempted_workspace_check = True
            if not actual_workspace_id or str(actual_workspace_id) != workspace_id:
                issues.append(
                    {
                        "port": 0,
                        "host": "",
                        "scope": "private",
                        "reason": "工作区 ID 与迁移记录不符，停止恢复主机保留",
                        "expectedWorkspaceId": workspace_id,
                        "actualWorkspaceId": actual_workspace_id,
                        "workspaceIdentity": True,
                        "occupancyKept": True,
                    }
                )
                return issues
            workspace_id = str(actual_workspace_id)
        finally:
            reg.close()
    except Exception as exc:  # noqa: BLE001
        if not attempted_workspace_check:
            issues.append(
                {
                    "port": 0,
                    "host": "",
                    "scope": "private",
                    "reason": f"无法核对工作区身份，停止恢复主机保留：{exc}",
                    "workspaceIdentity": True,
                    "occupancyKept": True,
                }
            )
            return issues
    snap_conn = sqlite3.connect(str(snapshot), timeout=3.0)
    snap_conn.row_factory = sqlite3.Row
    cur_conn = sqlite3.connect(str(host_path), timeout=3.0)
    cur_conn.row_factory = sqlite3.Row
    try:
        try:
            snap_rows = snap_conn.execute(
                "SELECT * FROM host_visibility_reservations "
                "WHERE workspace_id = ? AND state = 'reserved'",
                (workspace_id,),
            ).fetchall()
            columns = [
                str(r[1])
                for r in snap_conn.execute(
                    "PRAGMA table_info(host_visibility_reservations)"
                ).fetchall()
            ]
        except sqlite3.Error as exc:
            issues.append(
                {
                    "port": 0,
                    "host": "",
                    "scope": "private",
                    "reason": f"读取主机保留快照失败，无法核实恢复：{exc}",
                    "occupancyKept": True,
                }
            )
            return issues
        for row in snap_rows:
            data = dict(row)
            key = (
                data["port"],
                data["address_family"],
                data["listen_host"],
                data["alias"],
            )
            existing = cur_conn.execute(
                "SELECT * FROM host_visibility_reservations "
                "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = ?",
                key,
            ).fetchone()
            if existing is None:
                placeholders = ",".join("?" for _ in columns)
                cur_conn.execute(
                    f"INSERT INTO host_visibility_reservations ({','.join(columns)}) "
                    f"VALUES ({placeholders})",
                    [data.get(c) for c in columns],
                )
            elif (
                str(existing["workspace_id"]) == workspace_id
                and str(existing["instance_id"]) == str(data.get("instance_id"))
                and str(existing["state"]) != "reserved"
            ):
                cur_conn.execute(
                    "UPDATE host_visibility_reservations SET state = 'reserved', "
                    "reserved_at = ?, released_at = NULL, release_confirmed_by = NULL, "
                    "release_reason = NULL, instance_identity = ?, purpose = ?, reason = ? "
                    "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = ?",
                    (
                        data.get("reserved_at"),
                        data.get("instance_identity"),
                        data.get("purpose"),
                        data.get("reason"),
                        *key,
                    ),
                )
            elif str(existing["state"]) == "reserved" and (
                str(existing["workspace_id"]) != workspace_id
                or str(existing["instance_id"]) != str(data.get("instance_id"))
            ):
                issues.append(
                    {
                        "port": int(data["port"]),
                        "host": str(data["listen_host"]),
                        "scope": "private",
                        "reason": "回滚时旧专口保留已被其他工作区占用，保留风险",
                        "occupancyKept": True,
                    }
                )
        cur_conn.commit()
    finally:
        cur_conn.close()
        snap_conn.close()
    return issues


def _journal_result_from_failure(
    journal: dict[str, Any],
    *,
    stage: str,
    code: str,
    message: str,
    rollback: dict[str, Any] | None,
) -> dict[str, Any]:
    status = (
        str(rollback.get("status"))
        if isinstance(rollback, dict) and rollback.get("status")
        else "failed"
    )
    return {
        "status": status,
        "operationId": journal.get("operationId"),
        "previewDigest": journal.get("previewDigest"),
        "stage": stage,
        "code": code,
        "detail": message,
        "rollback": rollback,
        "risks": list((rollback or {}).get("risks") or [])
        if isinstance(rollback, dict)
        else [],
        "recovery": journal.get("recovery"),
    }


def _auto_rollback(
    workspace: Any,
    journal: dict[str, Any],
    *,
    reason: str,
    route_applier: Any = None,
    gateway: Any = None,
    service_restarter: Any = None,
) -> dict[str, Any]:
    from local_webpage_access import logging as lwa_logging

    try:
        # W02/H8：与手动回滚共用入口，先把回滚意图/操作 ID/待恢复资源落盘，
        # 写日志失败即停止（不得在日志未落盘时改写文件/监听/登记）。
        _begin_rollback_journal(
            workspace, journal, reason=reason, source="auto"
        )
        result = _rollback_runtime_and_files(
            workspace,
            journal,
            route_applier=route_applier,
            gateway=gateway,
            service_restarter=service_restarter,
        )
        snap_dir = Path(str(journal.get("snapshotDir") or _snapshot_root(workspace)))
        manifest_path = snap_dir / "snapshot.json"
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            issues = _restore_host_reservations_for_workspace(
                workspace, snap_dir, manifest, journal
            )
            if issues:
                result["risks"] = list(result.get("risks") or []) + issues
                if result.get("status") == "rolled_back":
                    result["status"] = "rolled_back_with_risk"
        result["reason"] = reason
        result["at"] = lwa_logging.now_iso()
        journal["rollback"] = result
        journal["status"] = result["status"]
        _write_journal(workspace, journal)
        return result
    except Exception as exc:  # noqa: BLE001
        previous = (
            journal.get("rollback") if isinstance(journal.get("rollback"), dict) else {}
        )
        failed = {
            **previous,
            "status": "rollback_failed",
            "operationId": journal.get("operationId"),
            "reason": reason,
            "error": str(exc),
            "risks": list(previous.get("risks") or [])
            + [{"reason": f"自动回滚失败：{exc}", "occupancyKept": True}],
            "at": lwa_logging.now_iso(),
        }
        journal["rollback"] = failed
        journal["status"] = "rollback_failed"
        with contextlib.suppress(OSError):
            _write_journal(workspace, journal)
        return failed


def _preview_has_effective_work(preview: dict[str, Any]) -> bool:
    summary = preview.get("summary") or {}
    if summary.get("blocked") or preview.get("blockers"):
        # 存在阻断项绝不视为“无变更”，必须交给调用方按阻断/过期路径报错。
        return True
    for key in (
        "backendRenumber",
        "dedicatedRenumber",
        "httpsAliasRenumber",
        "sharesClosed",
        "sharesReconfirm",
    ):
        if int(summary.get(key) or 0) > 0:
            return True
    if bool(
        ((preview.get("config") or {}).get("legacyPlaintext") or {}).get("detected")
    ):
        return True
    pool = ((preview.get("config") or {}).get("fixedPorts") or {}).get("pool") or {}
    if (
        pool.get("currentStart") != pool.get("targetStart")
        or pool.get("currentEnd") != pool.get("targetEnd")
    ):
        return True
    for item in preview.get("items") or []:
        if item.get("classification") in (RENUMBER, CONFLICT):
            return True
    return False


def apply_port_migration(
    workspace: Any,
    config: Config | None = None,
    *,
    preview_digest: str,
    confirmed: bool = False,
    operation_id: str | None = None,
    legacy_plaintext_choice: str | None = None,
    gateway: Any = None,
    route_applier: Any = None,
    service_restarter: Any = None,
    fault_injector: Any = None,
    verification_hook: Any = None,
    listeners: list[dict[str, Any]] | None = None,
    host_reservations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """确认并执行端口收敛迁移：加锁、摘要复核、快照、预留、迁移、核实、提交。"""
    from local_webpage_access import logging as lwa_logging

    if not confirmed:
        raise PortMigrationError(
            "端口迁移需用户确认（confirmed=true）后才能执行",
            code="confirmation_required",
            stage="preflight",
        )
    if not isinstance(preview_digest, str) or not preview_digest.strip():
        raise PortMigrationError(
            "缺少迁移预览摘要，请先重新生成预览",
            code="stale_preview",
            stage="preflight",
        )
    root = Path(getattr(workspace, "root", workspace))
    op_input_id = str(operation_id).strip() if operation_id else None
    with _port_migration_lock(workspace):
        existing = read_port_migration_journal(workspace)
        resuming = False
        if existing and existing.get("status") == "in_progress" and (
            existing.get("failedStage") or isinstance(existing.get("rollback"), dict)
        ):
            # W02/H8：正向执行已失败/回滚意图可能未完整落盘时，绝不得续跑正向迁移；
            # 必须先完成回滚恢复。
            raise PortMigrationError(
                "上次端口迁移已失败且回滚未完成，禁止继续正向迁移；请先完成回滚恢复",
                code="rollback_incomplete",
                stage="preflight",
                result={
                    "status": existing.get("status"),
                    "operationId": existing.get("operationId"),
                    "stage": existing.get("stage"),
                    "failedStage": existing.get("failedStage"),
                },
            )
        if existing and existing.get("status") == "in_progress":
            if op_input_id and str(existing.get("operationId")) != op_input_id:
                # 已有未完成迁移时，不同 operation_id 一律拒绝（即使摘要相同），
                # 否则会穿透覆盖原日志与快照。
                raise PortMigrationError(
                    "存在未完成的端口迁移，拒绝使用不同操作标识覆盖；请使用原操作标识续跑或先回滚",
                    code="migration_in_progress",
                    stage="preflight",
                    result={
                        "status": "in_progress",
                        "operationId": existing.get("operationId"),
                        "stage": existing.get("stage"),
                    },
                )
            elif op_input_id and str(existing.get("previewDigest")) != preview_digest:
                # 未完成迁移遇到同 operation_id 但不同预览摘要：与 completed 分支对称，
                # 拒绝静默忽略错误摘要续跑。
                raise PortMigrationError(
                    "操作标识对应未完成的迁移，但预览摘要不一致；同一标识不能携带不同参数",
                    code="operation_id_conflict",
                    stage="preflight",
                    result={
                        "status": "operation_id_conflict",
                        "operationId": existing.get("operationId"),
                        "stage": existing.get("stage"),
                        "expectedDigest": existing.get("previewDigest"),
                        "actualDigest": preview_digest,
                    },
                )
            elif not op_input_id and str(existing.get("previewDigest")) != preview_digest:
                raise PortMigrationError(
                    "存在未完成的端口迁移，请使用相同操作标识续跑或先回滚",
                    code="migration_in_progress",
                    stage="preflight",
                    result={
                        "status": "in_progress",
                        "operationId": existing.get("operationId"),
                        "stage": existing.get("stage"),
                    },
                )
            else:
                resuming = True
                journal = existing
        elif existing and existing.get("status") in ("rolling_back", "rollback_failed"):
            raise PortMigrationError(
                "上次端口迁移回滚未完成或失败，禁止发起新迁移以免删除唯一迁移前快照；请先完成回滚恢复",
                code="rollback_incomplete",
                stage="preflight",
                result={
                    "status": existing.get("status"),
                    "operationId": existing.get("operationId"),
                    "stage": existing.get("stage"),
                },
            )
        elif existing and existing.get("status") == "completed":
            same_op = bool(
                op_input_id and str(existing.get("operationId")) == op_input_id
            )
            same_digest = str(existing.get("previewDigest")) == preview_digest
            if same_op and not same_digest:
                # 同一 operation_id 携带不同摘要：参数冲突，不得当作幂等成功。
                raise PortMigrationError(
                    "操作标识已用于已完成的迁移，但预览摘要不一致；同一标识不能携带不同参数",
                    code="operation_id_conflict",
                    stage="preflight",
                    result={
                        "status": "operation_id_conflict",
                        "operationId": existing.get("operationId"),
                        "expectedDigest": existing.get("previewDigest"),
                        "actualDigest": preview_digest,
                    },
                )
            if (same_op and same_digest) or (not op_input_id and same_digest):
                result = dict(existing.get("result") or {})
                result["idempotent"] = True
                return result
            try:
                current_preview = preview_port_migration(
                    workspace,
                    config=config,
                    listeners=listeners,
                    host_reservations=host_reservations,
                )
            except Exception:  # noqa: BLE001
                current_preview = None
            if (
                current_preview is not None
                and str(current_preview.get("digest") or "") == preview_digest
                and not current_preview.get("blockers")
                and not _preview_has_effective_work(current_preview)
            ):
                result = dict(existing.get("result") or {})
                result["idempotent"] = True
                return result
            journal = None
        else:
            journal = None

        if not resuming:
            fresh = preview_port_migration(
                workspace,
                config=config,
                listeners=listeners,
                host_reservations=host_reservations,
            )
            fresh_digest = str(fresh.get("digest"))
            if fresh_digest != preview_digest:
                raise PortMigrationError(
                    "迁移预览已过期（配置/端口/授权或运行状态发生变化），请重新预览确认",
                    code="stale_preview",
                    stage="preflight",
                    result={
                        "status": "stale_preview",
                        "expectedDigest": preview_digest,
                        "actualDigest": fresh_digest,
                        "blockers": list(fresh.get("blockers") or []),
                        "preview": fresh,
                    },
                )
            if fresh.get("blockers"):
                raise PortMigrationError(
                    "迁移预览存在阻断项，禁止执行："
                    + "；".join(str(b) for b in (fresh.get("blockers") or [])[:5]),
                    code="blocked",
                    stage="preflight",
                    result={
                        "status": "blocked",
                        "blockers": list(fresh.get("blockers") or []),
                        "previewDigest": fresh_digest,
                    },
                )
            legacy_detected = bool(
                ((fresh.get("config") or {}).get("legacyPlaintext") or {}).get(
                    "detected"
                )
            )
            if legacy_detected:
                if not legacy_plaintext_choice:
                    raise PortMigrationError(
                        "检测到旧模型全量明文入口，必须显式选择关闭（close），不会推导分享授权或改名继续明文",
                        code="legacy_plaintext_choice_required",
                        stage="preflight",
                        result={
                            "status": "blocked",
                            "legacyPlaintextRoutes": list(
                                fresh.get("legacyPlaintextRoutes") or []
                            ),
                            "previewDigest": fresh_digest,
                        },
                    )
                if legacy_plaintext_choice != "close":
                    raise PortMigrationError(
                        "旧模型全量明文只支持显式关闭（close）",
                        code="invalid_legacy_plaintext_choice",
                        stage="preflight",
                        result={
                            "status": "blocked",
                            "legacyPlaintextRoutes": list(
                                fresh.get("legacyPlaintextRoutes") or []
                            ),
                            "previewDigest": fresh_digest,
                        },
                    )
            op_id = op_input_id or uuid.uuid4().hex
            now = lwa_logging.now_iso()
            pre_open = sorted(
                f"{host}:{port}"
                for host, port in _plan_new_endpoints(fresh)
                if _migration_listener_state(host, port) != "closed"
            )
            journal = {
                "version": JOURNAL_VERSION,
                "operationId": op_id,
                "status": "in_progress",
                "stage": "prepared",
                "startedAt": now,
                "updatedAt": now,
                "workspace": str(root),
                "workspaceId": fresh.get("workspaceId"),
                "model": fresh.get("model"),
                "previewDigest": fresh_digest,
                "legacy_plaintext_choice": legacy_plaintext_choice,
                "plan": fresh,
                "reserved": [],
                "restartedServices": [],
                "routeApplied": False,
                "preOpenNewEndpoints": pre_open,
                "snapshotDir": str(_snapshot_root(workspace)),
                "configPath": str(
                    getattr(workspace, "config_path", root / "local-web.yml")
                ),
            }
            try:
                _write_journal(workspace, journal)
            except OSError as exc:
                raise PortMigrationError(
                    f"迁移日志写入失败：{exc}",
                    code="journal_write_failed",
                    stage="preflight",
                ) from exc
            try:
                snap_dir, _manifest = _create_snapshot(
                    workspace, config or load_config(workspace), fresh, op_id
                )
            except Exception as exc:
                journal["status"] = "aborted"
                journal["error"] = str(exc)
                journal["failedStage"] = "backup"
                journal["backupFailed"] = True
                _write_journal(workspace, journal)
                code = (
                    exc.code
                    if isinstance(exc, PortMigrationError) and exc.code
                    else "backup_failed"
                )
                result = {
                    "status": "aborted",
                    "stage": "backup",
                    "code": code,
                    "detail": str(exc),
                    "operationId": op_id,
                    "rollback": {
                        "status": "not_needed",
                        "reason": "备份阶段未做变更",
                    },
                }
                if isinstance(exc, PortMigrationError):
                    exc.stage = "backup"
                    exc.code = code
                    exc.result = result
                    raise
                raise PortMigrationError(
                    f"迁移备份失败：{exc}",
                    code="backup_failed",
                    stage="backup",
                    result=result,
                ) from exc
            journal["snapshotDir"] = str(snap_dir)
            journal["stage"] = "backup"
            _write_journal(workspace, journal)

        if resuming:
            # prepared 阶段（备份前）中断后续跑：必须重新预检核实摘要与阻断并完成首次备份，
            # 绝不能跳过备份直接进入写入阶段；已完成备份的续跑也须核实本次操作快照有效。
            if not _stage_done(journal, "backup"):
                fresh = preview_port_migration(
                    workspace,
                    config=config,
                    listeners=listeners,
                    host_reservations=host_reservations,
                )
                fresh_digest = str(fresh.get("digest"))
                if fresh_digest != preview_digest:
                    raise PortMigrationError(
                        "迁移预览在中断期间已过期，请重新预览确认",
                        code="stale_preview",
                        stage="preflight",
                        result={
                            "status": "stale_preview",
                            "expectedDigest": preview_digest,
                            "actualDigest": fresh_digest,
                            "blockers": list(fresh.get("blockers") or []),
                            "preview": fresh,
                        },
                    )
                if fresh.get("blockers"):
                    raise PortMigrationError(
                        "迁移预览存在阻断项，禁止继续执行："
                        + "；".join(str(b) for b in (fresh.get("blockers") or [])[:5]),
                        code="blocked",
                        stage="preflight",
                        result={
                            "status": "blocked",
                            "blockers": list(fresh.get("blockers") or []),
                            "previewDigest": fresh_digest,
                        },
                    )
                op_id_resume = str(journal.get("operationId") or "")
                try:
                    snap_dir, _manifest = _create_snapshot(
                        workspace, config or load_config(workspace), fresh, op_id_resume
                    )
                except Exception as exc:
                    journal["status"] = "aborted"
                    journal["error"] = str(exc)
                    journal["failedStage"] = "backup"
                    journal["backupFailed"] = True
                    _write_journal(workspace, journal)
                    code = (
                        exc.code
                        if isinstance(exc, PortMigrationError) and exc.code
                        else "backup_failed"
                    )
                    result = {
                        "status": "aborted",
                        "stage": "backup",
                        "code": code,
                        "detail": str(exc),
                        "operationId": op_id_resume,
                        "rollback": {
                            "status": "not_needed",
                            "reason": "备份阶段未做变更",
                        },
                    }
                    if isinstance(exc, PortMigrationError):
                        exc.stage = "backup"
                        exc.code = code
                        exc.result = result
                        raise
                    raise PortMigrationError(
                        f"迁移备份失败：{exc}",
                        code="backup_failed",
                        stage="backup",
                        result=result,
                    ) from exc
                journal["plan"] = fresh
                journal["snapshotDir"] = str(snap_dir)
                journal["stage"] = "backup"
                _write_journal(workspace, journal)
            else:
                _validate_snapshot_for_journal(workspace, journal)

        plan = journal.get("plan") or {}
        op_id = str(journal.get("operationId") or "")
        current_stage = str(journal.get("stage") or "prepared")
        try:
            if not _stage_done(journal, "recovery_checked"):
                jcfg = load_config(workspace)
                _validate_recovery_channel(workspace, jcfg, plan, journal)
                journal["stage"] = "recovery_checked"
                _write_journal(workspace, journal)
                current_stage = "recovery_checked"
            if not _stage_done(journal, "reserved"):
                jcfg = load_config(workspace)
                _reserve_targets(workspace, journal, jcfg)
                journal["stage"] = "reserved"
                _write_journal(workspace, journal)
                current_stage = "reserved"
                _inject_fault(fault_injector, "reserve")
            if not _stage_done(journal, "backends"):
                jcfg = load_config(workspace)
                _apply_backend_changes(workspace, journal, jcfg)
                journal["stage"] = "backends"
                _write_journal(workspace, journal)
                current_stage = "backends"
            if not _stage_done(journal, "dedicated"):
                jcfg = load_config(workspace)
                _apply_dedicated_changes(workspace, journal, jcfg)
                journal["stage"] = "dedicated"
                _write_journal(workspace, journal)
                current_stage = "dedicated"
                _inject_fault(fault_injector, "rebuild")
            if not _stage_done(journal, "config_written"):
                jcfg = load_config(workspace)
                updates = _config_updates_for_plan(
                    plan,
                    include_pool=False,
                    legacy_plaintext_choice=journal.get("legacy_plaintext_choice"),
                    current_config=jcfg,
                )
                try:
                    _rewrite_config_values(
                        Path(
                            getattr(
                                workspace,
                                "config_path",
                                root / "local-web.yml",
                            )
                        ),
                        updates,
                    )
                except Exception as exc:
                    raise PortMigrationError(
                        f"配置写入失败：{exc}",
                        code="config_write_failed",
                        stage="config_written",
                    ) from exc
                _record_migrated_config_states(workspace, journal)
                journal["stage"] = "config_written"
                _write_journal(workspace, journal)
                current_stage = "config_written"
                _inject_fault(fault_injector, "reload")
            if not journal.get("routeApplied"):
                new_cfg = load_config(workspace)
                route_result = _apply_routes_for_config(
                    workspace,
                    new_cfg,
                    route_applier=route_applier,
                    gateway=gateway,
                    stage="reload",
                )
                journal["routeResult"] = route_result
                journal["routeApplied"] = True
                _write_journal(workspace, journal)
            if not journal.get("servicesSwitched"):
                _switch_services(
                    workspace,
                    journal,
                    load_config(workspace),
                    service_restarter=service_restarter,
                )
                journal["servicesSwitched"] = True
                _write_journal(workspace, journal)
            if not _stage_done(journal, "verified"):
                new_cfg = load_config(workspace)
                verification = _verify_migration_result(
                    workspace,
                    journal,
                    plan,
                    new_cfg,
                    journal.get("routeResult") or {},
                    verification_hook=verification_hook,
                )
                journal["verification"] = verification
                journal["stage"] = "verified"
                _write_journal(workspace, journal)
                current_stage = "verified"
                _inject_fault(fault_injector, "verify")
            if not _stage_done(journal, "pool_committed"):
                _inject_fault(fault_injector, "commit")
                cfg_for_commit = load_config(workspace)
                updates = _config_updates_for_plan(
                    plan,
                    include_pool=True,
                    legacy_plaintext_choice=journal.get("legacy_plaintext_choice"),
                    current_config=cfg_for_commit,
                )
                try:
                    _rewrite_config_values(
                        Path(
                            getattr(
                                workspace,
                                "config_path",
                                root / "local-web.yml",
                            )
                        ),
                        updates,
                    )
                except Exception as exc:
                    raise PortMigrationError(
                        f"缩池配置写入失败：{exc}",
                        code="config_write_failed",
                        stage="pool_committed",
                    ) from exc
                _record_migrated_config_states(workspace, journal)
                journal["stage"] = "pool_committed"
                _write_journal(workspace, journal)
                current_stage = "pool_committed"
            if not _stage_done(journal, "committed"):
                cleanup = _cleanup_old_resources(workspace, journal)
                journal["cleanup"] = cleanup
                result: dict[str, Any] = {
                    "status": "completed",
                    "operationId": op_id,
                    "previewDigest": journal.get("previewDigest"),
                    "workspaceId": journal.get("workspaceId"),
                    "model": journal.get("model"),
                    "configPath": journal.get("configPath"),
                    "snapshotDir": journal.get("snapshotDir"),
                    "journalPath": str(_journal_path(workspace)),
                    "recovery": journal.get("recovery"),
                    "reserved": list(journal.get("reserved") or []),
                    "restartedServices": list(
                        journal.get("restartedServices") or []
                    ),
                    "routeResult": journal.get("routeResult"),
                    "verification": journal.get("verification"),
                    "cleanup": cleanup,
                    "risks": list(cleanup.get("risks") or []),
                    "links": list(plan.get("links") or []),
                    "items": list(plan.get("items") or []),
                    "shares": list(plan.get("shares") or []),
                    "legacyPlaintextChoice": journal.get("legacy_plaintext_choice"),
                }
                journal["result"] = result
                journal["status"] = "completed"
                journal["stage"] = "committed"
                journal["preserveTightenedOnRollback"] = True
                _write_journal(workspace, journal)
                return result
            return dict(journal.get("result") or {"status": "completed"})
        except PortMigrationInterrupted as exc:
            journal["status"] = "in_progress"
            journal["stage"] = current_stage
            journal["interruptedStage"] = exc.stage or current_stage
            journal["interruptedCode"] = exc.code or "interrupted"
            journal["lastError"] = str(exc)
            _write_journal(workspace, journal)
            raise
        except Exception as exc:
            err = (
                exc
                if isinstance(exc, PortMigrationError)
                else PortMigrationError(
                    f"端口迁移失败：{exc}",
                    code="migration_failed",
                    stage=current_stage,
                )
            )
            err_stage = err.stage or current_stage
            err_code = err.code or "migration_failed"
            journal["failedStage"] = err_stage
            journal["lastError"] = str(err)
            _write_journal(workspace, journal)
            rb = _auto_rollback(
                workspace,
                journal,
                reason=f"{err_stage}: {err}",
                route_applier=route_applier,
                gateway=gateway,
                service_restarter=service_restarter,
            )
            result = _journal_result_from_failure(
                journal,
                stage=err_stage,
                code=err_code,
                message=str(err),
                rollback=rb,
            )
            result["journalPath"] = str(_journal_path(workspace))
            raise PortMigrationError(
                str(err), stage=err_stage, code=err_code, result=result
            ) from exc


def rollback_port_migration(
    workspace: Any,
    *,
    operation_id: str | None = None,
    reason: str | None = None,
    route_applier: Any = None,
    gateway: Any = None,
    service_restarter: Any = None,
) -> dict[str, Any]:
    """显式回滚最近一次端口迁移；保留迁移期间发生的授权撤销与租约风险。"""
    from local_webpage_access import logging as lwa_logging

    with _port_migration_lock(workspace):
        journal = read_port_migration_journal(workspace)
        if not journal:
            raise PortMigrationError(
                "未找到端口迁移日志，无法回滚", code="no_migration"
            )
        if operation_id and str(journal.get("operationId")) != str(operation_id):
            raise PortMigrationError(
                "迁移操作标识不匹配，拒绝回滚其他操作",
                code="operation_mismatch",
            )
        if str(journal.get("status") or "") in (
            "rolled_back",
            "rolled_back_with_risk",
        ):
            return dict(journal.get("rollback") or {"status": journal.get("status")})
        # 在改写日志状态或释放保留前，先校验快照归属/摘要及是否存在迁移外新增写入。
        snap_dir, _snap_manifest = _validate_snapshot_for_journal(workspace, journal)
        _check_no_post_migration_instances(workspace, snap_dir, _snap_manifest)
        # BUG-1656：已完成迁移首次回滚失败后 journal["status"] 会变为 rollback_failed；
        # 持久化 preserveTightenedOnRollback（并兼容已提交的 stage=="committed"），
        # 确保重试回滚时始终保持 managerHost 收紧，不放宽回 0.0.0.0。
        was_completed = bool(
            journal.get("preserveTightenedOnRollback")
            or str(journal.get("status") or "") == "completed"
            or str(journal.get("stage") or "") == "committed"
        )
        if was_completed:
            journal["preserveTightenedOnRollback"] = True
        # W02/H8：两条回滚路径共用入口：先持久化操作 ID/回滚阶段/待恢复资源，
        # 写日志失败即停止，不执行任何资源恢复步骤。
        _begin_rollback_journal(
            workspace,
            journal,
            reason=reason or "manual rollback",
            source="manual",
            preserve_tightened=was_completed,
        )
        try:
            result = _rollback_runtime_and_files(
                workspace,
                journal,
                route_applier=route_applier,
                gateway=gateway,
                service_restarter=service_restarter,
                preserve_tightened=was_completed,
            )
            manifest = json.loads(
                (snap_dir / "snapshot.json").read_text(encoding="utf-8")
            )
            issues = _restore_host_reservations_for_workspace(
                workspace, snap_dir, manifest, journal
            )
            if issues:
                result["risks"] = list(result.get("risks") or []) + issues
                if result.get("status") == "rolled_back":
                    result["status"] = "rolled_back_with_risk"
            result["operationId"] = journal.get("operationId")
            result["reason"] = reason or result.get("reason")
            result["at"] = lwa_logging.now_iso()
            journal["rollback"] = result
            journal["status"] = result["status"]
            _write_journal(workspace, journal)
            return result
        except Exception as exc:
            previous = (
                journal.get("rollback")
                if isinstance(journal.get("rollback"), dict)
                else {}
            )
            failed = {
                **previous,
                "status": "rollback_failed",
                "operationId": journal.get("operationId"),
                "reason": reason,
                "error": str(exc),
                "risks": list(previous.get("risks") or [])
                + [{"reason": f"回滚失败：{exc}", "occupancyKept": True}],
                "at": lwa_logging.now_iso(),
            }
            journal["rollback"] = failed
            journal["status"] = "rollback_failed"
            with contextlib.suppress(OSError):
                _write_journal(workspace, journal)
            raise PortMigrationError(
                f"端口迁移回滚失败：{exc}",
                code="rollback_failed",
                stage="rollback",
                result=failed,
            ) from exc
