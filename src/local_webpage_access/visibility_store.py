"""可见范围持久化（WBS W01.02–W01.04、W02.04）。

SQLite v9 表 ``visibility_identities`` / ``visibility_grants`` /
``visibility_operations`` / ``visibility_reservations`` 保存稳定身份、策略修订、
授权绑定、操作阶段与资源保留。所有表均不建到 ``instances`` 的外键，删除实例后
身份墓碑与资源保留仍可审计；主机级端口保留另写 ``~/.lwa``（测试可隔离）账本。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import uuid
from pathlib import Path
from collections.abc import Iterable
from typing import Any

from local_webpage_access.logging import now_iso
from local_webpage_access.visibility_policy import (
    InstanceVisibilityPolicy,
    VisibilityBlockedError,
    VisibilityConflictError,
    VisibilityPolicyError,
    canonical_json,
    digest_payload,
    parse_instance_visibility,
    validate_listen_target,
    validate_public_mode,
)

ACTIVE_STATES = frozenset({"active"})
TOMBSTONE_STATES = frozenset({"deleted", "retracted_pending", "migrating", "recovery_required"})
OPERATION_STATUSES = frozenset(
    {"pending", "running", "succeeded", "failed", "rejected", "rolled_back"}
)


# ---- helpers ----------------------------------------------------------------


def source_identity_for(
    kind: str,
    *,
    path: str | Path | None = None,
    repo: str | None = None,
    subdir: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    """计算不可复用的源身份摘要（类型 + 规范化路径/仓库/子目录）。"""
    payload: dict[str, Any] = {
        "kind": str(kind or "").strip().lower(),
        "path": str(path).replace("\\", "/") if path is not None else None,
        "repo": str(repo).strip() if repo is not None else None,
        "subdir": (str(subdir).strip().strip("/") or None) if subdir else None,
        "extra": extra or {},
    }
    return digest_payload(payload)


def _decode_json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def host_ledger_path() -> Path:
    """主机级端口保留账本路径；测试用 ``LWA_HOST_STATE_DIR`` 隔离。"""
    raw = os.environ.get("LWA_HOST_STATE_DIR", "").strip()
    base = Path(raw).expanduser() if raw else Path.home() / ".lwa"
    return base / "visibility-reservations.sqlite"


_HOST_DDL = """
CREATE TABLE IF NOT EXISTS host_visibility_reservations (
  port                 INTEGER NOT NULL,
  address_family       TEXT NOT NULL DEFAULT 'ipv4',
  listen_host          TEXT NOT NULL DEFAULT '',
  workspace_id         TEXT NOT NULL,
  instance_id          TEXT NOT NULL,
  instance_identity    TEXT,
  alias                TEXT NOT NULL DEFAULT '',
  purpose              TEXT NOT NULL DEFAULT 'public',
  reason               TEXT NOT NULL,
  state                TEXT NOT NULL DEFAULT 'reserved' CHECK (state IN ('reserved','released')),
  reserved_at          TEXT NOT NULL,
  released_at          TEXT,
  release_confirmed_by TEXT,
  release_reason       TEXT,
  PRIMARY KEY (port, address_family, listen_host, alias)
)
"""


def _host_connect() -> sqlite3.Connection:
    path = host_ledger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute(_HOST_DDL)
    return conn


def _canonical_listen_host(host: str | None) -> str:
    raw = (host or "").strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    if not raw:
        return ""
    import ipaddress

    try:
        return str(ipaddress.ip_address(raw))
    except ValueError as exc:
        raise VisibilityPolicyError(f"监听地址非法：{host!r}") from exc


def workspace_identity_scope(workspace: Any, registry: Any = None) -> dict[str, Any]:
    """返回仅用于确认摘要绑定的工作区身份（不写入、不对外暴露绝对路径）。"""
    root_obj = getattr(workspace, "root", workspace)
    try:
        root = str(Path(root_obj).resolve())
    except (TypeError, OSError):
        root = str(root_obj or "")
    ws_id: str | None = None
    try:
        if registry is not None:
            row = registry._fetchone(
                "SELECT value FROM workspace_meta WHERE key = 'workspace_id'"
            )
            if row is not None:
                ws_id = str(row[0])
        elif root:
            db_path = Path(root) / "registry" / "local-web.db"
            if db_path.is_file():
                conn = sqlite3.connect(
                    db_path.resolve().as_uri() + "?mode=ro" + (
                        "" if any(Path(str(db_path) + suffix).exists() for suffix in ("-wal", "-journal"))
                        else "&immutable=1"
                    ),
                    uri=True, timeout=1.0,
                )
                try:
                    row = conn.execute(
                        "SELECT value FROM workspace_meta WHERE key = 'workspace_id'"
                    ).fetchone()
                    if row is not None:
                        ws_id = str(row[0])
                finally:
                    conn.close()
    except Exception:  # noqa: BLE001 — 缺失 workspace_id 时仍以根路径隔离
        ws_id = None
    return {"workspace_id": ws_id, "workspace_root": root}


def _workspace_id(registry: Any, workspace_id: str | None) -> str:
    if workspace_id:
        return str(workspace_id)
    return str(registry.get_or_create_workspace_id())


def _identity_row(row: Any) -> dict[str, Any]:
    if row is None:
        return {}
    data = dict(row)
    data["private_scope"] = _decode_json(data.pop("private_scope_json", None), [])
    return data


# ---- instance identity / policy ---------------------------------------------


def _lan_networks_meta_key(identity: str) -> str:
    return f"visibility_lan_networks:{identity}"


def _private_source_meta_key(identity: str) -> str:
    return f"visibility_private_source:{identity}"


def _http_share_scopes_meta_key(identity: str) -> str:
    return f"visibility_http_share_scopes:{identity}"


def _safe_http_share_scopes(
    raw: Any, private_scopes: Iterable[str] | None = None
) -> tuple[list[str], bool]:
    """解析持久化的分享集合；损坏或越权记录不生成新增入口并标记待核实。"""
    if raw is None:
        return [], False
    if not isinstance(raw, list):
        return [], True
    if any(not isinstance(item, str) or item not in ("lan", "tailscale") for item in raw):
        return [], True
    if len(set(raw)) != len(raw):
        return [], True
    allowed = set(private_scopes) if private_scopes is not None else {"lan", "tailscale"}
    if any(item not in allowed for item in raw):
        return [], True
    return [name for name in ("lan", "tailscale") if name in raw], False


def _read_http_share_scopes_tx(
    tx: Any, identity: str, private_scopes: Iterable[str]
) -> tuple[list[str], bool]:
    row = tx.execute(
        "SELECT value FROM workspace_meta WHERE key = ?",
        (_http_share_scopes_meta_key(identity),),
    ).fetchone()
    if row is None:
        return [], False
    return _safe_http_share_scopes(_decode_json(row["value"], None), private_scopes)


def _read_http_share_scopes_registry(
    registry: Any, identity: str, private_scopes: Iterable[str]
) -> tuple[list[str], bool]:
    row = registry._fetchone(
        "SELECT value FROM workspace_meta WHERE key = ?",
        (_http_share_scopes_meta_key(identity),),
    )
    if row is None:
        return [], False
    return _safe_http_share_scopes(_decode_json(row["value"], None), private_scopes)


def instance_http_share_scopes(
    registry: Any, identity: str, private_scopes: Iterable[str]
) -> tuple[list[str], bool]:
    """读取指定身份的私网 HTTP 分享集合（只读；返回 (scopes, corrupt)）。"""
    return _read_http_share_scopes_registry(registry, identity, private_scopes)


PRIVATE_SCOPE_SOURCE_LABELS = {
    "default": "应用默认值",
    "import": "导入参数",
    "manual": "手动配置",
    "restored": "恢复/克隆",
    "migration": "迁移沿用",
    "unknown": "未知来源（旧记录）",
}


def _normalize_private_source(source: Any) -> str:
    value = str(source or "").strip().lower()
    return value or "unknown"


def _instance_state_from_tx(tx: Any, instance_id: str) -> dict[str, Any] | None:
    """在事务连接内读取实例状态与 LAN 覆盖，避免提交后再回读导致状态分裂。"""
    row = tx.execute(
        "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
    ).fetchone()
    result = _identity_row(row) if row else None
    if result is not None:
        identity = str(result["identity"])
        override = tx.execute(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (_lan_networks_meta_key(identity),),
        ).fetchone()
        result["lan_networks"] = (
            _decode_json(override["value"], None) if override is not None else None
        )
        source_row = tx.execute(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (_private_source_meta_key(identity),),
        ).fetchone()
        result["private_scope_source"] = (
            _normalize_private_source(
                _decode_json(source_row["value"], None) if source_row is not None else None
            )
            if source_row is not None
            else "unknown"
        )
        share_scopes, share_corrupt = _read_http_share_scopes_tx(
            tx, identity, result.get("private_scope") or []
        )
        result["http_share_scopes"] = share_scopes
        result["http_share_scopes_corrupt"] = share_corrupt
    return result


def get_instance_state(registry: Any, instance_id: str) -> dict[str, Any] | None:
    try:
        row = registry._fetchone(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        )
    except sqlite3.OperationalError as exc:
        # 旧工作区基础 schema（≤ v8）没有可见范围表：按旧模型无身份处理。
        if "no such table" in str(exc).lower():
            return None
        raise
    result = _identity_row(row) if row else None
    if result is not None:
        identity = str(result["identity"])
        override = registry._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (_lan_networks_meta_key(identity),),
        )
        result["lan_networks"] = (
            _decode_json(override["value"], None) if override is not None else None
        )
        source_row = registry._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (_private_source_meta_key(identity),),
        )
        result["private_scope_source"] = (
            _normalize_private_source(
                _decode_json(source_row["value"], None) if source_row is not None else None
            )
            if source_row is not None
            else "unknown"
        )
        share_scopes, share_corrupt = _read_http_share_scopes_registry(
            registry, identity, result.get("private_scope") or []
        )
        result["http_share_scopes"] = share_scopes
        result["http_share_scopes_corrupt"] = share_corrupt
    return result


def ensure_instance_identity(
    registry: Any,
    instance_id: str,
    *,
    workspace_id: str | None = None,
    source_identity: str | None = None,
    default_private: list[str] | None = None,
    force_new: bool = False,
    private_source: str | None = None,
) -> dict[str, Any]:
    """为实例获取/创建稳定身份。

    - 常规重启/更新命中 active 行，保留 identity 与授权；
    - 删除/同 ID 重建（旧行非 active）或 ``force_new=True`` 生成新 identity，
      旧授权与旧确认不得作用于新实例。
    """
    ws_id = _workspace_id(registry, workspace_id)
    existing = get_instance_state(registry, instance_id)
    if existing and existing.get("state") in ACTIVE_STATES and not force_new:
        if source_identity and existing.get("source_identity") != source_identity:
            with registry.txn() as tx:
                tx.execute(
                    "UPDATE visibility_identities SET source_identity = ?, updated_at = ? "
                    "WHERE instance_id = ?",
                    (source_identity, now_iso(), instance_id),
                )
        return get_instance_state(registry, instance_id) or existing

    identity = uuid.uuid4().hex
    private_scope = list(default_private or [])
    if any(item not in {"lan", "tailscale"} for item in private_scope):
        raise VisibilityPolicyError("默认私有范围只能包含 lan / tailscale")
    now = now_iso()
    source_label = _normalize_private_source(private_source or "default")
    with registry.txn() as tx:
        if existing:
            old_identity = str(existing["identity"])
            tx.execute(
                "DELETE FROM workspace_meta WHERE key IN (?, ?, ?)",
                (
                    _lan_networks_meta_key(old_identity),
                    _private_source_meta_key(old_identity),
                    _http_share_scopes_meta_key(old_identity),
                ),
            )
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            (_private_source_meta_key(identity), canonical_json(source_label)),
        )
        tx.execute(
            "INSERT OR REPLACE INTO visibility_identities("
            "instance_id, identity, workspace_id, source_identity, private_scope_json, "
            "public_mode, policy_revision, route_version, operation_stage, state, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, NULL, 1, 0, 'stable', 'active', ?, ?)",
            (
                instance_id,
                identity,
                ws_id,
                source_identity,
                canonical_json(private_scope),
                now,
                now,
            ),
        )
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
            "WHERE instance_id = ? AND status IN ('pending','active','revoking')",
            (now, instance_id),
        )
        for scope in private_scope:
            _insert_grant(
                tx,
                workspace_id=ws_id,
                instance_id=instance_id,
                identity=identity,
                scope=scope,
                public_mode=None,
                protocol="http",
                address_family=None,
                listen_host=None,
                listen_port=None,
                status="active",
                now=now,
            )
        result = _instance_state_from_tx(tx, instance_id)
    assert result is not None
    return result


def retire_instance_identity(
    registry: Any,
    instance_id: str,
    *,
    state: str = "deleted",
) -> dict[str, Any] | None:
    if state not in TOMBSTONE_STATES:
        raise VisibilityPolicyError(f"未知身份墓碑状态：{state!r}")
    with registry.txn() as tx:
        tx.execute(
            "UPDATE visibility_identities SET state = ?, updated_at = ? WHERE instance_id = ?",
            (state, now_iso(), instance_id),
        )
    return get_instance_state(registry, instance_id)


def _insert_grant(
    tx: sqlite3.Connection,
    *,
    workspace_id: str,
    instance_id: str,
    identity: str,
    scope: str,
    public_mode: str | None,
    protocol: str,
    address_family: str | None,
    listen_host: str | None,
    listen_port: int | None,
    status: str,
    now: str,
) -> None:
    tx.execute(
        "INSERT INTO visibility_grants("
        "grant_id, workspace_id, instance_id, instance_identity, scope, public_mode, "
        "protocol, address_family, listen_host, listen_port, status, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            uuid.uuid4().hex,
            workspace_id,
            instance_id,
            identity,
            scope,
            public_mode,
            protocol,
            address_family,
            listen_host,
            listen_port,
            status,
            now,
            now,
        ),
    )


def set_instance_policy(
    registry: Any,
    instance_id: str,
    policy: InstanceVisibilityPolicy | dict[str, Any] | str,
    *,
    expected_revision: int | None = None,
    public_binding: dict[str, Any] | None = None,
    route_version: int | None = None,
    operation_stage: str = "stable",
    private_source: str | None = None,
    workspace: Any = None,
) -> dict[str, Any]:
    """原子替换实例策略与授权绑定（修订号 CAS）。"""
    parsed = parse_instance_visibility(policy)
    binding: dict[str, Any] | None = None
    if parsed.public is not None:
        source = public_binding or parsed.public.binding()
        if source:
            mode = source.get("mode", parsed.public.mode)
            validate_public_mode(mode)
            family, host, port = validate_listen_target(
                mode,
                source.get("listenHost", source.get("listen_host", "")),
                source.get("listenPort", source.get("listen_port", 0)),
                source.get("addressFamily", source.get("address_family")),
            )
            binding = {
                "address_family": family,
                "listen_host": host,
                "listen_port": port,
            }
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if row is None:
            raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
        if row["state"] not in ACTIVE_STATES:
            raise VisibilityBlockedError(
                f"实例 {instance_id} 身份状态为 {row['state']}，需恢复流程"
            )
        if expected_revision is not None and int(row["policy_revision"]) != int(expected_revision):
            raise VisibilityConflictError(
                f"策略修订冲突：期望 {expected_revision}，当前 {row['policy_revision']}"
            )
        now = now_iso()
        previous_private = sorted(str(item) for item in _decode_json(row["private_scope_json"], []))
        target_private = sorted(str(item) for item in parsed.private)
        # B06：历史私网撤回处于 revoking 时必须核实或恢复后才能重新放行；
        # 当前 apply 已暂存为 retracting 时，允许提交它自己的授权交集。
        revoking_private = {
            str(grant_row["scope"])
            for grant_row in tx.execute(
                "SELECT DISTINCT scope FROM visibility_grants WHERE instance_identity = ? "
                "AND scope IN ('lan','tailscale') AND status = 'revoking'",
                (row["identity"],),
            ).fetchall()
        }
        if target_private and revoking_private.intersection(target_private):
            raise VisibilityBlockedError(
                "私网授权存在尚未核实的撤回（revoking/retracting），"
                "禁止重新放行；请先完成核实/恢复流程"
            )
        if target_private and workspace is not None:
            try:
                from local_webpage_access.visibility_apply import read_apply_state_strict

                apply_state = read_apply_state_strict(workspace)
            except Exception as exc:  # noqa: BLE001 — 状态不可读时 fail-closed
                raise VisibilityBlockedError(
                    f"路由网关应用状态不可读，禁止重新放行私网授权：{exc}"
                ) from exc
            if isinstance(apply_state, dict) and apply_state.get("block_reuse"):
                raise VisibilityBlockedError(
                    "路由网关处于 block_reuse 阻断状态，禁止重新放行私网授权；"
                    "请先完成受保护恢复"
                )
        share_key = _http_share_scopes_meta_key(str(row["identity"]))
        prev_share_row = tx.execute(
            "SELECT value FROM workspace_meta WHERE key = ?", (share_key,)
        ).fetchone()
        previous_share = (
            _decode_json(prev_share_row["value"], None) if prev_share_row is not None else []
        )
        target_share = list(parsed.httpShareScopes)
        if not isinstance(previous_share, list):
            previous_share = []
        network_key = _lan_networks_meta_key(str(row["identity"]))
        prev_net_row = tx.execute(
            "SELECT value FROM workspace_meta WHERE key = ?",
            (network_key,),
        ).fetchone()
        previous_lan_networks = (
            _decode_json(prev_net_row["value"], None) if prev_net_row is not None else None
        )
        lan_networks_changed = parsed.lanNetworks is not None and (
            previous_lan_networks != list(parsed.lanNetworks)
        )
        if previous_private != target_private or lan_networks_changed:
            source_label = _normalize_private_source(private_source or "manual")
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (_private_source_meta_key(str(row["identity"])), canonical_json(source_label)),
            )
        new_route_version = (
            int(row["route_version"]) + 1 if route_version is None else int(route_version)
        )
        tx.execute(
            "UPDATE visibility_identities SET private_scope_json = ?, public_mode = ?, "
            "policy_revision = policy_revision + 1, route_version = ?, operation_stage = ?, "
            "updated_at = ? WHERE instance_id = ?",
            (
                canonical_json(list(parsed.private)),
                parsed.public.mode if parsed.public else None,
                new_route_version,
                operation_stage,
                now,
                instance_id,
            ),
        )
        if parsed.lanNetworks is not None:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (network_key, canonical_json(parsed.lanNetworks)),
            )
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            (share_key, canonical_json(target_share)),
        )
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
            "WHERE instance_identity = ? AND status IN ('pending','active','revoking')",
            (now, row["identity"]),
        )
        ws_id = row["workspace_id"]
        for scope in parsed.private:
            _insert_grant(
                tx,
                workspace_id=ws_id,
                instance_id=instance_id,
                identity=row["identity"],
                scope=scope,
                public_mode=None,
                protocol="http",
                address_family=None,
                listen_host=None,
                listen_port=None,
                status="active",
                now=now,
            )
        if parsed.public is not None:
            _insert_grant(
                tx,
                workspace_id=ws_id,
                instance_id=instance_id,
                identity=row["identity"],
                scope="public",
                public_mode=parsed.public.mode,
                protocol=parsed.public.protocol,
                address_family=binding["address_family"] if binding else None,
                listen_host=binding["listen_host"] if binding else None,
                listen_port=binding["listen_port"] if binding else None,
                status="active",
                now=now,
            )
        result = _instance_state_from_tx(tx, instance_id)
    assert result is not None
    return result


def update_public_binding(
    registry: Any,
    instance_id: str,
    *,
    identity: str | None = None,
    mode: str,
    protocol: str = "http",
    address_family: str,
    listen_host: str,
    listen_port: int,
    status: str = "active",
) -> dict[str, Any]:
    validate_public_mode(mode)
    if protocol != "http":
        raise VisibilityPolicyError("专用公网入口仅支持 http")
    family, host, port = validate_listen_target(mode, listen_host, listen_port, address_family)
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if row is None or row["state"] not in ACTIVE_STATES:
            raise VisibilityBlockedError(f"实例 {instance_id} 缺少有效可见范围身份")
        if identity is not None and row["identity"] != identity:
            raise VisibilityConflictError("实例身份已变化，旧授权不能绑定到新实例")
        if status not in ("pending", "active", "revoking", "revoked"):
            raise VisibilityPolicyError(f"未知授权状态：{status!r}")
        now = now_iso()
        tx.execute(
            "UPDATE visibility_identities SET public_mode = ?, updated_at = ? WHERE instance_id = ?",
            (None if status == "revoked" else mode, now, instance_id),
        )
        existing = tx.execute(
            "SELECT grant_id FROM visibility_grants WHERE instance_identity = ? AND scope = 'public' "
            "AND status IN ('pending','active','revoking') ORDER BY created_at DESC, grant_id DESC LIMIT 1",
            (row["identity"],),
        ).fetchone()
        if status == "revoked":
            # 撤回只更新当前活动记录；绝不按 status='revoked' 反查并改写历史审计行。
            if existing is not None:
                tx.execute(
                    "UPDATE visibility_grants SET status = 'revoked', updated_at = ? WHERE grant_id = ?",
                    (now, existing["grant_id"]),
                )
        elif existing is not None:
            tx.execute(
                "UPDATE visibility_grants SET public_mode = ?, protocol = ?, address_family = ?, "
                "listen_host = ?, listen_port = ?, status = ?, updated_at = ? WHERE grant_id = ?",
                (mode, protocol, family, host, port, status, now, existing["grant_id"]),
            )
        else:
            _insert_grant(
                tx,
                workspace_id=row["workspace_id"],
                instance_id=instance_id,
                identity=row["identity"],
                scope="public",
                public_mode=mode,
                protocol=protocol,
                address_family=family,
                listen_host=host,
                listen_port=port,
                status=status,
                now=now,
            )
        result = _instance_state_from_tx(tx, instance_id)
    assert result is not None
    return result


def list_grants(
    registry: Any,
    *,
    instance_id: str | None = None,
    instance_identity: str | None = None,
    include_revoked: bool = False,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if instance_id is not None:
        clauses.append("instance_id = ?")
        params.append(instance_id)
    if instance_identity is not None:
        clauses.append("instance_identity = ?")
        params.append(instance_identity)
    if not include_revoked:
        clauses.append("status IN ('pending','active','revoking')")
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    try:
        rows = registry._fetchall(
            f"SELECT * FROM visibility_grants{where} ORDER BY instance_id, scope, public_mode, grant_id",
            tuple(params),
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    return [dict(row) for row in rows]


# ---- operations journal -----------------------------------------------------


def _operation_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["payload"] = _decode_json(data.pop("payload_json", None), {})
    data["result"] = _decode_json(data.pop("result_json", None), None)
    data["error"] = _decode_json(data.pop("error_json", None), None)
    return data


def create_operation(
    registry: Any,
    *,
    operation_id: str,
    kind: str,
    payload: dict[str, Any],
    request_hash: str | None = None,
    workspace_id: str | None = None,
    instance_id: str | None = None,
    instance_identity: str | None = None,
    expected_revision: int | None = None,
    expected_route_version: int | None = None,
    stage: str = "previewed",
    status: str = "pending",
) -> dict[str, Any]:
    """幂等写入操作日志：相同 operation_id 且请求哈希相同返回原记录，否则冲突。"""
    if status not in OPERATION_STATUSES:
        raise VisibilityPolicyError(f"非法操作状态：{status!r}")
    ws_id = _workspace_id(registry, workspace_id)
    # 第一次写入可能才分配工作区 UUID。确认绑定预览时的快照，
    # 日志和幂等键则绑定提交时的真实身份，保证首次操作可以重放。
    if kind in {"visibility.management", "visibility.application_default", "visibility.outlet"}:
        scope = payload.get("workspace")
        if isinstance(scope, dict) and scope.get("workspace_id") is None:
            payload = {**payload, "workspace": {**scope, "workspace_id": ws_id}}
            request_hash = None
    req_hash = request_hash or digest_payload(payload)
    with registry.txn() as tx:
        existing = tx.execute(
            "SELECT * FROM visibility_operations WHERE operation_id = ?", (operation_id,)
        ).fetchone()
        if existing is not None:
            if existing["request_hash"] != req_hash:
                raise VisibilityConflictError(f"操作 {operation_id} 已存在但请求参数不同")
            return _operation_row(existing)
        now = now_iso()
        tx.execute(
            "INSERT INTO visibility_operations("
            "operation_id, workspace_id, kind, instance_id, instance_identity, request_hash, "
            "payload_json, stage, status, expected_revision, expected_route_version, "
            "result_json, error_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?)",
            (
                operation_id,
                ws_id,
                kind,
                instance_id,
                instance_identity,
                req_hash,
                canonical_json(payload),
                stage,
                status,
                expected_revision,
                expected_route_version,
                now,
                now,
            ),
        )
    result = get_operation(registry, operation_id)
    assert result is not None
    return result


def update_operation(
    registry: Any,
    operation_id: str,
    *,
    stage: str | None = None,
    status: str | None = None,
    result: Any = None,
    error: Any = None,
    clear_error: bool = False,
) -> dict[str, Any]:
    if status is not None and status not in OPERATION_STATUSES:
        raise VisibilityPolicyError(f"非法操作状态：{status!r}")
    sets: list[str] = ["updated_at = ?"]
    params: list[Any] = [now_iso()]
    if stage is not None:
        sets.append("stage = ?")
        params.append(stage)
    if status is not None:
        sets.append("status = ?")
        params.append(status)
    if result is not None:
        sets.append("result_json = ?")
        params.append(canonical_json(result))
    if clear_error:
        sets.append("error_json = NULL")
    elif error is not None:
        sets.append("error_json = ?")
        params.append(canonical_json(error))
    params.append(operation_id)
    with registry.txn() as tx:
        cur = tx.execute(
            f"UPDATE visibility_operations SET {', '.join(sets)} WHERE operation_id = ?",
            tuple(params),
        )
        if cur.rowcount == 0:
            raise VisibilityBlockedError(f"操作不存在：{operation_id}")
    updated = get_operation(registry, operation_id)
    assert updated is not None
    return updated


def complete_operation_callback(
    registry: Any,
    operation_id: str,
    *,
    expected_revision: int,
    expected_route_version: int,
    verified: bool,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """M13/B10：原子收口异步回调并约束身份/版本/在途状态。

    返回 ``(操作记录, conflict_message)``。

    - 终态操作：先核对调用参数与已持久化身份/版本/结果一致，合法重复回调
      只读返回原记录；错参/错身份回调返回冲突且不改写任何记录。
    - 在途操作：仅在数据库确认操作永久失效（实例身份已变、已记录期望版本
      与当前状态不符）时才条件置 ``rejected``；普通乱序/错版本/错参回调只
      返回冲突并拒收本次请求，不终结在途操作，后续合法回调仍可成功。
    """
    terminal = {"succeeded", "failed", "rejected", "rolled_back"}
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT * FROM visibility_operations WHERE operation_id = ?", (operation_id,)
        ).fetchone()
        if row is None:
            raise VisibilityBlockedError(f"操作不存在：{operation_id}")
        op = _operation_row(row)
        status = str(op.get("status") or "")
        now = now_iso()
        instance_id = op.get("instance_id")
        op_identity = str(op.get("instance_identity") or "")
        state_row = (
            tx.execute(
                "SELECT identity, policy_revision, route_version FROM visibility_identities "
                "WHERE instance_id = ?",
                (instance_id,),
            ).fetchone()
            if instance_id
            else None
        )
        state_identity = str(state_row["identity"]) if state_row is not None else ""
        current_revision = (
            int(state_row["policy_revision"]) if state_row is not None else None
        )
        current_route_version = (
            int(state_row["route_version"]) if state_row is not None else None
        )
        identity_match = bool(
            instance_id and op_identity and op_identity == state_identity
        )
        op_expected_revision = op.get("expected_revision")
        op_expected_route_version = op.get("expected_route_version")
        result_obj = op.get("result")
        result_revision: int | None = None
        result_route_version: int | None = None
        if isinstance(result_obj, dict):
            raw_policy = result_obj.get("policy_revision")
            if isinstance(raw_policy, int) and not isinstance(raw_policy, bool):
                result_revision = raw_policy
            raw_route = result_obj.get("route_version")
            if isinstance(raw_route, int) and not isinstance(raw_route, bool):
                result_route_version = raw_route
        recorded_revision = (
            int(op_expected_revision)
            if op_expected_revision is not None
            else result_revision
        )
        recorded_route_version = (
            int(op_expected_route_version)
            if op_expected_route_version is not None
            else result_route_version
        )
        revision_param_mismatch = bool(
            op_expected_revision is not None
            and int(op_expected_revision) != int(expected_revision)
        )
        route_param_mismatch = bool(
            op_expected_route_version is not None
            and int(op_expected_route_version) != int(expected_route_version)
        )
        param_mismatch = revision_param_mismatch or route_param_mismatch

        if status in terminal:
            if not identity_match:
                return op, "操作身份已变化或实例已删除重建，回调不能改写终态结果"
            if param_mismatch:
                return op, "回调参数与已终态操作记录的期望版本不一致"
            check_revision = (
                recorded_revision if recorded_revision is not None else current_revision
            )
            check_route = (
                recorded_route_version
                if recorded_route_version is not None
                else current_route_version
            )
            if (
                check_revision is None
                or check_route is None
                or int(check_revision) != int(expected_revision)
                or int(check_route) != int(expected_route_version)
            ):
                return op, "回调版本与已终态操作记录不一致"
            if status == "succeeded" and not verified:
                return op, "已成功操作的重复回调不能声明核实失败"
            if status == "failed" and verified:
                return op, "已失败操作的重复回调不能声明核实成功"
            if status in ("rejected", "rolled_back"):
                return op, "操作已结束且不可由迟到回调改写"
            return op, None

        if param_mismatch:
            # 错参回调：拒收本次请求，但在途操作保持原状等待合法回调。
            return op, "回调参数与操作记录的期望版本不一致"

        # 仅在 DB 确认操作永久失效时终结为 rejected。
        permanently_invalid = False
        if not identity_match:
            permanently_invalid = True
        if (
            op_expected_revision is not None
            and current_revision is not None
            and int(op_expected_revision) != int(current_revision)
        ):
            permanently_invalid = True
        if (
            op_expected_route_version is not None
            and current_route_version is not None
            and int(op_expected_route_version) != int(current_route_version)
        ):
            permanently_invalid = True
        if permanently_invalid:
            cur = tx.execute(
                "UPDATE visibility_operations SET stage = ?, status = ?, error_json = ?, "
                "updated_at = ? WHERE operation_id = ? AND status IN ('pending','running') "
                "AND instance_identity = ?",
                (
                    "stale_callback",
                    "rejected",
                    canonical_json(
                        {
                            "code": "stale_callback",
                            "message": "操作身份或期望版本已永久失效，旧回调被拒绝",
                        }
                    ),
                    now,
                    operation_id,
                    op_identity,
                ),
            )
            updated = tx.execute(
                "SELECT * FROM visibility_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            assert updated is not None
            if cur.rowcount == 0:
                # 并发合法回调已先完成：保持新结果，不改写。
                return _operation_row(updated), None
            return _operation_row(updated), "操作身份或期望版本已失效，旧回调被拒绝"

        versions_match = bool(
            state_row is not None
            and current_revision is not None
            and current_route_version is not None
            and int(current_revision) == int(expected_revision)
            and int(current_route_version) == int(expected_route_version)
        )
        if not versions_match:
            # 乱序/旧版本回调：只拒收本次请求，不终结在途操作。
            return op, "回调版本与当前实例状态不一致，旧回调不能覆盖新状态"

        new_stage = "verified" if verified else "verify_failed"
        new_status = "succeeded" if verified else "failed"
        new_result = result if result is not None else ({"verified": True} if verified else None)
        new_error = None if verified else (
            error or {"code": "verify_failed", "message": "回调核实失败"}
        )
        cur = tx.execute(
            "UPDATE visibility_operations SET stage = ?, status = ?, result_json = ?, "
            "error_json = ?, updated_at = ? WHERE operation_id = ? "
            "AND status IN ('pending','running') AND instance_identity = ? "
            "AND (expected_revision IS NULL OR expected_revision = ?) "
            "AND (expected_route_version IS NULL OR expected_route_version = ?)",
            (
                new_stage,
                new_status,
                canonical_json(new_result) if new_result is not None else None,
                canonical_json(new_error) if new_error is not None else None,
                now,
                operation_id,
                op_identity,
                int(expected_revision),
                int(expected_route_version),
            ),
        )
        if cur.rowcount == 0:
            # 并发回调已完成/状态已变：回读并只读返回，不改写新结果。
            current = tx.execute(
                "SELECT * FROM visibility_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if current is None:
                raise VisibilityBlockedError(f"操作不存在：{operation_id}")
            return _operation_row(current), None
        updated = tx.execute(
            "SELECT * FROM visibility_operations WHERE operation_id = ?", (operation_id,)
        ).fetchone()
        assert updated is not None
        return _operation_row(updated), None

def claim_operation_retry(
    registry: Any,
    operation_id: str,
    *,
    request_hash: str,
    kinds: tuple[str, ...] = ("visibility.outlet",),
    stages: tuple[str, ...] = ("partial_failure", "retrying", "cleanup"),
    statuses: tuple[str, ...] = ("pending", "running", "failed", "succeeded"),
) -> bool:
    """W01/H5：原子领取指定操作 ID/请求摘要/阶段代次的剩余清理任务。

    仅当操作仍存在、请求摘要一致、属于可重试类别且处于可恢复阶段时把状态
    转为 ``running``/``retrying``；并发重试只有一个调用方能领取成功。
    ``succeeded`` 仅用于旧版“成功但未完整核实”的残留清理记录（调用方须先
    确认结果并非完整核实，才允许重放清理）。
    """
    if not stages:
        return False
    marks_kind = ",".join("?" for _ in kinds)
    marks_stage = ",".join("?" for _ in stages)
    marks_status = ",".join("?" for _ in statuses)
    with registry.txn() as tx:
        cur = tx.execute(
            "UPDATE visibility_operations SET status = 'running', stage = 'retrying', "
            f"updated_at = ? WHERE operation_id = ? AND request_hash = ? "
            f"AND kind IN ({marks_kind}) AND stage IN ({marks_stage}) "
            f"AND status IN ({marks_status})",
            (now_iso(), operation_id, request_hash, *kinds, *stages, *statuses),
        )
        return cur.rowcount == 1


def get_operation(registry: Any, operation_id: str) -> dict[str, Any] | None:
    try:
        row = registry._fetchone(
            "SELECT * FROM visibility_operations WHERE operation_id = ?", (operation_id,)
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return None
        raise
    return _operation_row(row) if row else None


def list_operations(
    registry: Any, *, instance_id: str | None = None, limit: int = 200
) -> list[dict[str, Any]]:
    try:
        if instance_id is None:
            rows = registry._fetchall(
                "SELECT * FROM visibility_operations "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            )
        else:
            rows = registry._fetchall(
                "SELECT * FROM visibility_operations WHERE instance_id = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (instance_id, limit),
            )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    return [_operation_row(row) for row in rows]


def list_unfinished_operations(
    registry: Any, *, instance_id: str | None = None
) -> list[dict[str, Any]]:
    """按工作区或实例返回全部 pending/running 操作，不受最近列表条数限制。"""
    sql = "SELECT * FROM visibility_operations WHERE status IN ('pending','running')"
    params = ()
    if instance_id is not None:
        sql += " AND instance_id = ?"
        params = (instance_id,)
    try:
        rows = registry._fetchall(sql + " ORDER BY created_at DESC, rowid DESC", params)
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return []
        raise
    return [_operation_row(row) for row in rows]


def has_unfinished_operations(registry: Any, *, instance_id: str | None = None) -> bool:
    try:
        if instance_id is None:
            row = registry._fetchone(
                "SELECT operation_id FROM visibility_operations WHERE status IN ('pending','running') LIMIT 1"
            )
        else:
            # 同名重建后的新实例身份不应被旧实例遗留的 pending/running 操作永久阻挡。
            row = registry._fetchone(
                "SELECT operation_id FROM visibility_operations WHERE status IN ('pending','running') "
                "AND instance_id = ? AND (instance_identity IS NULL OR instance_identity = "
                "COALESCE((SELECT identity FROM visibility_identities WHERE instance_id = ?), '')) LIMIT 1",
                (instance_id, instance_id),
            )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise
    return row is not None


# ---- resource reservations (retraction-first) -------------------------------


def _normalize_reservation_target(
    *, port: int, address_family: str, listen_host: str, alias: str | None
) -> tuple[int, str, str]:
    family = address_family if address_family in {"ipv4", "ipv6"} else ""
    if not family:
        raise VisibilityPolicyError(f"未知地址族：{address_family!r}")
    host = _canonical_listen_host(listen_host)
    if isinstance(port, bool) or not isinstance(port, int):
        raise VisibilityPolicyError("保留端口必须是整数")
    if port == 0:
        if not alias:
            raise VisibilityPolicyError("端口保留必须为 1–65535；别名保留可使用 port=0 + alias")
    elif not 1 <= port <= 65535:
        raise VisibilityPolicyError(f"保留端口越界：{port!r}")
    return port, family, host


def reserve_resource(
    registry: Any,
    *,
    port: int,
    address_family: str = "ipv4",
    listen_host: str = "",
    instance_id: str,
    instance_identity: str | None = None,
    alias: str | None = None,
    purpose: str = "public",
    reason: str,
    workspace_id: str | None = None,
    _host_tx: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """持久化撤回后资源保留；不随实例删除，跨工作区主机账本同步登记。

    私网端口分配由调用方控制两个事务的提交顺序。该路径即使本地已有保留，
    也要检查并补齐主机记录，避免上次主机账本提交失败后重试漏登。
    """
    port_value, family, host = _normalize_reservation_target(
        port=port, address_family=address_family, listen_host=listen_host, alias=alias
    )
    alias_key = (alias or "").strip()
    if port_value == 0 and not alias_key:
        raise VisibilityPolicyError("别名保留必须提供别名")
    if not reason:
        raise VisibilityPolicyError("资源保留必须记录原因")
    ws_id = _workspace_id(registry, workspace_id)
    now = now_iso()
    same_owner_existing: dict[str, Any] | None = None
    reason_changed = False
    with registry.txn() as tx:
        existing = tx.execute(
            "SELECT * FROM visibility_reservations WHERE port = ? AND address_family = ? "
            "AND listen_host = ? AND alias = ?",
            (port_value, family, host, alias_key),
        ).fetchone()
        if existing is not None and existing["state"] == "reserved":
            same_owner = (
                existing["instance_id"] == instance_id
                and (
                    instance_identity is None or existing["instance_identity"] == instance_identity
                )
                and (existing["alias"] or "") == alias_key
            )
            if not same_owner:
                raise VisibilityConflictError(
                    f"资源 {port_value}/{family}/{host}/{alias_key} 仍在保留记录中，不能复用"
                )
            if existing["reason"] != reason or existing["purpose"] != purpose:
                tx.execute(
                    "UPDATE visibility_reservations SET reason = ?, purpose = ? "
                    "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = ?",
                    (reason, purpose, port_value, family, host, alias_key),
                )
                same_owner_existing = {
                    **dict(existing),
                    "reason": reason,
                    "purpose": purpose,
                }
                reason_changed = True
            else:
                same_owner_existing = dict(existing)
        else:
            tx.execute(
                "INSERT OR REPLACE INTO visibility_reservations("
                "port, address_family, listen_host, instance_id, instance_identity, alias, purpose, "
                "reason, state, reserved_at, released_at, release_confirmed_by, release_reason"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, NULL, NULL, NULL)",
                (
                    port_value,
                    family,
                    host,
                    instance_id,
                    instance_identity,
                    alias_key,
                    purpose,
                    reason,
                    now,
                ),
            )
    if same_owner_existing is not None and _host_tx is None:
        if reason_changed and port_value > 0:
            # 保留记录已存在但用途/原因变化（如 active public grant → retraction）：
            # 同步刷新主机级账本原因，且不重复插入/冲突检测。
            hconn: sqlite3.Connection | None = None
            try:
                hconn = _host_connect()
                hconn.execute("BEGIN IMMEDIATE")
                hconn.execute(
                    "UPDATE host_visibility_reservations SET purpose = ?, reason = ? "
                    "WHERE state = 'reserved' AND port = ? AND workspace_id = ? "
                    "AND instance_id = ?",
                    (purpose, reason, port_value, ws_id, instance_id),
                )
                hconn.execute("COMMIT")
            except Exception:  # noqa: BLE001 — 主机账本刷新失败不推翻本地保留
                if hconn is not None:
                    with contextlib.suppress(sqlite3.Error):
                        hconn.execute("ROLLBACK")
            finally:
                if hconn is not None:
                    hconn.close()
        return same_owner_existing
    # 主机级账本：任何工作区不得复用仍保留（或去向不明）的旧目标
    previous_local = dict(existing) if existing is not None else None

    def _restore_local_reservation() -> None:
        with registry.txn() as tx:
            if previous_local is None:
                tx.execute(
                    "DELETE FROM visibility_reservations WHERE port = ? AND address_family = ? "
                    "AND listen_host = ? AND alias = ?",
                    (port_value, family, host, alias_key),
                )
            else:
                tx.execute(
                    "INSERT OR REPLACE INTO visibility_reservations("
                    "port, address_family, listen_host, instance_id, instance_identity, alias, "
                    "purpose, reason, state, reserved_at, released_at, release_confirmed_by, "
                    "release_reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        previous_local["port"],
                        previous_local["address_family"],
                        previous_local["listen_host"],
                        previous_local["instance_id"],
                        previous_local.get("instance_identity"),
                        previous_local["alias"],
                        previous_local["purpose"],
                        previous_local["reason"],
                        previous_local["state"],
                        previous_local["reserved_at"],
                        previous_local.get("released_at"),
                        previous_local.get("release_confirmed_by"),
                        previous_local.get("release_reason"),
                    ),
                )

    hconn: sqlite3.Connection | None = None
    conflict = False
    try:
        if _host_tx is None:
            hconn = _host_connect()
            hconn.execute("BEGIN IMMEDIATE")
        else:
            hconn = _host_tx
        if port_value > 0:
            rows = hconn.execute(
                "SELECT * FROM host_visibility_reservations WHERE state = 'reserved' AND port = ?",
                (port_value,),
            ).fetchall()
            for row in rows:
                same = (
                    row["workspace_id"] == ws_id
                    and row["instance_id"] == instance_id
                    and (instance_identity is None or row["instance_identity"] == instance_identity)
                )
                if not same:
                    conflict = True
                    break
        elif alias_key:
            rows = hconn.execute(
                "SELECT * FROM host_visibility_reservations WHERE state = 'reserved' "
                "AND port = 0 AND alias = ?",
                (alias_key,),
            ).fetchall()
            for row in rows:
                same = (
                    row["workspace_id"] == ws_id
                    and row["instance_id"] == instance_id
                    and (instance_identity is None or row["instance_identity"] == instance_identity)
                )
                if not same:
                    conflict = True
                    break
        if conflict:
            if _host_tx is None:
                hconn.execute("ROLLBACK")
                _restore_local_reservation()
            if port_value > 0:
                raise VisibilityConflictError(f"端口 {port_value} 已由另一工作区/实例保留，不能复用")
            raise VisibilityConflictError(f"别名 {alias_key} 已由另一工作区保留，不能复用")
        hconn.execute(
            "INSERT OR REPLACE INTO host_visibility_reservations("
            "port, address_family, listen_host, workspace_id, instance_id, instance_identity, "
            "alias, purpose, reason, state, reserved_at, released_at, release_confirmed_by, release_reason"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, NULL, NULL, NULL)",
            (
                port_value,
                family,
                host,
                ws_id,
                instance_id,
                instance_identity,
                alias_key,
                purpose,
                reason,
                same_owner_existing["reserved_at"] if same_owner_existing else now,
            ),
        )
        if _host_tx is None:
            hconn.execute("COMMIT")
    except Exception:
        if _host_tx is None and hconn is not None:
            with contextlib.suppress(sqlite3.Error):
                hconn.execute("ROLLBACK")
        if _host_tx is None and not conflict:
            _restore_local_reservation()
        raise
    finally:
        if _host_tx is None and hconn is not None:
            hconn.close()
    return _get_reservation(registry, port_value, family, host, alias_key)


def _get_reservation(
    registry: Any, port: int, family: str, host: str, alias: str = ""
) -> dict[str, Any]:
    row = registry._fetchone(
        "SELECT * FROM visibility_reservations WHERE port = ? AND address_family = ? "
        "AND listen_host = ? AND alias = ?",
        (port, family, host, (alias or "").strip()),
    )
    if row is None:
        raise VisibilityBlockedError("保留记录写入后未找到")
    return dict(row)


def _release_verification_blocker(
    registry: Any,
    *,
    workspace: Any | None,
    port: int,
    address_family: str,
    listen_host: str,
    alias: str,
) -> str | None:
    """释放前的权威核对：有效授权、生效路由与实际监听任一仍存在则阻断。"""
    try:
        grants = list_grants(registry)
    except Exception:  # noqa: BLE001 — 读取失败按阻断处理，避免误释放
        return "无法核对当前可见范围授权记录"
    for grant in grants:
        if grant.get("scope") != "public":
            continue
        try:
            grant_port = int(grant.get("listen_port") or 0)
        except (TypeError, ValueError):
            grant_port = 0
        grant_host = _canonical_listen_host(grant.get("listen_host") or "")
        if port > 0 and grant_port == port and (
            not listen_host
            or not grant_host
            or listen_host == grant_host
            or listen_host in {"0.0.0.0", "::"}
            or grant_host in {"0.0.0.0", "::"}
        ):
            family = str(grant.get("address_family") or "")
            if not family or family == address_family:
                return (
                    f"端口 {listen_host or grant_host}:{port} 仍存在有效公网授权"
                    f"（实例 {grant.get('instance_id')}，状态 {grant.get('status')}）"
                )
    if workspace is None:
        return None
    try:
        from local_webpage_access.visibility_routes import load_route_manifest

        plan = load_route_manifest(workspace)
        if plan is None and (Path(workspace.root) / "static-gateway" / "visibility-routes.json").exists():
            return "生效路由清单不可读，不能确认旧入口已清除"
    except Exception:  # noqa: BLE001 — 路由清单损坏时无法证明已清理
        return "无法核对生效路由清单，不能确认旧入口已清除"
    if plan is not None:
        for route in getattr(plan, "routes", []) or []:
            route_host = _canonical_listen_host(route.listen_host or "")
            route_port = int(route.listen_port or 0)
            route_aliases = {str(item).strip() for item in (getattr(route, "aliases", []) or [])}
            if alias and alias in route_aliases:
                return f"别名 {alias} 仍存在于生效路由清单"
            if port > 0 and route_port == port and (
                not listen_host
                or not route_host
                or listen_host == route_host
                or listen_host in {"0.0.0.0", "::"}
                or route_host in {"0.0.0.0", "::"}
            ):
                return f"端口 {listen_host or route_host}:{port} 仍存在于生效路由清单"
    if port > 0:
        from local_webpage_access.visibility_apply import listener_socket_state

        state = listener_socket_state(listen_host or "0.0.0.0", port)
        if state != "closed":
            return (
                f"端口 {listen_host or '0.0.0.0'}:{port} 仍处于监听状态或无法确认已关闭"
                f"（探测结果：{state}）"
            )
    return None


def release_reservation(
    registry: Any,
    *,
    port: int,
    address_family: str = "ipv4",
    listen_host: str = "",
    alias: str | None = None,
    verified_clear: bool,
    confirmed_by: str | None,
    release_reason: str,
    release_evidence: dict[str, Any] | None = None,
    workspace: Any | None = None,
    config: Any | None = None,
    gateway: Any | None = None,
) -> dict[str, Any]:
    """释放保留记录：必须核实旧监听/路由清除且有维护者明确确认。

    W10：具备工作区上下文时在操作锁内核对有效授权、生效路由与实际监听，
    不能只信任请求声明的证据；本地提交前保持主机保留，失败后重试可收敛。
    """
    if workspace is not None:
        from local_webpage_access.visibility_service import visibility_operation_lock

        with visibility_operation_lock(workspace):
            return _release_reservation_impl(
                registry,
                port=port,
                address_family=address_family,
                listen_host=listen_host,
                alias=alias,
                verified_clear=verified_clear,
                confirmed_by=confirmed_by,
                release_reason=release_reason,
                release_evidence=release_evidence,
                workspace=workspace,
            )
    return _release_reservation_impl(
        registry,
        port=port,
        address_family=address_family,
        listen_host=listen_host,
        alias=alias,
        verified_clear=verified_clear,
        confirmed_by=confirmed_by,
        release_reason=release_reason,
        release_evidence=release_evidence,
        workspace=None,
    )


def _release_reservation_impl(
    registry: Any,
    *,
    port: int,
    address_family: str = "ipv4",
    listen_host: str = "",
    alias: str | None = None,
    verified_clear: bool,
    confirmed_by: str | None,
    release_reason: str,
    release_evidence: dict[str, Any] | None = None,
    workspace: Any | None = None,
) -> dict[str, Any]:
    if not verified_clear:
        raise VisibilityBlockedError("旧监听/路由尚未核实清除，不能释放保留资源")
    if not confirmed_by or not str(confirmed_by).strip():
        raise VisibilityPolicyError("释放保留资源必须记录确认人")
    if not release_reason or not str(release_reason).strip():
        raise VisibilityPolicyError("释放保留资源必须记录原因")
    evidence = release_evidence if isinstance(release_evidence, dict) else {}
    active_connections = evidence.get("active_connections")
    backend_clear = evidence.get("backend_clear") is True
    external_mapping = evidence.get("external_mapping")
    mapping_ok = external_mapping is True or str(external_mapping or "").lower() in {
        "confirmed_removed",
        "removed",
        "none",
        "cleared",
    }
    if (
        not isinstance(active_connections, int)
        or isinstance(active_connections, bool)
        or active_connections != 0
        or not backend_clear
        or not mapping_ok
    ):
        raise VisibilityBlockedError(
            "释放保留资源必须提供核实证据：无活动长连接（active_connections=0）、"
            "后端已清空（backend_clear=true）且外部映射已移除（external_mapping=confirmed_removed）"
        )
    alias_key = (alias or "").strip()
    port_value, family, host = _normalize_reservation_target(
        port=port, address_family=address_family, listen_host=listen_host, alias=alias_key
    )
    if port_value == 0 and not alias_key:
        raise VisibilityPolicyError("释放别名保留必须指定 alias")
    # 旧工作区（基础 schema 无可见范围保留表）不得触碰主机台账或抛裸 sqlite 500；
    # 在核对授权/路由之前先识别并明确返回需先迁移的业务错误。
    try:
        probe = registry._fetchone(
            "SELECT 1 AS present FROM visibility_reservations LIMIT 1"
        )
        del probe
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            blocked = VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型，没有可释放的可见范围保留记录；"
                "请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 "
                "`lwa workspace visibility-migrate-apply` 切换"
            )
            blocked.code = "old_workspace"  # type: ignore[attr-defined]
            raise blocked from exc
        raise
    except AttributeError:
        pass
    blocker = _release_verification_blocker(
        registry,
        workspace=workspace,
        port=port_value,
        address_family=family,
        listen_host=host,
        alias=alias_key,
    )
    if blocker is not None:
        exc = VisibilityBlockedError(blocker)
        exc.code = "reservation_in_use"  # type: ignore[attr-defined]
        raise exc
    return _commit_reservation_release(
        registry, port_value, family, host, alias_key, confirmed_by, release_reason,
    )


def _commit_reservation_release(
    registry: Any, port_value: int, family: str, host: str, alias_key: str,
    confirmed_by: str, release_reason: str, *, expected: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """调用方已核实清除条件。临时别名只允许释放本次创建的那一条记录。"""
    now = now_iso()
    key = (port_value, family, host, alias_key)
    # 先锁住主机账本，只有本地提交成功才让其他工作区看到已释放。
    # 主机提交失败时仍保留资源，重试时即使本地已 released 也要收敛。
    with contextlib.closing(_host_connect()) as hconn, hconn:
        hconn.execute("BEGIN IMMEDIATE")
        with registry.txn() as tx:
            row = tx.execute(
                "SELECT * FROM visibility_reservations WHERE port = ? AND address_family = ? "
                "AND listen_host = ? AND alias = ?",
                key,
            ).fetchone()
            if row is None:
                raise VisibilityBlockedError("保留记录不存在")
            if expected is not None and (
                row["state"] != "reserved" or any(
                    row[k] != expected[k]
                    for k in ("instance_id", "instance_identity", "reserved_at", "purpose", "reason")
                )
            ):
                raise VisibilityBlockedError("临时保留记录已变化")
            owner = tx.execute(
                "SELECT value FROM workspace_meta WHERE key = 'workspace_id'"
            ).fetchone()
            if owner is None:
                raise VisibilityBlockedError("无法核对保留记录的工作区身份")
            # 已释放的旧记录可能与其他工作区后来申请的资源同名，重放不能影响新所有者。
            updated = hconn.execute(
                "UPDATE host_visibility_reservations SET state = 'released', released_at = ?, "
                "release_confirmed_by = ?, release_reason = ? "
                "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = ? "
                "AND state = 'reserved' AND workspace_id = ? AND instance_id = ? "
                "AND instance_identity IS ? AND reserved_at = ?",
                (now, confirmed_by, release_reason, *key, owner[0], row["instance_id"],
                 row["instance_identity"], row["reserved_at"]),
            )
            if row["state"] != "released":
                if not updated.rowcount and hconn.execute(
                    "SELECT 1 FROM host_visibility_reservations WHERE port = ? "
                    "AND address_family = ? AND listen_host = ? AND alias = ? AND state = 'reserved'",
                    key,
                ).fetchone():
                    raise VisibilityBlockedError("主机保留记录归属已改变，请先核对资源")
                tx.execute(
                    "UPDATE visibility_reservations SET state = 'released', released_at = ?, "
                    "release_confirmed_by = ?, release_reason = ? "
                    "WHERE port = ? AND address_family = ? AND listen_host = ? AND alias = ?",
                    (now, confirmed_by, release_reason, *key),
                )
    return _get_reservation(registry, port_value, family, host, alias_key)


def active_reservations(registry: Any) -> list[dict[str, Any]]:
    try:
        rows = registry._fetchall(
            "SELECT * FROM visibility_reservations WHERE state = 'reserved' ORDER BY port, address_family, listen_host"
        )
    except sqlite3.OperationalError as exc:
        # 旧工作区基础 schema（≤ v8）没有可见范围保留表：视为无活动保留。
        if "no such table" in str(exc).lower():
            return []
        raise
    return [dict(row) for row in rows]


def reserved_ports(registry: Any, *, include_host_ledger: bool = True) -> set[int]:
    ports = {int(row["port"]) for row in active_reservations(registry) if int(row["port"]) > 0}
    if include_host_ledger and host_ledger_path().is_file():
        try:
            hconn = _host_connect()
        except (OSError, sqlite3.Error):
            return ports
        try:
            rows = hconn.execute(
                "SELECT port FROM host_visibility_reservations WHERE state = 'reserved' AND port > 0"
            ).fetchall()
            ports.update(int(row["port"]) for row in rows)
        finally:
            hconn.close()
    return ports


def reserved_aliases(registry: Any) -> dict[str, str]:
    try:
        rows = registry._fetchall(
            "SELECT alias, instance_id FROM visibility_reservations "
            "WHERE state = 'reserved' AND alias IS NOT NULL AND alias != ''"
        )
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            rows = []
        else:
            raise
    aliases = {str(row["alias"]): str(row["instance_id"]) for row in rows}
    # 跨工作区主机账本中的活动别名同样不可复用（含 owner 相同的未核实保留）。
    if host_ledger_path().is_file():
        try:
            hconn = _host_connect()
        except (OSError, sqlite3.Error):
            return aliases
        try:
            for row in hconn.execute(
                "SELECT alias, instance_id FROM host_visibility_reservations "
                "WHERE state = 'reserved' AND alias IS NOT NULL AND alias != ''"
            ):
                aliases.setdefault(str(row["alias"]), str(row["instance_id"]))
        finally:
            hconn.close()
    return aliases


def is_port_reserved(registry: Any, port: int) -> bool:
    return port in reserved_ports(registry)


__all__ = [
    "WORKSPACE_HOST_KEY",
    "bind_workspace_host",
    "current_host_identity",
    "get_workspace_host_identity",
    "workspace_compile_guard",
    "record_instance_delete_retraction",
    "reserve_alias_retraction",
    "reserve_public_retraction",
    "ACTIVE_STATES",
    "TOMBSTONE_STATES",
    "active_reservations",
    "create_operation",
    "ensure_instance_identity",
    "get_instance_state",
    "get_operation",
    "claim_operation_retry",
    "PRIVATE_SCOPE_SOURCE_LABELS",
    "has_unfinished_operations",
    "host_ledger_path",
    "is_port_reserved",
    "list_grants",
    "list_operations",
    "list_unfinished_operations",
    "release_reservation",
    "restore_private_grants",
    "begin_private_retraction",
    "reserve_resource",
    "reserved_aliases",
    "reserved_ports",
    "retire_instance_identity",
    "set_instance_policy",
    "source_identity_for",
    "update_operation",
    "update_public_binding",
]

# ---- W01.04 workspace classification -----------------------------------------

WORKSPACE_MODEL_VERSION_KEY = "visibility_model_version"
MIGRATION_STATE_KEY = "visibility_migration_state"
MIGRATION_UNRESOLVED_STATES = frozenset(
    {
        "in_progress",
        "failed",
        "recovery_required",
        "rolled_back_pending",
        "restore_in_progress",
        "restore_failed",
    }
)


def mark_workspace_model_ready(registry: Any, *, version: int = 1) -> None:
    """新模型工作区写版本标记（workspace_meta），不改变实例授权。"""
    with registry.txn() as tx:
        tx.execute(
            "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
            (WORKSPACE_MODEL_VERSION_KEY, str(version)),
        )


def get_workspace_model_marker(registry: Any) -> int | None:
    row = registry._fetchone(
        "SELECT value FROM workspace_meta WHERE key = ?", (WORKSPACE_MODEL_VERSION_KEY,)
    )
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def classify_workspace(root: Path) -> str:
    """只读识别工作区：``new`` / ``legacy`` / ``current`` / ``migrated`` / ``recovery_required``。

    不创建配置、不打开/迁移数据库、不写任何文件；冲突或中断切换必须进入恢复流程。
    """
    import sqlite3

    from local_webpage_access.paths import Workspace
    from local_webpage_access.visibility_policy import parse_workspace_visibility

    ws = Workspace(root)
    # W09-B18：迁移日志本身属于未完成标记；即使数据库尚未升级/尚未写 meta，
    # 中断的 in_progress/restore_* 日志也必须使工作区进入恢复态。
    journal_path = ws.root / "run" / "visibility-migration-journal.json"
    if journal_path.is_file():
        try:
            journal_data = __import__("json").loads(journal_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return "recovery_required"
        if not isinstance(journal_data, dict) or str(
            journal_data.get("status") or ""
        ) in MIGRATION_UNRESOLVED_STATES:
            return "recovery_required"
    has_config = ws.config_path.is_file()
    has_visibility = False
    if has_config:
        try:
            import yaml

            raw = yaml.safe_load(ws.config_path.read_text(encoding="utf-8")) or {}
            if not isinstance(raw, dict):
                return "recovery_required"
            if "visibility" in raw and raw.get("visibility") is not None:
                parse_workspace_visibility(raw["visibility"])
                has_visibility = True
        except Exception:  # noqa: BLE001 — 配置损坏/策略非法都需恢复诊断
            return "recovery_required"

    has_db = ws.db_path.is_file()
    migration_state: str | None = None
    marker: int | None = None
    legacy_rows = False
    if has_db:
        try:
            # W09-B24：无旁路文件时用 immutable=1，只读分类不得生成 -wal/-shm；
            # W09-B06：只要 -wal 或 -journal 非空（即使缺少 -shm 旁路），
            # 就必须用 mode=ro 读取最新提交，否则会读到旧页并漏判恢复态。
            wal_side = ws.db_path.with_name(ws.db_path.name + "-wal")
            journal_side = ws.db_path.with_name(ws.db_path.name + "-journal")
            try:
                has_wal_or_journal = (
                    wal_side.is_file()
                    and wal_side.stat().st_size > 0
                ) or (
                    journal_side.is_file()
                    and journal_side.stat().st_size > 0
                )
            except OSError:
                # 无法探测旁路文件时保守关闭 immutable，避免读到旧页漏判恢复态。
                has_wal_or_journal = True
            if has_wal_or_journal:
                uri = f"{ws.db_path.resolve().as_uri()}?mode=ro"
            else:
                uri = f"{ws.db_path.resolve().as_uri()}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            conn.row_factory = sqlite3.Row
            try:
                tables = {
                    row["name"]
                    for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                if "workspace_meta" in tables:
                    meta = {
                        row["key"]: row["value"]
                        for row in conn.execute("SELECT key, value FROM workspace_meta")
                    }
                    migration_state = meta.get(MIGRATION_STATE_KEY)
                    try:
                        marker = int(meta[WORKSPACE_MODEL_VERSION_KEY])
                    except (KeyError, TypeError, ValueError):
                        marker = None
                if "instances" in tables:
                    legacy_rows = conn.execute("SELECT COUNT(*) FROM instances").fetchone()[0] > 0
            finally:
                conn.close()
        except sqlite3.Error:
            return "recovery_required"
    if migration_state in MIGRATION_UNRESOLVED_STATES:
        return "recovery_required"
    if migration_state == "completed":
        return "migrated" if has_visibility else "recovery_required"
    if not has_db and not has_config:
        return "new"
    if has_visibility:
        if has_db and legacy_rows and marker is None:
            return "recovery_required"
        return "current"
    if has_db or has_config:
        return "legacy"
    return "new"


__all__ += ["classify_workspace", "get_workspace_model_marker", "mark_workspace_model_ready"]

# ---- W02.04 / W02.05 retraction, host binding -------------------------------

WORKSPACE_HOST_KEY = "visibility_host_identity"


def current_host_identity() -> str:
    """返回本机稳定身份摘要；恢复/复制到另一主机时与记录不一致。"""
    import platform

    machine_id = ""
    for candidate in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            text = Path(candidate).read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if text:
            machine_id = text
            break
    # 不调用 uuid.getnode()：macOS 上会通过 subprocess 调 ifconfig/arp/netstat，
    # 既有测试/沙箱将外部子进程视为额外 spawn，且主机身份不应依赖外部命令。
    return digest_payload(
        {
            "machine_id": machine_id or None,
            "node": platform.node(),
            "system": platform.system(),
            "machine": platform.machine(),
        }
    )


def get_workspace_host_identity(registry: Any) -> str | None:
    row = registry._fetchone(
        "SELECT value FROM workspace_meta WHERE key = ?", (WORKSPACE_HOST_KEY,)
    )
    return str(row["value"]) if row and row["value"] else None


def workspace_compile_guard(registry: Any, workspace: Any = None) -> str | None:
    """启动/重载/配置生成统一守卫：迁移未完成或主机身份不匹配时拒绝生成路由。

    返回拒绝原因；None 表示允许。读取失败按 fail-closed 返回原因，绝不因
    workspace_meta 缺失而放行不安全的旧公网路由。
    """
    try:
        row = registry._fetchone(
            "SELECT value FROM workspace_meta WHERE key = ?", (MIGRATION_STATE_KEY,)
        )
        migration_state = str(row["value"]) if row is not None else None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            migration_state = None
        else:
            return f"无法读取迁移状态，拒绝生成/重载路由：{exc}"
    except Exception as exc:  # noqa: BLE001
        return f"无法读取迁移状态，拒绝生成/重载路由：{exc}"
    if migration_state in MIGRATION_UNRESOLVED_STATES:
        allowed = False
        if workspace is not None:
            try:
                from local_webpage_access.visibility_runtime import migration_start_allowed

                allowed = migration_start_allowed(workspace)
            except Exception:  # noqa: BLE001
                allowed = False
        if not allowed:
            return f"工作区迁移状态为 {migration_state}，完成迁移/恢复前拒绝生成或重载路由"
    try:
        stored = get_workspace_host_identity(registry)
    except Exception as exc:  # noqa: BLE001
        return f"无法读取工作区主机身份，拒绝生成/重载路由：{exc}"
    if stored:
        try:
            current = current_host_identity()
        except Exception as exc:  # noqa: BLE001
            return f"无法计算当前主机身份，拒绝生成/重载路由：{exc}"
        if str(stored) != str(current):
            return (
                "工作区主机身份不匹配（疑似复制的工作区或已在另一主机恢复），"
                "拒绝生成/重载路由；请先核对主机绑定"
            )
    return None


def bind_workspace_host(registry: Any, host_identity: str | None = None) -> tuple[str, bool]:
    """记录工作区绑定的主机身份；返回 ``(host_identity, changed)``。"""
    value = host_identity or current_host_identity()
    existing = get_workspace_host_identity(registry)
    if existing is None:
        with registry.txn() as tx:
            tx.execute(
                "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                (WORKSPACE_HOST_KEY, value),
            )
        return value, False
    return existing, existing != value


def _route_alias_for_delete(registry: Any, instance_id: str) -> str | None:
    for table in ("static_sites", "containers"):
        with contextlib.suppress(sqlite3.Error):
            row = registry._fetchone(
                f"SELECT route_host FROM {table} WHERE instance_id = ? AND route_mode = 'name'",
                (instance_id,),
            )
            if row and row["route_host"]:
                return str(row["route_host"])
    return None


def record_instance_delete_retraction(registry: Any, instance_id: str) -> dict[str, Any] | None:
    """实例删除前持久化撤回意图与受影响资源（不随实例子表删除）。

    仅对新模型中有 active 身份与公开授权/别名的实例生效；旧工作区保持原行为。
    """
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return None
    ws_id = state["workspace_id"]
    identity = state["identity"]
    grants = [
        g
        for g in list_grants(registry, instance_id=instance_id)
        if g["instance_identity"] == identity and g["scope"] == "public"
    ]
    alias = _route_alias_for_delete(registry, instance_id)
    if not grants and not alias:
        with registry.txn() as tx:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
                "WHERE instance_identity = ? AND status IN ('pending','active','revoking')",
                (now_iso(), identity),
            )
            tx.execute(
                "UPDATE visibility_identities SET state = 'deleted', public_mode = NULL, "
                "operation_stage = 'stable', updated_at = ? WHERE instance_id = ?",
                (now_iso(), instance_id),
            )
        return {"identity": identity, "operation_id": None, "alias": None, "reservations": []}
    op_id = f"delete-{instance_id}-{identity[:8]}-{uuid.uuid4().hex[:6]}"
    reservations: list[dict[str, Any]] = []
    for grant in grants:
        port = grant.get("listen_port")
        if isinstance(port, int) and port > 0:
            reservations.append(
                reserve_resource(
                    registry,
                    port=port,
                    address_family=grant.get("address_family") or "ipv4",
                    listen_host=grant.get("listen_host") or "",
                    instance_id=instance_id,
                    instance_identity=identity,
                    purpose="public",
                    reason=f"instance deleted; route/listener cleanup unverified ({op_id})",
                    workspace_id=ws_id,
                )
            )
    if alias:
        reservations.append(
            reserve_resource(
                registry,
                port=0,
                instance_id=instance_id,
                instance_identity=identity,
                alias=alias,
                purpose="alias",
                reason=f"instance deleted; alias cleanup unverified ({op_id})",
                workspace_id=ws_id,
            )
        )
    op = create_operation(
        registry,
        operation_id=op_id,
        kind="visibility.retract_on_delete",
        payload={
            "event": "delete",
            "instance_id": instance_id,
            "instance_identity": identity,
            "alias": alias,
            "public_bindings": [
                {
                    "mode": g.get("public_mode"),
                    "address_family": g.get("address_family"),
                    "listen_host": g.get("listen_host"),
                    "listen_port": g.get("listen_port"),
                }
                for g in grants
            ],
        },
        workspace_id=ws_id,
        instance_id=instance_id,
        instance_identity=identity,
        stage="retracted_unverified",
        status="pending",
    )
    now = now_iso()
    with registry.txn() as tx:
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
            "WHERE instance_identity = ? AND status IN ('pending','active','revoking')",
            (now, identity),
        )
        tx.execute(
            "UPDATE visibility_identities SET state = 'deleted', public_mode = NULL, "
            "operation_stage = 'retracted_unverified', updated_at = ? WHERE instance_id = ?",
            (now, instance_id),
        )
    return {
        "identity": identity,
        "operation_id": op["operation_id"],
        "alias": alias,
        "reservations": reservations,
    }


def reserve_alias_retraction(
    registry: Any, instance_id: str, alias: str | None, *, reason: str = "alias changed"
) -> dict[str, Any] | None:
    """改别名/清除别名前保留旧别名（仅新模型 active 身份）。"""
    if not alias:
        return None
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return None
    return reserve_resource(
        registry,
        port=0,
        instance_id=instance_id,
        instance_identity=state["identity"],
        alias=alias,
        purpose="alias",
        reason=reason,
        workspace_id=state["workspace_id"],
    )


def reserve_public_retraction(
    registry: Any,
    instance_id: str,
    *,
    mode: str | None = None,
    address_family: str = "ipv4",
    listen_host: str = "",
    listen_port: int = 0,
    reason: str,
) -> dict[str, Any] | None:
    """撤回公开入口前保留其专用监听端口（仅新模型 active 身份）。"""
    if not isinstance(listen_port, int) or listen_port <= 0:
        return None
    state = get_instance_state(registry, instance_id)
    if not state or state.get("state") not in ACTIVE_STATES:
        return None
    return reserve_resource(
        registry,
        port=listen_port,
        address_family=address_family or "ipv4",
        listen_host=listen_host or "",
        instance_id=instance_id,
        instance_identity=state["identity"],
        purpose="public",
        reason=reason,
        workspace_id=state["workspace_id"],
    )

def begin_private_retraction(
    registry: Any, instance_id: str, scopes: Iterable[str], *, operation_stage: str = "retracting"
) -> dict[str, Any]:
    """缩减私网范围前先把对应私网授权置为 revoking，确保中断后旧入口不复活。"""
    targets = [str(scope) for scope in dict.fromkeys(scopes) if str(scope) in ("lan", "tailscale")]
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if row is None:
            raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
        if row["state"] not in ACTIVE_STATES:
            raise VisibilityBlockedError(
                f"实例 {instance_id} 身份状态为 {row['state']}，需恢复流程"
            )
        if targets:
            now = now_iso()
            for scope in targets:
                tx.execute(
                    "UPDATE visibility_grants SET status = 'revoking', updated_at = ? "
                    "WHERE instance_identity = ? AND scope = ? "
                    "AND status IN ('pending','active')",
                    (now, row["identity"], scope),
                )
            tx.execute(
                "UPDATE visibility_identities SET operation_stage = ?, updated_at = ? "
                "WHERE instance_id = ?",
                (operation_stage, now, instance_id),
            )
        result = _instance_state_from_tx(tx, instance_id)
    assert result is not None
    return result


def restore_private_grants(
    registry: Any,
    instance_id: str,
    scopes: Iterable[str],
    *,
    operation_stage: str | None = None,
) -> None:
    """回滚已核实后恢复尚未提交缩减的私网授权（仅限 revoking 状态）。"""
    targets = [str(scope) for scope in dict.fromkeys(scopes) if str(scope) in ("lan", "tailscale")]
    if not targets and operation_stage is None:
        return
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if row is None:
            return
        now = now_iso()
        for scope in targets:
            tx.execute(
                "UPDATE visibility_grants SET status = 'active', updated_at = ? "
                "WHERE instance_identity = ? AND scope = ? AND status = 'revoking'",
                (now, row["identity"], scope),
            )
        if operation_stage is not None:
            tx.execute(
                "UPDATE visibility_identities SET operation_stage = ?, updated_at = ? "
                "WHERE instance_id = ? AND operation_stage = 'retracting'",
                (operation_stage, now, instance_id),
            )


def begin_public_retraction(
    registry: Any, instance_id: str, *, operation_stage: str = "retracting"
) -> dict[str, Any]:
    """撤旧持久化：把公网授权置为 ``revoking`` 并进入撤回阶段。

    此时保留 ``public_mode`` 与 grant 的旧绑定，使撤旧失败/核实失败后仍可被
    出口依赖查询和 ``revoke`` 重试发现；路由编译器会忽略 ``revoking`` 的旧
    公网授权，确保按库重编译不会复活旧入口。只有网关撤旧并核实关闭后，
    :func:`mark_public_retracted` 才把授权置为 ``revoked`` 并清空 ``public_mode``。
    """
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT * FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        if row is None:
            raise VisibilityBlockedError(f"实例 {instance_id} 缺少可见范围身份")
        if row["state"] not in ACTIVE_STATES:
            raise VisibilityBlockedError(
                f"实例 {instance_id} 身份状态为 {row['state']}，需恢复流程"
            )
        now = now_iso()
        tx.execute(
            "UPDATE visibility_grants SET status = 'revoking', updated_at = ? "
            "WHERE instance_identity = ? AND scope = 'public' "
            "AND status IN ('pending','active','revoking')",
            (now, row["identity"]),
        )
        tx.execute(
            "UPDATE visibility_identities SET operation_stage = ?, updated_at = ? "
            "WHERE instance_id = ?",
            (operation_stage, now, instance_id),
        )
        result = _instance_state_from_tx(tx, instance_id)
    assert result is not None
    return result


def mark_public_retracted(registry: Any, instance_id: str) -> None:
    """撤旧网关应用并核实关闭后记录持久化阶段并撤销旧公网授权。"""
    with registry.txn() as tx:
        row = tx.execute(
            "SELECT identity FROM visibility_identities WHERE instance_id = ?", (instance_id,)
        ).fetchone()
        now = now_iso()
        if row is not None:
            tx.execute(
                "UPDATE visibility_grants SET status = 'revoked', updated_at = ? "
                "WHERE instance_identity = ? AND scope = 'public' "
                "AND status IN ('pending','active','revoking')",
                (now, row["identity"]),
            )
        tx.execute(
            "UPDATE visibility_identities SET public_mode = NULL, operation_stage = 'retracted', "
            "updated_at = ? WHERE instance_id = ?",
            (now, instance_id),
        )

