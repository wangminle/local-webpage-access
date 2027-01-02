"""Agent 查询、能力映射与部署计划（AGC-W07/W08，M1）。

本模块只做只读查询与「计划」：不启动实例、不跑用户构建脚本。
能力读取 ``run/capability-manager.json`` 缓存，禁止同步全量探测。
实例内容变更的 revision CAS 见 :func:`claim_content_revision`（W09）。
"""

from __future__ import annotations

import base64
import json
import shutil
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from local_webpage_access.agent.auth import (
    AgentAuthError,
    Principal,
    validate_source_root,
)
from local_webpage_access.agent.contracts import (
    AGENT_CONTRACT_VERSION,
    PLAN_TTL_SECONDS,
    AccessUrlEntry,
    AccessUrlsResult,
    AgentErrorCode,
    ArtifactSource,
    VisibilityPreviewInput,
    CapabilitiesResult,
    DeploySource,
    GetAccessUrlsInput,
    GetLogsInput,
    GitSource,
    InstanceDetail,
    InstanceListResult,
    InstanceSummary,
    ListInstancesInput,
    LogsPage,
    OperationAction,
    OperationPhase,
    OperationStatus,
    OperationView,
    PlanDeploymentInput,
    PlanRecord,
    PlanRisks,
    ServerDirectorySource,
    canonical_json,
    request_hash,
)
from local_webpage_access.config import Config
from local_webpage_access.errors import GitSourceError, LwaError, RegistryError
from local_webpage_access.folder_source import compute_source_hash
from local_webpage_access.logging import get_logger
from local_webpage_access.models import InstanceManifest, Runtime
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.restricted_fs import RestrictedPathError

log = get_logger("agent.service")

#: M1 策略版本（与产品版本独立；apply 校验此值）
PLAN_POLICY_VERSION = "1"

#: M1 可计划的输入类型（artifact 属 M2，不出现在 capabilities.inputTypes）
M1_INPUT_TYPES = ["server_directory", "git"]

_GIT_SOURCE_DENIED = frozenset(
    {"invalid_url", "host_not_allowed", "userinfo_forbidden", "source_mismatch"}
)

#: get_logs 可定向的日志类别（= logs/<id>/ 下日志文件名 stem，BUG-695）
_LOG_CATEGORIES = frozenset({"build", "run", "gateway", "import", "scan"})


class AgentServiceError(LwaError):
    """Agent 查询/计划失败；``code`` 取契约错误码。"""


def agent_exc_message(exc: BaseException) -> str:
    """契约/操作 ``error.message``：LwaError 用裸 ``message``，避免 ``[CODE] `` 前缀。"""
    message = getattr(exc, "message", None)
    if isinstance(message, str) and message:
        return message
    return str(exc)


def _rfc3339(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def claim_content_revision(registry: Registry, instance_id: str, expected: int) -> int:
    """内容/配置变更 CAS：期望 revision 不匹配则 ``revision_conflict``。"""
    try:
        return registry.cas_increment_revision(instance_id, expected)
    except RegistryError as exc:
        if exc.code == "revision_conflict":
            raise AgentServiceError(
                "实例 revision 与期望不符",
                code=AgentErrorCode.revision_conflict.value,
                **exc.context,
            ) from exc
        raise


def _encode_cursor(instance_id: str) -> str:
    return base64.urlsafe_b64encode(instance_id.encode("utf-8")).decode("ascii")


def _decode_cursor(cursor: str) -> str:
    try:
        text = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
    except (ValueError, UnicodeError) as exc:
        raise AgentServiceError("分页 cursor 无效", code=AgentErrorCode.needs_input.value) from exc
    if not text:
        raise AgentServiceError("分页 cursor 无效", code=AgentErrorCode.needs_input.value)
    return text


def _encode_log_cursor(skip: int) -> str:
    return base64.urlsafe_b64encode(f"skip:{skip}".encode("utf-8")).decode("ascii")


def _decode_log_cursor(cursor: str) -> int:
    text = _decode_cursor(cursor)
    if not text.startswith("skip:"):
        raise AgentServiceError("分页 cursor 无效", code=AgentErrorCode.needs_input.value)
    try:
        value = int(text[len("skip:"):])
    except ValueError as exc:
        raise AgentServiceError("分页 cursor 无效", code=AgentErrorCode.needs_input.value) from exc
    if value < 0:
        raise AgentServiceError("分页 cursor 无效", code=AgentErrorCode.needs_input.value)
    return value


def _redact_log_line(line: str, workspace_root: str | None = None) -> str:
    """日志脱敏：复用共享完整脱敏器（Bearer/Basic/查询令牌/密钥/路径）。"""
    from local_webpage_access.visibility_status import _redact_text

    result = _redact_text(line, workspace_root=workspace_root)
    return result if isinstance(result, str) else str(result)


class AgentService:
    """本机 owner 的查询与计划服务（不执行 apply / 生命周期）。"""

    def __init__(
        self,
        workspace: Workspace,
        config: Config,
        registry: Registry,
        principal: Principal,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.workspace = workspace
        self.config = config
        self.registry = registry
        self.principal = principal
        self._now = now or _now_utc

    def plan_snapshot_path(self, plan_id: str) -> Path:
        return self.workspace.root / "run" / "agent-plans" / plan_id / "snapshot"

    def _require(self, *scopes: str) -> None:
        if not any(scope in self.principal.scopes for scope in scopes):
            raise AgentServiceError(
                "主体无权执行该操作",
                code=AgentErrorCode.permission_denied.value,
            )

    def get_visibility_snapshot(self, instance_id: str | None = None) -> dict[str, Any]:
        """W10.04：正式 Agent 只读脱敏可见范围快照（不写入；可分享给 MCP 客户端）。"""
        self._require("instances:read")
        from local_webpage_access.visibility_agent import redacted_visibility_snapshot

        snapshot = redacted_visibility_snapshot(
            self.workspace, self.config, self.registry
        )
        if instance_id is not None:
            instances = snapshot.get("instances")
            if isinstance(instances, dict) and instance_id not in instances:
                raise AgentServiceError(
                    f"实例 {instance_id} 不存在",
                    code="not_found",
                    instanceId=instance_id,
                )
            if isinstance(instances, dict):
                snapshot = {
                    **snapshot,
                    "instances": {instance_id: instances[instance_id]},
                }
            snapshot["instanceId"] = instance_id
        return snapshot

    def preview_visibility(
        self,
        request: VisibilityPreviewInput | dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """W10.04：正式只读预览入口；没有可信确认通道时只返回预览并转交维护者。"""
        self._require("instances:read")
        from local_webpage_access.visibility_agent import agent_visibility_preview

        data: dict[str, Any] = {}
        # httpShareScopes 写入契约：键存在与缺省必须区分（显式 null 拒绝、双键冲突拒绝）。
        share_keys = ("httpShareScopes", "http_share_scopes")
        share_values: dict[str, Any] = {}
        if isinstance(request, VisibilityPreviewInput):
            data.update(request.model_dump(exclude_none=True))
            if "httpShareScopes" in request.model_fields_set:
                share_values["httpShareScopes"] = request.httpShareScopes
        elif isinstance(request, dict):
            data.update(request)
            for key in share_keys:
                if key in request:
                    share_values[key] = request[key]
        elif request is not None:
            raise AgentServiceError(
                "可见范围预览参数无效", code=AgentErrorCode.needs_input.value
            )
        for key in share_keys:
            # 关键字参数形式（MCP 工具包装）以 None 表示“未提供”，与载荷中的显式 null 区分。
            if kwargs.get(key) is not None:
                share_values[key] = kwargs[key]
        for key in share_keys:
            data.pop(key, None)
        if share_values:
            if any(value is None for value in share_values.values()):
                raise AgentServiceError(
                    "httpShareScopes 不能为 null；关闭全部 HTTP 分享请使用空数组 []",
                    code=AgentErrorCode.needs_input.value,
                )
            distinct = {json.dumps(value, sort_keys=True, default=str) for value in share_values.values()}
            if len(distinct) > 1:
                raise AgentServiceError(
                    "httpShareScopes 与 http_share_scopes 同时提供且取值不一致",
                    code=AgentErrorCode.needs_input.value,
                )
            data["httpShareScopes"] = next(iter(share_values.values()))
        for camel, snake in (
            ("instanceId", "instance_id"),
            ("listenHost", "listen_host"),
            ("listenPort", "listen_port"),
            ("addressFamily", "address_family"),
        ):
            if snake in kwargs and kwargs[snake] is not None:
                data[snake] = kwargs[snake]
            if camel in kwargs and kwargs[camel] is not None:
                data[camel] = kwargs[camel]
        for key in (
            "action",
            "private",
            "mode",
            "enabled",
            "lanNetworks",
            "lan_networks",
            "httpShareScopes",
            "http_share_scopes",
            "alias",
            "expectedRevision",
            "expected_revision",
            "sessionSource",
            "session_source",
            "sessionKind",
            "session_kind",
            "entryHost",
            "entry_host",
        ):
            if key in kwargs and kwargs[key] is not None:
                data[key] = kwargs[key]
        action = str(data.get("action") or "")
        if not action:
            raise AgentServiceError(
                "缺少可见范围预览动作 action",
                code=AgentErrorCode.needs_input.value,
            )
        try:
            return agent_visibility_preview(
                self.workspace,
                self.config,
                self.registry,
                action=action,
                instance_id=data.get("instanceId", data.get("instance_id")),
                private=data.get("private"),
                mode=data.get("mode"),
                listen_host=data.get("listenHost", data.get("listen_host")),
                listen_port=data.get("listenPort", data.get("listen_port")),
                address_family=data.get("addressFamily", data.get("address_family")),
                enabled=data.get("enabled"),
                lan_networks=data.get("lanNetworks", data.get("lan_networks")),
                http_share_scopes=data.get(
                    "httpShareScopes", data.get("http_share_scopes")
                ),
                alias=data.get("alias"),
                expected_revision=data.get(
                    "expectedRevision", data.get("expected_revision")
                ),
                session_source=data.get("sessionSource", data.get("session_source")),
                session_kind=data.get("sessionKind", data.get("session_kind")),
                entry_host=data.get("entryHost", data.get("entry_host")),
                workspace_root=str(self.workspace.root),
            )
        except ValueError as exc:
            if getattr(exc, "code", None) == "not_found":
                raise AgentServiceError(str(exc), code="not_found") from exc
            raise AgentServiceError(
                str(exc), code=AgentErrorCode.needs_input.value
            ) from exc

    def get_capabilities(self) -> CapabilitiesResult:
        self._require("instances:read", "deploy:create", "deploy:update")
        runtime, observed_at = self._runtime_from_cache()
        from local_webpage_access.visibility_agent import agent_visibility_capabilities

        visibility = dict(agent_visibility_capabilities())
        visibility["snapshotEndpoint"] = "/api/agent/v1/visibility"
        visibility["previewEndpoint"] = "/api/agent/v1/visibility/preview"
        visibility["previewInput"] = VisibilityPreviewInput.model_json_schema()
        snapshot: dict[str, Any] | None = None
        try:
            snapshot = self.get_visibility_snapshot()
            visibility["snapshot"] = snapshot
        except Exception:  # noqa: BLE001 — 快照失败不得使只读能力查询降级为写操作或未授权
            visibility["snapshot"] = None
        return CapabilitiesResult(
            workspaceId=self.registry.get_or_create_workspace_id(),
            contractVersion=AGENT_CONTRACT_VERSION,
            inputTypes=list(M1_INPUT_TYPES),
            runtime=runtime,
            observedAt=observed_at,
            visibility=visibility,
            visibilitySnapshot=snapshot,
        )

    def list_instances(self, request: ListInstancesInput) -> InstanceListResult:
        self._require("instances:read")
        rows = sorted(self.registry.list_instances(), key=lambda row: str(row["id"]))
        after = _decode_cursor(request.cursor) if request.cursor else None
        if after is not None:
            rows = [row for row in rows if str(row["id"]) > after]
        window = rows[: request.limit]
        summaries = [self._summary_from_row(row) for row in window]
        next_cursor = None
        if len(rows) > request.limit and window:
            next_cursor = _encode_cursor(str(window[-1]["id"]))
        return InstanceListResult(instances=summaries, nextCursor=next_cursor)

    def get_instance(self, instance_id: str) -> InstanceDetail:
        self._require("instances:read")
        row = self.registry.get_instance(instance_id)
        if row is None:
            raise AgentServiceError(
                f"实例 {instance_id} 不存在",
                code=AgentErrorCode.needs_input.value,
                instanceId=instance_id,
            )
        summary = self._summary_from_row(row)
        recent = self._operation_view(
            self.registry.get_latest_agent_operation_for_instance(instance_id)
        )
        visibility_info: dict[str, Any] | None = None
        try:
            from local_webpage_access.visibility_agent import redact_visibility_payload
            from local_webpage_access.visibility_store import (
                get_instance_state,
                list_grants,
            )

            state = get_instance_state(self.registry, instance_id)
            grants = list_grants(self.registry, instance_id=instance_id) if state else []
            visibility_info = redact_visibility_payload(
                {
                    "model": "visibility-v1",
                    "readOnly": True,
                    "instanceId": instance_id,
                    "identity": state.get("identity") if state else None,
                    "state": state.get("state") if state else "unmanaged",
                    "private": list(state.get("private_scope") or []) if state else [],
                    "authorized": {
                        "private": list(state.get("private_scope") or []) if state else [],
                        "httpShareScopes": (
                            list(state.get("http_share_scopes") or []) if state else []
                        ),
                    },
                    "httpShare": self._instance_http_share(instance_id),
                    "publicMode": state.get("public_mode") if state else None,
                    "policyRevision": state.get("policy_revision") if state else None,
                    "routeVersion": state.get("route_version") if state else None,
                    "operationStage": state.get("operation_stage") if state else None,
                    "grants": [
                        {
                            "scope": g.get("scope"),
                            "status": g.get("status"),
                            "mode": g.get("public_mode"),
                            "listenHost": g.get("listen_host"),
                            "listenPort": g.get("listen_port"),
                        }
                        for g in grants
                    ],
                },
                workspace_root=str(self.workspace.root),
            )
        except Exception:  # noqa: BLE001
            visibility_info = {
                "model": "visibility-v1",
                "readOnly": True,
                "instanceId": instance_id,
                "state": "unknown",
            }
        return InstanceDetail(
            instanceId=summary.instanceId,
            name=summary.name,
            kind=summary.kind,
            runtime=summary.runtime,
            status=summary.status,
            revision=summary.revision,
            desiredState=str(row.get("desired_state") or "stopped"),
            updatedAt=str(row.get("updated_at") or _rfc3339(self._now())),
            recentOperation=recent,
            visibility=visibility_info,
        )

    def _instance_http_share(self, instance_id: str) -> dict[str, Any]:
        """与 ``GET /visibility`` 同源的实例级分享状态；核实失败只报未知。"""
        try:
            from local_webpage_access.visibility_agent import redacted_visibility_snapshot

            snapshot = redacted_visibility_snapshot(
                self.workspace, self.config, self.registry
            )
            share = ((snapshot.get("instances") or {}).get(instance_id) or {}).get(
                "httpShare"
            )
            if isinstance(share, dict):
                return share
        except Exception:  # noqa: BLE001
            pass
        return {"status": "unknown"}

    def get_access_urls(self, request: GetAccessUrlsInput) -> AccessUrlsResult:
        self._require("instances:read")
        row = self.registry.get_instance(request.instanceId)
        if row is None:
            raise AgentServiceError(
                f"实例 {request.instanceId} 不存在",
                code=AgentErrorCode.needs_input.value,
                instanceId=request.instanceId,
            )
        manifest_path = self.workspace.app_manifest_path(request.instanceId)
        if not manifest_path.is_file():
            raise AgentServiceError(
                f"实例 {request.instanceId} 缺少 manifest",
                code=AgentErrorCode.needs_input.value,
                instanceId=request.instanceId,
            )
        manifest = InstanceManifest.load(manifest_path)
        observed = (
            row.get("last_observed_at")
            or row.get("last_health_check_at")
            or row.get("updated_at")
            or _rfc3339(self._now())
        )
        urls: list[AccessUrlEntry] = []
        network = manifest.network
        host_port = network.hostPort if network is not None else None
        localhost = f"http://127.0.0.1:{host_port}/" if host_port else None
        lan = network.lanUrl if network is not None else None
        wanted = request.perspective
        # W10.04：新模型下按当前私网授权与已核实路由过滤历史 manifest 地址，
        # 并补充 tailscale / public 路由入口，避免继续推荐已撤回/未授权地址。
        visibility_state: dict[str, Any] | None = None
        try:
            from local_webpage_access.visibility_store import get_instance_state

            visibility_state = get_instance_state(self.registry, request.instanceId)
        except Exception:  # noqa: BLE001 — 旧库/无可见范围表按旧模型兼容
            visibility_state = None
        plan = None
        try:
            from local_webpage_access.visibility_routes import load_route_manifest

            plan = load_route_manifest(self.workspace)
        except Exception:  # noqa: BLE001
            plan = None
        # 新模型即使缺少身份、路由或核实记录，也不能回退到历史实例直连地址。
        legacy = self.config.visibility is None and visibility_state is None
        active = visibility_state is not None and visibility_state.get("state") == "active"
        private_scopes = list(visibility_state.get("private_scope") or []) if active else []
        lan_authorized = legacy or "lan" in private_scopes
        verified_routes = []
        effective_verified = False
        if active and plan is not None:
            from local_webpage_access.visibility_apply import read_apply_state

            try:
                apply_state = read_apply_state(self.workspace) or {}
                effective_verified = (
                    plan.workspace_id == visibility_state["workspace_id"]
                    and apply_state.get("status") == "verified"
                    and apply_state.get("applied_digest") == plan.digest()
                    and not apply_state.get("block_reuse")
                )
            except (OSError, ValueError, TypeError, KeyError):
                effective_verified = False
            if effective_verified:
                verified_routes = [
                    route for route in plan.routes
                    if route.instance_id == request.instanceId
                    and route.instance_identity == visibility_state["identity"]
                    and route.workspace_id == plan.workspace_id
                    and route.route_version == visibility_state["route_version"]
                    and route.policy_revision == visibility_state["policy_revision"]
                ]
        from local_webpage_access.config import tls_enabled

        secure_primary = not legacy and tls_enabled(self.config)
        if secure_primary:
            # 内部 HTTPS 下私网 HTTP 路由即分享入口，只返回仍授权分享的范围。
            share_scopes = set(
                (visibility_state.get("http_share_scopes") or []) if active else []
            )
            verified_routes = [
                route for route in verified_routes
                if not (
                    route.scope == "private"
                    and route.protocol == "http"
                    and route.access_mode not in share_scopes
                )
            ]
        # 清单按端口排序；候选地址须 HTTPS 主入口在前、明文分享在后。
        verified_routes = sorted(
            verified_routes,
            key=lambda route: 0 if str(route.protocol).lower() == "https" else 1,
        )
        lan_listener_verified = lan_authorized and any(
            route.scope == "private" and route.access_mode == "lan"
            and (not secure_primary or route.protocol == "https")
            for route in verified_routes
        )
        if localhost and wanted in (None, "localhost"):
            urls.append(
                AccessUrlEntry(
                    url=localhost,
                    audience="localhost",
                    serverProbe="unknown",
                    clientReachability="unknown",
                    observedAt=str(observed),
                    routeScope="private",
                    accessMode="local",
                    protocol="http",
                    listenHost="127.0.0.1",
                    listenPort=int(host_port) if host_port else None,
                    effective=None,
                )
            )
        if legacy and lan and wanted in (None, "lan"):
            urls.append(
                AccessUrlEntry(
                    url=lan,
                    audience="lan",
                    serverProbe="unknown",
                    clientReachability="unknown",
                    observedAt=str(observed),
                )
            )
        # 新模型路由入口（private lan/tailscale + 已授权 public）
        route_summaries: list[dict[str, Any]] = []
        seen_urls = {entry.url for entry in urls}
        active_public: dict[str, Any] | None = None
        if active and visibility_state.get("public_mode"):
            from local_webpage_access.visibility_store import list_grants

            active_public = next(
                (grant for grant in list_grants(self.registry, instance_id=request.instanceId)
                 if grant.get("scope") == "public"
                 and grant.get("status") == "active"
                 and grant.get("instance_identity") == visibility_state["identity"]
                 and grant.get("public_mode") == visibility_state["public_mode"]),
                None,
            )
        for route in verified_routes:
            scope = str(getattr(route, "scope", "") or "")
            mode = str(getattr(route, "access_mode", "") or "")
            if scope == "private":
                if mode not in set(private_scopes or []):
                    continue
                audience = mode if mode in ("lan", "tailscale") else None
            elif scope == "public":
                if active_public is None or not (self.config.visibility and self.config.visibility.outlet.enabled):
                    continue
                if (
                    mode != active_public.get("public_mode")
                    or getattr(route, "listen_host", None) != (active_public.get("listen_host") or "")
                    or int(getattr(route, "listen_port", 0) or 0)
                    != int(active_public.get("listen_port") or 0)
                ):
                    continue
                audience = "public"
            else:
                continue
            if audience is None or wanted not in (None, audience):
                continue
            host = str(getattr(route, "listen_host", "") or "").strip("[]")
            port = getattr(route, "listen_port", None)
            if not host or not port:
                continue
            protocol = str(getattr(route, "protocol", "http") or "http").lower()
            scheme = "https" if protocol == "https" else "http"
            host_text = f"[{host}]" if ":" in host else host
            aliases = [str(a) for a in (getattr(route, "aliases", ()) or ()) if a]
            suffix = f"/{aliases[0]}/" if aliases else "/"
            url = f"{scheme}://{host_text}:{port}{suffix}"
            summary = {
                "scope": scope,
                "accessMode": mode,
                "protocol": protocol,
                "addressFamily": getattr(route, "address_family", None),
                "listenHost": host,
                "listenPort": int(port),
                "aliases": aliases,
            }
            route_summaries.append(summary)
            if url in seen_urls:
                continue
            seen_urls.add(url)
            note = ""
            if scope == "public" and mode == "loopback":
                note = "仅回环回源地址，供运维代理/隧道使用；不是互联网链接"
            elif aliases:
                note = f"仅别名路径 /{aliases[0]}/ 可用，根路径 / 返回 404"
            urls.append(
                AccessUrlEntry(
                    url=url,
                    audience=audience,  # type: ignore[arg-type]
                    serverProbe="unknown",
                    clientReachability="unknown",
                    observedAt=str(observed),
                    routeScope="public" if scope == "public" else "private",  # type: ignore[arg-type]
                    accessMode=mode,
                    protocol=protocol,
                    addressFamily=getattr(route, "address_family", None),
                    listenHost=host,
                    listenPort=int(port),
                    effective=effective_verified,
                    note=note or None,
                )
            )
        visibility_meta = {
            "model": "legacy" if legacy else "visibility-v1",
            "readOnly": True,
            "private": private_scopes,
            "publicAuthorized": active_public is not None,
            "publicMode": active_public.get("public_mode") if active_public else None,
            "lanAuthorized": lan_authorized,
            "lanListenerVerified": lan_listener_verified,
            "filteredHistoricalLanUrl": bool(lan and not legacy and lan not in seen_urls),
            "routes": route_summaries,
            "effectiveVerified": effective_verified,
            "requestedPerspective": wanted,
        }
        return AccessUrlsResult(
            instanceId=request.instanceId, urls=urls, visibility=visibility_meta
        )

    def get_logs(self, request: GetLogsInput) -> LogsPage:
        """分页读取实例日志（``logs:read``；向更早方向翻页，cursor 不透明）。

        内容经脱敏（管理 token / Bearer 头值）；单次响应行数受 ``limit`` 限制，
        更早内容用 ``nextCursor`` 继续拉取。
        """
        from local_webpage_access.logs import list_logs, tail_text_file

        self._require("logs:read")
        instance_id = request.instanceId
        if not instance_id:
            assert request.operationId is not None
            op = self.registry.get_agent_operation(request.operationId)
            if op is None or op["principal_id"] != self.principal.principal_id:
                raise AgentServiceError(
                    f"操作 {request.operationId} 不存在",
                    code=AgentErrorCode.needs_input.value,
                    operationId=request.operationId,
                )
            instance_id = op.get("target_instance_id")
            if not instance_id:
                raise AgentServiceError(
                    f"操作 {request.operationId} 尚未关联实例",
                    code=AgentErrorCode.needs_input.value,
                    operationId=request.operationId,
                )
        if self.registry.get_instance(str(instance_id)) is None:
            raise AgentServiceError(
                f"实例 {instance_id} 不存在",
                code=AgentErrorCode.needs_input.value,
                instanceId=str(instance_id),
            )
        skip = _decode_log_cursor(request.cursor) if request.cursor else 0
        infos = [info for info in list_logs(self.workspace, str(instance_id)) if info.size > 0]
        if not infos:
            return LogsPage(lines=[], nextCursor=None, truncated=False)
        category = (request.category or "").strip() or None
        if category is not None:
            # BUG-695：按类别定向读取，不再被 mtime 更新的其它日志挡住
            # （构建日志比运行日志旧时 Agent 也能读到）。
            if category not in _LOG_CATEGORIES:
                raise AgentServiceError(
                    f"未知日志类别 {category!r}（可选：{'/'.join(sorted(_LOG_CATEGORIES))}）",
                    code=AgentErrorCode.needs_input.value,
                    instanceId=str(instance_id),
                )
            chosen = next(
                (info for info in infos if info.category == category), None
            )
            if chosen is None:
                return LogsPage(lines=[], nextCursor=None, truncated=False)
        else:
            chosen = max(infos, key=lambda info: info.mtime)
        raw = tail_text_file(chosen.path, skip + request.limit + 1)
        lines = raw.splitlines() if raw else []
        has_more = len(lines) > skip + request.limit
        window = lines[: len(lines) - skip] if skip else lines
        root_text = str(self.workspace.root) if self.workspace is not None else None
        page = [
            _redact_log_line(line, workspace_root=root_text)
            for line in window[-request.limit :]
        ]
        next_cursor = _encode_log_cursor(skip + request.limit) if has_more else None
        return LogsPage(lines=page, nextCursor=next_cursor, truncated=has_more)

    def plan_deployment(self, request: PlanDeploymentInput) -> PlanRecord:
        if request.intent == "create":
            self._require("deploy:create")
        else:
            self._require("deploy:update")
        target_instance_created_at: str | None = None
        if request.intent == "update":
            assert request.targetInstanceId is not None
            assert request.expectedRevision is not None
            current = self.registry.get_revision(request.targetInstanceId)
            if current is None:
                raise AgentServiceError(
                    f"目标实例 {request.targetInstanceId} 不存在",
                    code=AgentErrorCode.needs_input.value,
                    instanceId=request.targetInstanceId,
                )
            if current != request.expectedRevision:
                raise AgentServiceError(
                    "实例 revision 与计划不符",
                    code=AgentErrorCode.revision_conflict.value,
                    instanceId=request.targetInstanceId,
                    expected=request.expectedRevision,
                    actual=current,
                )
            # B09/M6：实例创建身份统一以 manifest.createdAt 为真源，缺失即拒绝，
            # 不得回退 DB created_at 或在为空时放行。
            target_instance_created_at = self._manifest_created_at(
                request.targetInstanceId
            )
            if not target_instance_created_at:
                raise AgentServiceError(
                    f"目标实例 {request.targetInstanceId} 缺少创建身份，无法生成更新计划",
                    code=AgentErrorCode.revision_conflict.value,
                    instanceId=request.targetInstanceId,
                )
            # BUG-690：git 源实例禁用 Agent zip 内容通道更新（update_zip 对
            # sourceKind=git 硬拒），在计划期就说清而不是受理后执行失败。
            manifest_path = self.workspace.app_manifest_path(request.targetInstanceId)
            if manifest_path.is_file():
                from local_webpage_access.models import InstanceManifest

                existing = InstanceManifest.load(manifest_path)
                if getattr(existing, "sourceKind", "zip") == "git":
                    raise AgentServiceError(
                        f"实例 {request.targetInstanceId} 是 GitHub 源实例"
                        "（sourceKind='git'），Agent 通道暂不支持其更新；"
                        f"请用 `lwa import --from-git --update {request.targetInstanceId}`"
                        " 或管理页 update-from-git 流程",
                        code=AgentErrorCode.needs_input.value,
                        instanceId=request.targetInstanceId,
                    )

        plan_id = f"plan_{uuid.uuid4().hex}"
        snapshot = self.plan_snapshot_path(plan_id)
        digest, stored_source = self._snapshot_source(request.source, snapshot)
        required, gaps = self._capability_requirements(snapshot)
        risks = PlanRisks(
            keepData=True if request.intent == "update" else None,
            resourceProfile=request.options.resourceProfile,
            entryChange=False,
            possibleDowntime=request.intent == "update",
            capabilityGaps=gaps,
        )
        created = self._now()
        expires = created + timedelta(seconds=PLAN_TTL_SECONDS)
        workspace_id = self.registry.get_or_create_workspace_id()
        hash_payload = {
            "source": stored_source.model_dump(mode="json"),
            "intent": request.intent,
            "targetInstanceId": request.targetInstanceId,
            "expectedRevision": request.expectedRevision,
            "displayName": request.displayName,
            "options": request.options.model_dump(mode="json"),
            "policyVersion": PLAN_POLICY_VERSION,
        }
        record = PlanRecord(
            planId=plan_id,
            principalId=self.principal.principal_id,
            workspaceId=workspace_id,
            intent=request.intent,
            source=stored_source,
            sourceDigest=digest,
            targetInstanceId=request.targetInstanceId,
            expectedRevision=request.expectedRevision,
            targetInstanceCreatedAt=target_instance_created_at,
            displayName=request.displayName,
            options=request.options,
            policyVersion=PLAN_POLICY_VERSION,
            requestHash=request_hash(hash_payload),
            createdAt=_rfc3339(created),
            expiresAt=_rfc3339(expires),
            risks=risks,
            requiredCapabilities=required,
        )
        self.registry.insert_agent_plan(
            {
                "plan_id": record.planId,
                "principal_id": record.principalId,
                "workspace_id": record.workspaceId,
                "intent": record.intent,
                "source_json": canonical_json(record.source.model_dump(mode="json")),
                "source_digest": record.sourceDigest,
                "target_instance_id": record.targetInstanceId,
                "expected_revision": record.expectedRevision,
                "display_name": record.displayName,
                "options_json": canonical_json(
                    {
                        **record.options.model_dump(mode="json"),
                        "_targetInstanceCreatedAt": record.targetInstanceCreatedAt,
                    }
                ),
                "policy_version": record.policyVersion,
                "request_hash": record.requestHash,
                "created_at": record.createdAt,
                "expires_at": record.expiresAt,
                "risks_json": canonical_json(record.risks.model_dump(mode="json")),
                "required_capabilities_json": canonical_json(record.requiredCapabilities),
            }
        )
        log.info("已生成部署计划 %s（intent=%s，ttl=%ss）", plan_id, request.intent, PLAN_TTL_SECONDS)
        return record

    def load_plan(self, plan_id: str) -> PlanRecord:
        """读回持久化计划并复原为契约模型（apply 预检入口）。

        不存在抛 ``needs_input``；JSON 列损坏同样视为不可用（不泄露内部异常）。
        """
        row = self.registry.get_agent_plan(plan_id)
        if row is None:
            raise AgentServiceError(
                f"计划 {plan_id} 不存在或已过期清理",
                code=AgentErrorCode.needs_input.value,
                planId=plan_id,
            )
        try:
            options_payload = json.loads(row["options_json"] or "{}")
            if not isinstance(options_payload, dict):
                options_payload = {}
            target_created_at = options_payload.pop("_targetInstanceCreatedAt", None)
            return PlanRecord(
                planId=str(row["plan_id"]),
                principalId=str(row["principal_id"]),
                workspaceId=str(row["workspace_id"]),
                intent=row["intent"],
                source=json.loads(row["source_json"]),
                sourceDigest=str(row["source_digest"]),
                targetInstanceId=row.get("target_instance_id"),
                expectedRevision=row.get("expected_revision"),
                targetInstanceCreatedAt=(
                    str(target_created_at) if target_created_at else None
                ),
                displayName=row.get("display_name"),
                options=options_payload,
                policyVersion=str(row["policy_version"]),
                requestHash=str(row["request_hash"]),
                createdAt=str(row["created_at"]),
                expiresAt=str(row["expires_at"]),
                risks=json.loads(row.get("risks_json") or "{}"),
                requiredCapabilities=json.loads(row.get("required_capabilities_json") or "[]"),
            )
        except (KeyError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise AgentServiceError(
                f"计划 {plan_id} 数据不可用，请重新计划",
                code=AgentErrorCode.needs_input.value,
                planId=plan_id,
            ) from exc

    def _manifest_created_at(self, instance_id: str) -> str | None:
        try:
            from local_webpage_access.models import InstanceManifest

            path = self.workspace.app_manifest_path(instance_id)
            if path.is_file():
                raw = str(InstanceManifest.load(path).createdAt or "").strip()
                return raw or None
        except Exception:  # noqa: BLE001
            return None
        return None

    def current_instance_identity(self, instance_id: str) -> str | None:
        """返回实例创建身份（统一来自 manifest.createdAt，用于识别删除后重建）。"""
        return self._manifest_created_at(instance_id)

    def assert_plan_target_identity(self, plan: PlanRecord) -> None:
        """M6：目标实例被删除重建（创建身份变化）时拒绝旧计划；身份缺失 fail-closed。"""
        if plan.intent != "update":
            return
        if not plan.targetInstanceId:
            raise AgentServiceError(
                "更新计划缺少目标实例",
                code=AgentErrorCode.needs_input.value,
                planId=plan.planId,
            )
        expected_created = str(getattr(plan, "targetInstanceCreatedAt", "") or "").strip()
        if not expected_created:
            raise AgentServiceError(
                "更新计划缺少目标实例创建身份，拒绝应用",
                code=AgentErrorCode.revision_conflict.value,
                instanceId=plan.targetInstanceId,
                planId=plan.planId,
            )
        current_created = self.current_instance_identity(plan.targetInstanceId)
        if not current_created or str(current_created) != expected_created:
            raise AgentServiceError(
                "目标实例身份已变化（实例可能已被删除并重建），旧计划不能继续应用",
                code=AgentErrorCode.revision_conflict.value,
                instanceId=plan.targetInstanceId,
                planId=plan.planId,
            )

    def assert_plan_source_authorized(self, plan: PlanRecord) -> None:
        """M6 / D1：执行前重验目录源授权根；撤权后阻止尚未执行的旧快照部署。"""
        from local_webpage_access.agent.auth import AgentAuthError, validate_source_root
        from local_webpage_access.agent.contracts import GitSource, ServerDirectorySource

        if isinstance(plan.source, GitSource):
            # M6：Git 源同样在执行前重验主机允许名单/URL 规范（撤权或篡改后拒绝）。
            from local_webpage_access import git_source

            try:
                git_source.parse_github_url(plan.source.url)
            except GitSourceError as exc:
                raise AgentServiceError(
                    exc.message,
                    code=AgentErrorCode.source_not_allowed.value,
                    planId=plan.planId,
                ) from exc
            return
        if not isinstance(plan.source, ServerDirectorySource):
            return
        try:
            validate_source_root(plan.source.path, self.config.agent.allowedSourceRoots)
        except AgentAuthError as exc:
            raise AgentServiceError(
                exc.message,
                code=AgentErrorCode.source_not_allowed.value,
                planId=plan.planId,
            ) from exc

    def assert_plan_fresh(self, plan: PlanRecord) -> None:
        """W08/W10：过期计划必须重新 plan，不得继续 apply。"""
        expires = datetime.fromisoformat(plan.expiresAt.replace("Z", "+00:00"))
        if self._now() >= expires:
            raise AgentServiceError(
                "部署计划已过期，请重新计划",
                code=AgentErrorCode.needs_input.value,
                planId=plan.planId,
            )

    def _runtime_from_cache(self) -> tuple[dict[str, Any], str]:
        """只读能力缓存，不调用 collect_capability_report。"""
        path = self.workspace.root / "run" / "capability-manager.json"
        fallback_at = _rfc3339(self._now())
        unknown: dict[str, Any] = {"overall": "unknown", "capabilities": {}}
        if not path.is_file():
            return unknown, fallback_at
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return unknown, fallback_at
        if not isinstance(data, dict):
            return unknown, fallback_at
        runtime = {
            "overall": data.get("overall", "unknown"),
            "profile": data.get("profile"),
            "capabilities": data.get("capabilities") or {},
            "action": data.get("action"),
        }
        observed = data.get("checkedAt") or fallback_at
        return runtime, str(observed)

    def _copy_snapshot_tree(self, source_root: Path, dest: Path) -> None:
        """受限复制快照（H2）：复用 H1 的逐项无链接读取，拒绝越界链接与特殊文件。"""
        from local_webpage_access.restricted_fs import copy_tree_restricted

        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() or dest.is_symlink():
            shutil.rmtree(dest, ignore_errors=True)
        copy_tree_restricted(
            source_root,
            dest,
            ignore_names=(".git", ".hg", ".svn"),
        )

    def _snapshot_source(self, source: DeploySource, dest: Path) -> tuple[str, DeploySource]:
        if isinstance(source, ArtifactSource):
            raise AgentServiceError(
                "M1 不支持 artifact 源；请使用 server_directory 或 git",
                code=AgentErrorCode.source_not_allowed.value,
            )
        if isinstance(source, ServerDirectorySource):
            try:
                real = validate_source_root(source.path, self.config.agent.allowedSourceRoots)
            except AgentAuthError as exc:
                raise AgentServiceError(
                    exc.message,
                    code=exc.code,
                    **exc.context,
                ) from exc
            if not real.is_dir():
                raise AgentServiceError(
                    f"server_directory 不是可读目录: {source.path}",
                    code=AgentErrorCode.source_not_allowed.value,
                )
            try:
                self._copy_snapshot_tree(real, dest)
            except (OSError, RestrictedPathError) as exc:
                shutil.rmtree(dest.parent, ignore_errors=True)
                raise AgentServiceError(
                    f"server_directory 快照被拒绝（含符号链接或越界/特殊文件）：{exc}",
                    code=AgentErrorCode.source_not_allowed.value,
                ) from exc
            return compute_source_hash(dest), source
        return self._snapshot_git(source, dest)

    def _snapshot_git(self, source: GitSource, dest: Path) -> tuple[str, GitSource]:
        from local_webpage_access import git_source

        try:
            target = git_source.parse_github_url(source.url)
            clone_timeout = git_source.resolve_clone_timeout(
                getattr(getattr(self, "config", None), "gitCloneTimeout", None)
            )
            with git_source.stage_git_clone(
                target, ref=source.ref, timeout=clone_timeout
            ) as cloned:
                tree = cloned.directory
                if source.subdir:
                    # 根与子路径都 resolve 后再比包含：macOS tempfile 位于 /var
                    #（→/private/var 符号链接），未 resolve 的根会误杀合法 subdir（BUG-674）。
                    root = cloned.directory.resolve()
                    tree = (root / source.subdir).resolve()
                    if not tree.is_relative_to(root):
                        raise AgentServiceError(
                            "git subdir 越出仓库根",
                            code=AgentErrorCode.source_not_allowed.value,
                        )
                    if not tree.is_dir():
                        raise AgentServiceError(
                            f"git subdir 不存在: {source.subdir}",
                            code=AgentErrorCode.source_not_allowed.value,
                        )
                try:
                    self._copy_snapshot_tree(tree, dest)
                except (OSError, RestrictedPathError) as exc:
                    shutil.rmtree(dest.parent, ignore_errors=True)
                    raise AgentServiceError(
                        f"git 源快照被拒绝（含符号链接或越界/特殊文件）：{exc}",
                        code=AgentErrorCode.source_not_allowed.value,
                    ) from exc
                digest = f"{cloned.commit}:{compute_source_hash(dest)}"
                stored = GitSource(
                    type="git",
                    url=target.url,
                    ref=cloned.ref,
                    subdir=source.subdir,
                    # BUG-690：apply 时据此写回 git 源身份（§17.2.1 全字段）
                    commit=cloned.commit,
                    refKind=cloned.ref_kind,
                )
        except AgentServiceError:
            raise
        except GitSourceError as exc:
            kind = str(exc.context.get("kind") or "")
            code = (
                AgentErrorCode.source_not_allowed.value
                if kind in _GIT_SOURCE_DENIED
                else AgentErrorCode.capability_unavailable.value
            )
            raise AgentServiceError(exc.message, code=code, **exc.context) from exc
        return digest, stored

    def capability_gaps_now(self, required: list[str]) -> list[str]:
        """按**当前**能力缓存复验所需能力（设计 §6.2 apply 再次验证 / §6.4）。

        计划期算出的 ``capabilityGaps`` 只反映当时状态；apply 受理与 worker
        执行前都要以当下缓存复核，缺口返回错误码 ``capability_unavailable``，
        不让计划进入导入等副作用后才失败（CHK-349/350）。
        """
        if not required:
            return []
        runtime, _observed = self._runtime_from_cache()
        raw_caps = runtime.get("capabilities")
        caps: dict[str, Any] = raw_caps if isinstance(raw_caps, dict) else {}
        gaps: list[str] = []
        if "docker" in required:
            docker_state = caps.get("dockerEngine") or caps.get("dockerAccess")
            if docker_state != "ready":
                gaps.append("docker")
        return gaps

    def _capability_requirements(self, snapshot: Path) -> tuple[list[str], list[str]]:
        from local_webpage_access.scanner import Scanner

        detection = Scanner().detect(snapshot)
        required: list[str] = []
        if detection.runtime == Runtime.DOCKER_COMPOSE:
            required.append("docker")
        return required, self.capability_gaps_now(required)

    @staticmethod
    def _summary_from_row(row: dict[str, Any]) -> InstanceSummary:
        revision = row.get("revision")
        return InstanceSummary(
            instanceId=str(row["id"]),
            name=str(row.get("name") or row["id"]),
            kind=str(row.get("kind") or "unknown"),
            runtime=str(row.get("runtime") or "unknown"),
            status=str(row.get("status") or "pending"),
            revision=1 if revision is None else int(revision),
        )

    @staticmethod
    def _operation_view(row: dict[str, Any] | None) -> OperationView | None:
        if not row:
            return None
        error = None
        raw_error = row.get("error")
        if isinstance(raw_error, dict):
            from local_webpage_access.agent.contracts import AgentError

            error = AgentError.model_validate(raw_error)
        raw_phase = row.get("phase")
        phase = OperationPhase(raw_phase) if raw_phase else None
        return OperationView(
            operationId=str(row["operation_id"]),
            action=OperationAction(row["action"]),
            status=OperationStatus(row["status"]),
            phase=phase,
            instanceId=row.get("target_instance_id"),
            result=row.get("result") if isinstance(row.get("result"), dict) else None,
            error=error,
            createdAt=str(row["created_at"]),
            updatedAt=str(row["updated_at"]),
        )


def _ignore_vcs(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in {".git", ".hg", ".svn"}}
