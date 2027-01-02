"""W10.04：本机 Agent / MCP 可见范围只读与受信确认约束。

远程 Agent 不新增权限；本轮不改变冻结 Agent 工具契约，提供可被本机接口/工具层
复用的脱敏快照、只读预览与严格受信确认闸门。若没有任何可信本机确认通道，
只允许预览并把变更转交维护者，绝不退化为自动确认。
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from local_webpage_access.visibility_policy import VisibilityPolicyError

@dataclass(frozen=True)
class ConfirmationContext:
    """调用方声明的确认通道；所有字段缺一不可，未知来源一律拒绝。"""

    channel: str = "none"  # local_trusted / remote_agent / import_metadata / legacy_client / automation / none
    trusted_local: bool = False
    operator_kind: str = "unknown"  # maintainer / agent / automation / catalog / unknown
    token_valid: bool = False
    request_source: str = ""
    loopback: bool = False


#: Agent 预览确认摘要一次性登记（TTL + 成功应用后消费），防止相同摘要无限重放。
_PREVIEW_TTL_SECONDS = 600
#: 并发领取租约：进程领取后崩溃超过该时长可由后续请求重新领取（超时恢复）。
_PREVIEW_CLAIM_TTL_SECONDS = 60.0
_PREVIEW_LOCK = threading.Lock()
# 兼容旧单元测试/无工作区调用的内存登记；真实 preview/apply 使用工作区共享 SQLite。
_PREVIEW_GRANTS: dict[str, tuple[float, str]] = {}
_CONSUMED_PREVIEWS: set[str] = set()
# digest -> {"until": float, "owner": str, "operation_id": str}
_PREVIEW_CLAIMS: dict[str, dict[str, Any]] = {}
_PREVIEW_META: dict[str, dict[str, str]] = {}
_PREVIEW_APPLY_THREAD_LOCK = threading.Lock()


def _preview_scope(workspace: Any, workspace_root: str | None = None) -> str:
    if workspace_root:
        return str(workspace_root)
    return str(getattr(workspace, "root", "") or "")


def _preview_store_path(workspace: Any) -> Path | None:
    root = getattr(workspace, "root", None) if workspace is not None else None
    if root is None:
        return None
    return Path(root) / "run" / "agent-preview-grants.sqlite"


def _preview_db(workspace: Any) -> sqlite3.Connection:
    path = _preview_store_path(workspace)
    assert path is not None
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=8.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 8000")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS preview_grants (
            digest          TEXT PRIMARY KEY,
            workspace       TEXT NOT NULL,
            action          TEXT NOT NULL DEFAULT '',
            target          TEXT NOT NULL DEFAULT '',
            request_digest  TEXT NOT NULL DEFAULT '',
            expires_at      REAL NOT NULL,
            status          TEXT NOT NULL DEFAULT 'issued'
                            CHECK (status IN ('issued','claimed','consumed','expired')),
            claim_owner     TEXT,
            claimed_at      REAL,
            consumed_at     REAL,
            created_at      REAL NOT NULL,
            operation_id    TEXT NOT NULL DEFAULT ''
        )
        """
    )
    # 兼容旧库：补充绑定 operation_id 列。
    cols = {str(row[1]) for row in conn.execute("PRAGMA table_info(preview_grants)").fetchall()}
    if "operation_id" not in cols:
        conn.execute(
            "ALTER TABLE preview_grants ADD COLUMN operation_id TEXT NOT NULL DEFAULT ''"
        )
    return conn


def _request_digest_for_preview(
    *,
    action: str,
    instance_id: str | None,
    private: list[str] | None,
    mode: str | None,
    listen_host: str | None,
    listen_port: int | None,
    address_family: str | None,
    enabled: bool | None,
    lan_networks: list[str] | None,
    http_share_scopes: list[str] | None,
    alias: str | None,
    expected_revision: int | None,
    session_source: str | None,
    session_kind: str | None,
    entry_host: str | None,
) -> str:
    """绑定预览与确认的动作、目标及请求参数摘要（同源参数归一化）。"""
    from local_webpage_access.visibility_policy import digest_payload

    payload = {
        "action": str(action),
        "instance_id": instance_id,
        "private": list(private) if private is not None else None,
        "mode": mode,
        "listen_host": listen_host,
        "listen_port": listen_port,
        "address_family": address_family,
        "enabled": enabled,
        "lan_networks": list(lan_networks) if lan_networks is not None else None,
        "http_share_scopes": (
            list(http_share_scopes) if http_share_scopes is not None else None
        ),
        "alias": alias,
        "expected_revision": expected_revision,
        "session_source": session_source,
        "session_kind": session_kind,
        "entry_host": entry_host,
    }
    return digest_payload(payload)


def _preview_target_for(action: str, instance_id: str | None) -> str:
    target_actions = {"set-private", "set", "private", "publish", "switch", "revoke"}
    return str(instance_id) if action in target_actions and instance_id else ""


def _register_preview_grant(
    scope: str,
    digest: str | None,
    *,
    workspace: Any = None,
    action: str | None = None,
    target: str | None = None,
    request_digest: str | None = None,
) -> float | None:
    if not digest:
        return None
    now = time.time()
    expires = now + _PREVIEW_TTL_SECONDS
    if workspace is not None and _preview_store_path(workspace) is not None:
        request_text = str(request_digest or "").strip()
        if not request_text:
            raise AgentVisibilityConfirmationError(
                "预览确认摘要缺少请求参数摘要，拒绝签发",
                code="stale_preview",
            )
        # 共享存储（跨进程）：预览只登记一次，apply 原子领取后才消费。
        conn = _preview_db(workspace)
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM preview_grants WHERE expires_at < ? AND status IN ('issued','expired')",
                (now - 86400,),
            )
            existing = conn.execute(
                "SELECT status, expires_at FROM preview_grants WHERE digest = ?",
                (digest,),
            ).fetchone()
            if existing is not None and str(existing["status"]) in ("claimed", "consumed"):
                # 禁止覆盖 claimed/consumed（防止 INSERT OR REPLACE 复活已消费摘要）。
                conn.execute("COMMIT")
                return float(existing["expires_at"])
            if existing is not None:
                conn.execute(
                    "UPDATE preview_grants SET workspace = ?, action = ?, target = ?, "
                    "request_digest = ?, expires_at = ?, status = 'issued', claim_owner = NULL, "
                    "claimed_at = NULL, consumed_at = NULL, operation_id = '', created_at = ? "
                    "WHERE digest = ? AND status IN ('issued','expired')",
                    (
                        scope,
                        str(action or ""),
                        str(target or ""),
                        request_text,
                        expires,
                        now,
                        digest,
                    ),
                )
            else:
                conn.execute(
                    "INSERT INTO preview_grants("
                    "digest, workspace, action, target, request_digest, expires_at, status, "
                    "claim_owner, claimed_at, consumed_at, created_at, operation_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'issued', NULL, NULL, NULL, ?, '')",
                    (
                        digest,
                        scope,
                        str(action or ""),
                        str(target or ""),
                        request_text,
                        expires,
                        now,
                    ),
                )
            conn.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()
        return expires
    with _PREVIEW_LOCK:
        if digest in _CONSUMED_PREVIEWS:
            # 已消费摘要不得复活。
            return None
        if digest in _PREVIEW_CLAIMS:
            existing_grant = _PREVIEW_GRANTS.get(digest)
            return existing_grant[0] if existing_grant is not None else None
        existing_grant = _PREVIEW_GRANTS.get(digest)
        if existing_grant is not None and existing_grant[1] != scope:
            return existing_grant[0]
        _PREVIEW_GRANTS[digest] = (expires, scope)
        meta = {
            key: value
            for key, value in (
                ("action", str(action or "")),
                ("target", str(target or "")),
                ("request_digest", str(request_digest or "")),
            )
            if value
        }
        if meta:
            _PREVIEW_META[digest] = meta
        if len(_PREVIEW_GRANTS) > 2048:
            for key, (exp, _scope) in list(_PREVIEW_GRANTS.items()):
                if exp <= now:
                    _PREVIEW_GRANTS.pop(key, None)
                    _PREVIEW_META.pop(key, None)
    return expires


def _assert_preview_grant(scope: str, digest: str | None) -> None:
    if not digest:
        raise AgentVisibilityConfirmationError(
            "缺少预览确认摘要（preview_digest）；请先调用可见范围预览",
            code="missing_confirmation",
        )
    now = time.time()
    with _PREVIEW_LOCK:
        grant = _PREVIEW_GRANTS.get(digest)
        consumed = digest in _CONSUMED_PREVIEWS
    if consumed:
        raise AgentVisibilityConfirmationError(
            "该预览确认摘要已使用，不能重放；请重新预览后再确认",
            code="stale_preview",
        )
    if grant is None or grant[1] != scope:
        raise AgentVisibilityConfirmationError(
            "预览确认摘要不是由本工作区 Agent 预览签发，或已失效；请先调用预览",
            code="stale_preview",
        )
    if grant[0] <= now:
        raise AgentVisibilityConfirmationError(
            "预览确认摘要已过期；请重新预览后再确认",
            code="stale_preview",
        )


def _consume_preview_grant(digest: str) -> None:
    if not digest:
        return
    with _PREVIEW_LOCK:
        _PREVIEW_GRANTS.pop(digest, None)
        _PREVIEW_CLAIMS.pop(digest, None)
        _PREVIEW_META.pop(digest, None)
        _CONSUMED_PREVIEWS.add(digest)
        if len(_CONSUMED_PREVIEWS) > 4096:
            _CONSUMED_PREVIEWS.clear()


def _claim_preview_grant(
    scope: str,
    digest: str | None,
    *,
    workspace: Any = None,
    action: str = "",
    target: str = "",
    request_digest: str = "",
    operation_id: str = "",
) -> dict[str, Any]:
    """原子领取一次性预览摘要（内存兼容路径或工作区共享 SQLite）。"""
    if not digest:
        raise AgentVisibilityConfirmationError(
            "缺少预览确认摘要（preview_digest）；请先调用可见范围预览",
            code="missing_confirmation",
        )
    claim_request_digest = str(request_digest or "").strip()
    if not claim_request_digest:
        raise AgentVisibilityConfirmationError(
            "预览确认缺少请求参数摘要，拒绝领取",
            code="stale_preview",
        )
    now = time.time()
    # 旧单元测试直接注入/覆盖 _PREVIEW_GRANTS 时优先遵循其内存状态。
    with _PREVIEW_LOCK:
        memory_grant = _PREVIEW_GRANTS.get(digest)
        memory_consumed = digest in _CONSUMED_PREVIEWS
        if memory_consumed:
            raise AgentVisibilityConfirmationError(
                "该预览确认摘要已使用，不能重放；请重新预览后再确认",
                code="stale_preview",
            )
        if memory_grant is not None:
            if memory_grant[1] != scope:
                raise AgentVisibilityConfirmationError(
                    "预览确认摘要不是由本工作区 Agent 预览签发，或已失效；请先调用预览",
                    code="stale_preview",
                )
            if memory_grant[0] <= now:
                raise AgentVisibilityConfirmationError(
                    "预览确认摘要已过期；请重新预览后再确认",
                    code="stale_preview",
                )
            meta = _PREVIEW_META.get(digest)
            if meta:
                meta_request = str(meta.get("request_digest") or "").strip()
                if (
                    str(meta.get("action") or "") != str(action or "")
                    or str(meta.get("target") or "") != str(target or "")
                    or not meta_request
                    or meta_request != claim_request_digest
                ):
                    raise AgentVisibilityConfirmationError(
                        "预览确认摘要与当前动作、目标或请求参数不匹配；请重新预览",
                        code="stale_preview",
                    )
            existing_claim = _PREVIEW_CLAIMS.get(digest)
            if existing_claim is not None:
                raise AgentVisibilityConfirmationError(
                    "该预览确认摘要正由另一请求领取处理，不能并发重放；请稍后查询结果或重新预览",
                    code="stale_preview",
                )
            owner = f"memory-{uuid.uuid4().hex}"
            _PREVIEW_CLAIMS[digest] = {
                "until": now + _PREVIEW_CLAIM_TTL_SECONDS,
                "owner": owner,
                "operation_id": str(operation_id or ""),
            }
            return {
                "kind": "memory",
                "digest": digest,
                "owner": owner,
                "operation_id": str(operation_id or ""),
            }
    if workspace is None or _preview_store_path(workspace) is None:
        raise AgentVisibilityConfirmationError(
            "预览确认摘要不是由本工作区 Agent 预览签发，或已失效；请先调用预览",
            code="stale_preview",
        )
    conn = _preview_db(workspace)
    owner = f"claim-{uuid.uuid4().hex}"
    op_binding = str(operation_id or "").strip()
    conflict_reason: str | None = None
    claimed = False
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM preview_grants WHERE digest = ?", (digest,)
        ).fetchone()
        if row is None:
            conflict_reason = "预览确认摘要不是由本工作区 Agent 预览签发，或已失效；请先调用预览"
        else:
            data = dict(row)
            stored_request_digest = str(data.get("request_digest") or "").strip()
            if (
                str(data.get("workspace") or "") != scope
                or str(data.get("action") or "") != str(action or "")
                or str(data.get("target") or "") != str(target or "")
                or not stored_request_digest
                or stored_request_digest != claim_request_digest
            ):
                conflict_reason = "预览确认摘要与当前动作、目标或请求参数不匹配；请重新预览"
            elif str(data.get("status")) == "consumed":
                conflict_reason = "该预览确认摘要已使用，不能重放；请重新预览后再确认"
            elif float(data.get("expires_at") or 0.0) <= now:
                cur = conn.execute(
                    "UPDATE preview_grants SET status = 'expired', claim_owner = NULL, "
                    "claimed_at = NULL, operation_id = '' WHERE digest = ? "
                    "AND status IN ('issued','claimed')",
                    (digest,),
                )
                if cur.rowcount != 1:
                    conflict_reason = "预览确认摘要状态已变化；请重新预览后再确认"
                else:
                    conflict_reason = "预览确认摘要已过期；请重新预览后再确认"
            elif str(data.get("status")) == "claimed":
                claimed_at = float(data.get("claimed_at") or 0.0)
                if claimed_at + _PREVIEW_CLAIM_TTL_SECONDS > now:
                    conflict_reason = (
                        "该预览确认摘要正由另一请求领取处理，不能并发重放；"
                        "请稍后查询结果或重新预览"
                    )
                else:
                    # 租约过期且调用方未完成消费：标记 expired 而不覆盖 claim_owner，
                    # 防止旧进程恢复后与新领取并发双写；需重新预览取得新授权。
                    cur = conn.execute(
                        "UPDATE preview_grants SET status = 'expired', claim_owner = NULL, "
                        "claimed_at = NULL, operation_id = '' WHERE digest = ? "
                        "AND status = 'claimed' AND claim_owner = ? AND claimed_at = ?",
                        (digest, str(data.get("claim_owner") or ""), data.get("claimed_at")),
                    )
                    if cur.rowcount != 1:
                        conflict_reason = "预览确认摘要状态已变化；请重新预览后再确认"
                    else:
                        conflict_reason = (
                            "该预览确认摘要的领取租约已过期，不能覆盖在途领取；"
                            "请重新预览后再确认"
                        )
            elif str(data.get("status")) != "issued":
                conflict_reason = "预览确认摘要已失效；请重新预览"
            else:
                cur = conn.execute(
                    "UPDATE preview_grants SET status = 'claimed', claim_owner = ?, "
                    "claimed_at = ?, operation_id = ? WHERE digest = ? AND status = 'issued'",
                    (owner, now, op_binding, digest),
                )
                if cur.rowcount != 1:
                    conflict_reason = "预览确认摘要正由另一请求领取处理，不能并发重放；请重新预览"
                else:
                    claimed = True
        if conflict_reason is None:
            conn.execute("COMMIT")
        else:
            conn.execute("ROLLBACK")
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise AgentVisibilityConfirmationError(
            "预览确认共享存储暂不可用，请稍后重试或重新预览",
            code="stale_preview",
        ) from None
    finally:
        conn.close()
    if conflict_reason is not None or not claimed:
        raise AgentVisibilityConfirmationError(
            conflict_reason or "预览确认摘要领取失败；请重新预览",
            code="stale_preview",
        )
    return {
        "kind": "db",
        "digest": digest,
        "owner": owner,
        "operation_id": op_binding,
        "workspace": workspace,
    }


def _renew_preview_claim(claim: dict[str, Any]) -> bool:
    """续租当前预览领取；返回是否仍由本领取者持有。"""
    digest = str(claim.get("digest") or "")
    owner = str(claim.get("owner") or "")
    operation_id = str(claim.get("operation_id") or "")
    if not digest or not owner:
        return False
    now = time.time()
    if claim.get("kind") == "memory":
        with _PREVIEW_LOCK:
            existing = _PREVIEW_CLAIMS.get(digest)
            if not isinstance(existing, dict):
                return False
            if existing.get("owner") != owner or existing.get("operation_id") != operation_id:
                return False
            existing["until"] = now + _PREVIEW_CLAIM_TTL_SECONDS
            return True
    workspace = claim.get("workspace")
    try:
        conn = _preview_db(workspace)
    except sqlite3.Error:
        return False
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE preview_grants SET claimed_at = ? WHERE digest = ? AND status = 'claimed' "
            "AND claim_owner = ? AND operation_id = ?",
            (now, digest, owner, operation_id),
        )
        conn.execute("COMMIT")
        return cur.rowcount == 1
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        return False
    finally:
        conn.close()


class _PreviewLeaseHeartbeat:
    """写入期间续租预览领取，避免长耗时写入期间租约过期。"""

    def __init__(self, claim: dict[str, Any]) -> None:
        self._claim = claim
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "_PreviewLeaseHeartbeat":
        interval = max(0.05, _PREVIEW_CLAIM_TTL_SECONDS / 3.0)

        def _loop() -> None:
            while not self._stop.wait(interval):
                if not _renew_preview_claim(self._claim):
                    return

        self._thread = threading.Thread(
            target=_loop, name="lwa-preview-claim-heartbeat", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def _consume_claimed_preview(claim: dict[str, Any]) -> None:
    operation_id = str(claim.get("operation_id") or "")
    if claim.get("kind") == "memory":
        with _PREVIEW_LOCK:
            existing = _PREVIEW_CLAIMS.get(str(claim.get("digest") or ""))
            if isinstance(existing, dict):
                if (
                    existing.get("owner") != claim.get("owner")
                    or existing.get("operation_id") != operation_id
                ):
                    raise AgentVisibilityConfirmationError(
                        "预览确认摘要领取已失效，无法完成一次性消费",
                        code="stale_preview",
                    )
        _consume_preview_grant(str(claim.get("digest") or ""))
        return
    workspace = claim.get("workspace")
    conn = _preview_db(workspace)
    try:
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "UPDATE preview_grants SET status = 'consumed', consumed_at = ?, claim_owner = NULL "
            "WHERE digest = ? AND status = 'claimed' AND claim_owner = ? AND operation_id = ?",
            (time.time(), claim["digest"], claim["owner"], operation_id),
        )
        if cur.rowcount != 1:
            conn.execute("ROLLBACK")
            raise AgentVisibilityConfirmationError(
                "预览确认摘要领取已失效，无法完成一次性消费",
                code="stale_preview",
            )
        conn.execute("COMMIT")
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _release_preview_claim(claim: dict[str, Any]) -> None:
    """释放尚未写入的领取（仅保留给内部/测试直接调用；写入异常不得退回 issued）。"""
    operation_id = str(claim.get("operation_id") or "")
    if claim.get("kind") == "memory":
        with _PREVIEW_LOCK:
            existing = _PREVIEW_CLAIMS.get(str(claim.get("digest") or ""))
            if (
                isinstance(existing, dict)
                and existing.get("owner") == claim.get("owner")
                and existing.get("operation_id") == operation_id
            ):
                _PREVIEW_CLAIMS.pop(str(claim.get("digest") or ""), None)
        return
    workspace = claim.get("workspace")
    try:
        conn = _preview_db(workspace)
    except sqlite3.Error:
        return
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "UPDATE preview_grants SET status = 'issued', claim_owner = NULL, claimed_at = NULL, "
            "operation_id = '' WHERE digest = ? AND status = 'claimed' AND claim_owner = ? "
            "AND operation_id = ?",
            (claim["digest"], claim["owner"], operation_id),
        )
        conn.execute("COMMIT")
    except sqlite3.Error:
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
    finally:
        conn.close()


@contextlib.contextmanager
def _preview_apply_lock(workspace: Any, ws_root: str | None) -> Any:
    """跨线程/跨进程互斥整个预览领取+写入窗口，防止领取租约竞争并发双写。"""
    if not _PREVIEW_APPLY_THREAD_LOCK.acquire(blocking=False):
        raise AgentVisibilityConfirmationError(
            "另一请求正在应用预览确认，不能并发重放；请稍后查询结果或重新预览",
            code="stale_preview",
        )
    fd: int | None = None
    file_acquired = False
    try:
        root = ws_root or (str(getattr(workspace, "root", "") or "") if workspace is not None else "")
        if root:
            from local_webpage_access import file_lock

            lock_path = Path(root) / "run" / "agent-preview-apply.lock"
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            file_lock.ensure_lockable(fd)
            try:
                file_lock.try_acquire_exclusive(fd)
            except BlockingIOError:
                raise AgentVisibilityConfirmationError(
                    "另一请求正在应用预览确认，不能并发重放；请稍后查询结果或重新预览",
                    code="stale_preview",
                ) from None
            file_acquired = True
        yield
    finally:
        if fd is not None:
            if file_acquired:
                from local_webpage_access import file_lock

                file_lock.release_exclusive(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
        _PREVIEW_APPLY_THREAD_LOCK.release()



class AgentVisibilityConfirmationError(VisibilityPolicyError):
    """缺少可信本机维护者确认通道；写入被拒绝，只可转交预览。"""

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code
        self.handoff_to_maintainer = True


def agent_visibility_capabilities() -> dict[str, Any]:
    """面向 Agent/MCP 的可见范围能力描述（脱敏、只读与确认约束）。"""
    return {
        "model": "visibility-v1",
        "readSnapshot": True,
        "preview": True,
        "write": "requires_trusted_local_maintainer_confirmation",
        "remoteAgentWrite": False,
        "previewOnlyWithoutTrustedConfirmation": True,
        "previewTtlSeconds": _PREVIEW_TTL_SECONDS,
        "previewSingleUse": True,
        "handoffToMaintainerWhenNoTrustedChannel": True,
        "managementPublicOption": False,
        "applicationDefaultPublicOption": False,
        "importPublicRejected": True,
        "confirmationChannelsAccepted": ["local_trusted"],
        "confirmationChannelsRejected": [
            "remote_agent",
            "import_metadata",
            "legacy_client",
            "automation",
            "none",
        ],
        "snapshotEndpoint": "/api/agent/v1/visibility",
        "previewEndpoint": "/api/agent/v1/visibility/preview",
        "description": (
            "可见范围默认仅本机。管理面与应用默认只允许私有范围；公网发布必须显式选择 "
            "direct/loopback 并先预览再确认。无本机可信确认通道时 Agent 只能预览并转交维护者；"
            "导入元数据、旧客户端或自动任务不能替代确认。"
        ),
    }


def validate_agent_confirmation(ctx: ConfirmationContext | dict[str, Any] | None) -> dict[str, Any]:
    """校验确认通道；返回决策字典，不抛异常（供只读能力/审计使用）。"""
    if isinstance(ctx, dict):
        return _deny(
            "invalid_confirmation_context",
            "不接受调用方自报的确认字典；确认上下文必须由本机受信会话在服务端构造",
        )
    if ctx is None:
        return _deny("no_confirmation_context", "缺少确认上下文")
    if not isinstance(ctx, ConfirmationContext):
        return _deny("invalid_confirmation_context", "确认上下文类型无效")
    if ctx.channel in {"remote_agent", "import_metadata", "legacy_client", "automation"}:
        return _deny(
            "confirmation_channel_untrusted",
            f"确认通道 {ctx.channel} 不能替代本机维护者确认",
        )
    if ctx.channel != "local_trusted":
        return _deny("confirmation_channel_unavailable", "没有可信本机确认通道，只能预览并转交维护者")
    if type(ctx.trusted_local) is not bool or type(ctx.loopback) is not bool or type(ctx.token_valid) is not bool:
        return _deny("invalid_confirmation_context", "确认字段必须是严格布尔值")
    if not ctx.trusted_local or not ctx.loopback:
        return _deny("confirmation_channel_untrusted", "确认必须来自本机回环受信会话")
    if ctx.operator_kind != "maintainer":
        return _deny("operator_not_maintainer", "只有维护者可以确认可见范围变更")
    if ctx.token_valid is not True:
        return _deny("unauthorized", "本机确认需要有效管理令牌/会话")
    if not isinstance(ctx.request_source, str) or not ctx.request_source.strip():
        return _deny("missing_request_source", "确认上下文必须提供有效的本机回环来源 IP")
    if not _is_loopback_source(ctx.request_source):
        return _deny("confirmation_channel_untrusted", "确认来源必须是有效本机回环 IP")
    return {
        "allowed": True,
        "reason": "ok",
        "code": "ok",
        "handoffToMaintainer": False,
        "writeAllowed": True,
    }


def _deny(code: str, message: str) -> dict[str, Any]:
    return {
        "allowed": False,
        "reason": message,
        "code": code,
        "handoffToMaintainer": True,
        "writeAllowed": False,
    }


def _is_loopback_source(source: str) -> bool:
    """仅接受合法 IP 字面量且为回环地址；拒绝主机名、前缀伪造或缺失来源。"""
    import ipaddress

    raw = str(source or "").strip()
    if not raw:
        return False
    if raw.startswith("[") and raw.endswith("]") and ":" in raw:
        raw = raw[1:-1]
    if "%" in raw:
        return False
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    mapped = getattr(addr, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def redact_visibility_payload(payload: Any, *, workspace_root: str | None = None) -> Any:
    """递归清理密钥/第三方令牌字段并隐去工作区绝对路径（共用完整脱敏器）。"""
    from local_webpage_access.visibility_status import _redact_payload

    return _redact_payload(payload, workspace_root=workspace_root)


def redacted_visibility_snapshot(
    workspace: Any,
    config: Any,
    registry: Any,
) -> dict[str, Any]:
    """Agent/MCP 只读脱敏状态：不读取密钥，不泄露工作区绝对路径。"""
    from local_webpage_access.visibility_status import (
        build_visibility_probes,
        collect_visibility_snapshot,
    )

    probes = build_visibility_probes(workspace, config, registry, include_platform=True)
    snapshot = collect_visibility_snapshot(
        workspace,
        config,
        registry,
        runtime_loader=probes.get("runtime_loader"),
        listener_checker=probes.get("listener_checker"),
        host_ports=probes.get("host_ports"),
        host_port_checker=probes.get("host_port_checker"),
        gateway_running=probes.get("gateway_running"),
        docker_checker=probes.get("docker_checker"),
        wsl_checker=probes.get("wsl_checker"),
        auto_detect_gateway=False,
    )
    root = str(getattr(workspace, "root", "") or "")
    redacted = redact_visibility_payload(snapshot, workspace_root=root or None)
    redacted["ok"] = True
    redacted["capabilities"] = agent_visibility_capabilities()
    redacted["redaction"] = {"applied": True, "secretsIncluded": False}
    return redacted


def _gateway_for(workspace: Any, config: Any, gateway: Any) -> Any:
    if gateway is not None:
        return gateway
    from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

    return StaticVisibilityGateway(workspace, config)


def _workspace_root(workspace: Any, workspace_root: str | None) -> str | None:
    if workspace_root:
        return str(workspace_root)
    root = str(getattr(workspace, "root", "") or "")
    return root or None


def _instance_target_policy(
    registry: Any,
    instance_id: str,
    *,
    private: list[str] | None,
    lan_networks: list[str] | None,
    preserve_public: bool,
    http_share_scopes: list[str] | None = None,
) -> tuple[Any, dict[str, Any] | None]:
    """构造 set-private 目标策略：保留未提供的字段与既有公网绑定。"""
    from local_webpage_access.visibility_policy import (
        InstanceVisibilityPolicy,
        PublicGrant,
        resolve_http_share_scopes,
    )
    from local_webpage_access.visibility_store import get_instance_state, list_grants

    state = get_instance_state(registry, instance_id) or {}
    target_private = (
        list(private) if private is not None else list(state.get("private_scope") or [])
    )
    target_http_share = resolve_http_share_scopes(
        target_private,
        current=list(state.get("http_share_scopes") or []),
        requested=http_share_scopes,
        requested_provided=http_share_scopes is not None,
    )
    data: dict[str, Any] = {
        "private": target_private,
        "httpShareScopes": target_http_share,
        "public": None,
    }
    if lan_networks is not None:
        data["lanNetworks"] = list(lan_networks)
    elif state.get("lan_networks") is not None:
        data["lanNetworks"] = list(state.get("lan_networks") or [])
    public_binding: dict[str, Any] | None = None
    if preserve_public and state.get("public_mode"):
        grants = [
            grant
            for grant in list_grants(registry, instance_id=instance_id)
            if grant.get("scope") == "public"
            and grant.get("status") in ("pending", "active")
            and grant.get("instance_identity") == state.get("identity")
        ]
        if grants:
            grants.sort(
                key=lambda g: (0 if g.get("status") == "active" else 1, str(g.get("grant_id") or ""))
            )
            grant = grants[0]
            host = grant.get("listen_host")
            port = grant.get("listen_port")
            mode = grant.get("public_mode")
            family = grant.get("address_family")
            if mode and host and port:
                data["public"] = PublicGrant(
                    mode=mode,
                    protocol=grant.get("protocol") or "http",
                    addressFamily=family,
                    listenHost=host,
                    listenPort=int(port),
                )
                public_binding = {
                    "mode": mode,
                    "protocol": grant.get("protocol") or "http",
                    "address_family": family,
                    "listen_host": host,
                    "listen_port": int(port),
                }
    return InstanceVisibilityPolicy.model_validate(data), public_binding


def agent_visibility_preview(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    action: str,
    instance_id: str | None = None,
    private: list[str] | None = None,
    mode: str | None = None,
    listen_host: str | None = None,
    listen_port: int | None = None,
    address_family: str | None = None,
    enabled: bool | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    alias: str | None = None,
    expected_revision: int | None = None,
    session_source: str | None = None,
    session_kind: str | None = None,
    entry_host: str | None = None,
    gateway: Any = None,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """只读预览：与 CLI/API 共用服务层规则，不写入配置、授权或路由。"""
    from local_webpage_access.visibility_manager import (
        preview_application_default_change,
        preview_management_change,
    )
    from local_webpage_access.visibility_publish import (
        preview_outlet_change,
        preview_publish,
        preview_revoke_public,
    )
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import preview_instance_policy

    ws_root = _workspace_root(workspace, workspace_root)
    selected_instance: str | None = instance_id
    if action == "outlet":
        if not isinstance(enabled, bool):
            raise ValueError("outlet 预览需要 enabled 布尔值")
        preview = preview_outlet_change(
            workspace, registry, enabled, config=config, gateway=_gateway_for(workspace, config, gateway)
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        target, binding = _instance_target_policy(
            registry,
            instance_id,
            private=private,
            lan_networks=lan_networks,
            preserve_public=True,
            http_share_scopes=http_share_scopes,
        )
        if target.public is not None:
            grant = target.public
            preview = preview_publish(
                workspace,
                registry,
                instance_id,
                mode=grant.mode,
                listen_host=grant.listenHost or "",
                listen_port=int(grant.listenPort or 0),
                address_family=grant.addressFamily,
                private=list(target.private),
                lan_networks=target.lanNetworks,
                http_share_scopes=list(target.httpShareScopes),
                config=config,
                gateway=_gateway_for(workspace, config, gateway),
                alias=alias,
                expected_revision=expected_revision,
            )
        else:
            preview = preview_instance_policy(
                registry,
                instance_id,
                target,
                config=config,
                gateway=_gateway_for(workspace, config, gateway),
                alias=alias,
                expected_revision=expected_revision,
            )
    elif action in {"publish", "switch"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        if not mode or not listen_host or listen_port is None:
            raise ValueError("公网发布必须显式选择 mode（direct/loopback）与监听地址/端口")
        preview = preview_publish(
            workspace,
            registry,
            instance_id,
            mode=mode,
            listen_host=listen_host,
            listen_port=listen_port,
            address_family=address_family,
            private=private,
            lan_networks=lan_networks,
            http_share_scopes=http_share_scopes,
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
            alias=alias,
            expected_revision=expected_revision,
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        selected_instance = instance_id
        preview = preview_revoke_public(
            registry,
            instance_id,
            config=config,
            gateway=_gateway_for(workspace, config, gateway),
            expected_revision=expected_revision,
            alias=alias,
        )
    elif action == "defaults":
        if private is None:
            raise ValueError("defaults 预览必须显式提供 private（可为空列表）")
        preview = preview_application_default_change(
            workspace, list(private), config=config
        )
    elif action == "management":
        visibility = getattr(config, "visibility", None)
        if visibility is None:
            raise VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换"
            )
        target = {"scope": (mode or "local"), "networks": list(private or [])}
        preview = preview_management_change(
            visibility.management,
            target,
            session_source=session_source or "127.0.0.1",
            session_kind=session_kind or "local",
            entry_host=entry_host,
            local_recovery_url=f"http://127.0.0.1:{getattr(config, 'managerPort', 17800)}/",
            local_recovery_available=bool(getattr(config, "managerEnabled", True)),
            workspace=workspace,
            config=config,
        )
    else:
        raise ValueError(f"未知可见范围预览动作：{action}")
    digest = preview.get("confirmation_digest") or preview.get("confirmationDigest")
    request_digest = _request_digest_for_preview(
        action=action,
        instance_id=instance_id,
        private=private,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        enabled=enabled,
        lan_networks=lan_networks,
        http_share_scopes=http_share_scopes,
        alias=alias,
        expected_revision=expected_revision,
        session_source=session_source,
        session_kind=session_kind,
        entry_host=entry_host,
    )
    expires = _register_preview_grant(
        _preview_scope(workspace, ws_root),
        digest,
        workspace=workspace,
        action=action,
        target=_preview_target_for(action, selected_instance),
        request_digest=request_digest,
    )
    return {
        "ok": True,
        "action": action,
        "mode": "preview",
        "instanceId": selected_instance,
        "writesPerformed": False,
        "readOnly": True,
        "preview": redact_visibility_payload(preview, workspace_root=ws_root),
        "confirmationExpiresAt": expires,
        "capabilities": agent_visibility_capabilities(),
    }


def agent_visibility_apply(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    action: str,
    confirmation: ConfirmationContext | dict[str, Any] | None,
    instance_id: str | None = None,
    private: list[str] | None = None,
    mode: str | None = None,
    listen_host: str | None = None,
    listen_port: int | None = None,
    address_family: str | None = None,
    enabled: bool | None = None,
    lan_networks: list[str] | None = None,
    http_share_scopes: list[str] | None = None,
    alias: str | None = None,
    expected_revision: int | None = None,
    session_source: str | None = None,
    session_kind: str | None = None,
    entry_host: str | None = None,
    preview_digest: str | None = None,
    confirmed: bool = False,
    operation_id: str | None = None,
    gateway: Any = None,
    workspace_root: str | None = None,
) -> dict[str, Any]:
    """受信写入：必须提供本机可信维护者确认与未过期未消费的预览摘要。"""
    decision = validate_agent_confirmation(confirmation)
    if not decision["allowed"]:
        raise AgentVisibilityConfirmationError(decision["reason"], code=decision["code"])
    if confirmed is not True:
        raise AgentVisibilityConfirmationError(
            "写入可见范围变更必须显式 confirmed=true", code="missing_confirmation"
        )
    ws_root = _workspace_root(workspace, workspace_root)
    scope = _preview_scope(workspace, ws_root)
    claim_request_digest = _request_digest_for_preview(
        action=action,
        instance_id=instance_id,
        private=private,
        mode=mode,
        listen_host=listen_host,
        listen_port=listen_port,
        address_family=address_family,
        enabled=enabled,
        lan_networks=lan_networks,
        http_share_scopes=http_share_scopes,
        alias=alias,
        expected_revision=expected_revision,
        session_source=session_source,
        session_kind=session_kind,
        entry_host=entry_host,
    )
    effective_operation_id = str(operation_id or "").strip() or (
        f"agent-vis-{uuid.uuid4().hex[:12]}"
    )
    with _preview_apply_lock(workspace, ws_root):
        claim = _claim_preview_grant(
            scope,
            preview_digest,
            workspace=workspace,
            action=action,
            target=_preview_target_for(action, instance_id),
            request_digest=claim_request_digest,
            operation_id=effective_operation_id,
        )
        with _PreviewLeaseHeartbeat(claim):
            try:
                return _agent_visibility_apply_claimed(
                    workspace,
                    config,
                    registry,
                    action=action,
                    instance_id=instance_id,
                    private=private,
                    mode=mode,
                    listen_host=listen_host,
                    listen_port=listen_port,
                    address_family=address_family,
                    enabled=enabled,
                    lan_networks=lan_networks,
                    http_share_scopes=http_share_scopes,
                    alias=alias,
                    expected_revision=expected_revision,
                    session_source=session_source,
                    session_kind=session_kind,
                    entry_host=entry_host,
                    preview_digest=preview_digest,
                    operation_id=effective_operation_id,
                    gateway=gateway,
                    ws_root=ws_root,
                    claim=claim,
                )
            except BaseException:
                # B11：进入写入阶段后的异常不得退回 issued（可能已有副作用），
                # 统一消费该摘要防止重放二次写入；消费失败保留 claimed 不放开。
                with contextlib.suppress(Exception):
                    _consume_claimed_preview(claim)
                raise


def _agent_visibility_apply_claimed(
    workspace: Any,
    config: Any,
    registry: Any,
    *,
    action: str,
    instance_id: str | None,
    private: list[str] | None,
    mode: str | None,
    listen_host: str | None,
    listen_port: int | None,
    address_family: str | None,
    enabled: bool | None,
    lan_networks: list[str] | None,
    http_share_scopes: list[str] | None,
    alias: str | None,
    expected_revision: int | None,
    session_source: str | None,
    session_kind: str | None,
    entry_host: str | None,
    preview_digest: str | None,
    operation_id: str | None,
    gateway: Any,
    ws_root: str | None,
    claim: dict[str, Any],
) -> dict[str, Any]:
    from local_webpage_access.visibility_manager import (
        apply_application_default_change,
        apply_management_change,
    )
    from local_webpage_access.visibility_publish import (
        apply_outlet_change,
        apply_publish,
        revoke_public_instance,
    )
    from local_webpage_access.visibility_policy import VisibilityBlockedError
    from local_webpage_access.visibility_service import apply_policy_change

    gateway_obj = _gateway_for(workspace, config, gateway)
    if action == "outlet":
        if not isinstance(enabled, bool):
            raise ValueError("outlet 写入需要 enabled 布尔值")
        result = apply_outlet_change(
            workspace,
            registry,
            enabled,
            preview_digest=preview_digest,
            confirmed=True,
            config=config,
            gateway=gateway_obj,
            operation_id=operation_id,
            expected_revision=expected_revision,
        )
    elif action in {"set-private", "set", "private"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        target, binding = _instance_target_policy(
            registry,
            instance_id,
            private=private,
            lan_networks=lan_networks,
            preserve_public=True,
            http_share_scopes=http_share_scopes,
        )
        if target.public is not None:
            grant = target.public
            result = apply_publish(
                workspace,
                registry,
                instance_id,
                mode=grant.mode,
                listen_host=grant.listenHost or "",
                listen_port=int(grant.listenPort or 0),
                address_family=grant.addressFamily,
                private=list(target.private),
                lan_networks=target.lanNetworks,
                http_share_scopes=list(target.httpShareScopes),
                preview_digest=preview_digest,
                confirmed=True,
                gateway=gateway_obj,
                config=config,
                expected_revision=expected_revision,
                operation_id=operation_id,
                alias=alias,
            )
        else:
            result = apply_policy_change(
                registry,
                instance_id,
                target,
                gateway=gateway_obj,
                preview_digest=preview_digest,
                confirmed=True,
                operation_id=operation_id,
                config=config,
                expected_revision=expected_revision,
                alias=alias,
            )
    elif action in {"publish", "switch"}:
        if not instance_id:
            raise ValueError("缺少 instance_id")
        if not mode or not listen_host or listen_port is None:
            raise ValueError("公网发布必须显式选择 mode（direct/loopback）与监听地址/端口")
        result = apply_publish(
            workspace,
            registry,
            instance_id,
            mode=mode,
            listen_host=listen_host,
            listen_port=listen_port,
            address_family=address_family,
            private=private,
            lan_networks=lan_networks,
            http_share_scopes=http_share_scopes,
            preview_digest=preview_digest,
            confirmed=True,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
            alias=alias,
            expected_revision=expected_revision,
        )
    elif action == "revoke":
        if not instance_id:
            raise ValueError("缺少 instance_id")
        result = revoke_public_instance(
            registry,
            instance_id,
            preview_digest=preview_digest,
            confirmed=True,
            gateway=gateway_obj,
            config=config,
            operation_id=operation_id,
            expected_revision=expected_revision,
            alias=alias,
        )
    elif action == "defaults":
        if private is None:
            raise ValueError("defaults 写入必须显式提供 private（可为空列表）")
        result = apply_application_default_change(
            workspace,
            list(private),
            preview_digest=preview_digest or "",
            config=config,
            operation_id=operation_id,
            registry=registry,
            expected_revision=expected_revision,
        )
    elif action == "management":
        if getattr(config, "visibility", None) is None:
            raise VisibilityBlockedError(
                "旧工作区尚未启用可见范围新模型；请先运行 `lwa workspace visibility-migrate-preview` 预览并执行 `lwa workspace visibility-migrate-apply` 切换"
            )
        result = apply_management_change(
            workspace,
            {"scope": (mode or "local"), "networks": list(private or [])},
            preview_digest=preview_digest or "",
            confirmed=True,
            session_source=session_source or "127.0.0.1",
            session_kind=session_kind or "local",
            entry_host=entry_host,
            gateway=gateway_obj,
            operation_id=operation_id,
            registry=registry,
            expected_revision=expected_revision,
        )
    else:
        raise ValueError(f"未知可见范围写入动作：{action}")
    _consume_claimed_preview(claim)
    return redact_visibility_payload(result, workspace_root=ws_root)



__all__ = [
    "AgentVisibilityConfirmationError",
    "ConfirmationContext",
    "agent_visibility_apply",
    "agent_visibility_capabilities",
    "agent_visibility_preview",
    "redact_visibility_payload",
    "redacted_visibility_snapshot",
    "validate_agent_confirmation",
]
