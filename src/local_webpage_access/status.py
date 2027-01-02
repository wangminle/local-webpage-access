"""实例状态汇总与同步（WBS-18.04 / 18.08 / 18.09 / 18.10）。

* :func:`instance_status` —— 单实例状态快照（合并 manifest + registry + 观测态），
  供 ``lwa status <id>`` 与管理页使用（WBS-18.04）；
* :func:`all_statuses` —— 全部实例状态快照；
* :func:`sync_status` —— 对单个或全部实例做观测回写（WBS-18.08），
  状态变化写入 events（WBS-18.10）。

状态流转（WBS-18.09）由各阶段动作驱动：

::

    pending → building → running ⇄ stopped
                    ↘ failed ↗
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from local_webpage_access.config import Config
from local_webpage_access.models import Status
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry

from local_webpage_access.logging import get_logger, now_iso  # 评审-组7：原 "lwa.status" 不在命名空间，告警不落日志文件

log = get_logger("status")

# 孤儿 building 回收阈值（BUG-048）：构建进程崩溃后实例可能永久卡在 building。
# build_queue 默认 wait_timeout=1800s，Docker build 本身可能更长，故阈值取
# 3600s（1 小时）以明显大于真实最长构建，避免误杀正常进行中的构建。
_STALE_BUILDING_SECONDS = 3600.0
# 无 builds 行的 building（host_static 等）不会真的跑长构建；关机打断后
# 若仍等 3600s 才回收，UI 会长时间假绿「构建中」。缩短兜底窗口（BUG-166）。
_STALE_BUILDING_NO_BUILD_SECONDS = 120.0
_BUILD_TIMEOUT_GRACE_SECONDS = 300.0
_BUILD_TASK_TERMINAL_STATUSES = frozenset(
    {"success", "failed", "cancelled", "cancel_failed"}
)
# M21：读库失败与「找不到任务」明确区分（模块级哨兵便于测试/内部控制流）。
_BUILD_TASK_READ_ERROR = object()


def _effective_build_seconds(config: Config | None) -> float:
    """在经典阈值与配置的合法最长构建期限（含少量收尾宽限）之间取大值。"""
    threshold = float(_STALE_BUILDING_SECONDS)
    if config is not None:
        with contextlib.suppress(TypeError, ValueError):
            timeout = float(getattr(config, "buildTimeout", 0) or 0)
            if timeout > 0:
                threshold = max(threshold, timeout + _BUILD_TIMEOUT_GRACE_SECONDS)
    return threshold


def _pid_alive_with_identity(pid: Any, expected_identity: Any = None) -> bool:
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False
    from local_webpage_access.build_queue import _pid_alive

    try:
        if not _pid_alive(pid_int):
            return False
    except Exception:  # noqa: BLE001
        return False
    expected = str(expected_identity or "").strip()
    if expected:
        with contextlib.suppress(Exception):
            from local_webpage_access.build_process import _proc_identity

            actual = str(_proc_identity(pid_int) or "").strip()
            if actual and actual != expected and not actual.startswith(expected):
                return False
    return True


def _iso_epoch(value: Any) -> float | None:
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.timestamp()


def _operation_blocks_build_evidence(
    registry: Registry,
    instance_id: str,
    task_row: dict[str, Any] | None = None,
) -> bool:
    """M21：只有能确认属于当前候选代次的终态 lastOperation 才否定构建证据。

    历史终态（例如上一代 build_queue 已完成、或旧 restart 失败记录）不得短路
    新任务/槽位/实例锁证据；读库失败时不据此否定（交由调用方保守视为活跃）。
    """
    try:
        row = registry.get_instance(instance_id) or {}
    except Exception:  # noqa: BLE001 — 读库失败不得误判为非活跃
        return False
    op = _parse_last_operation(row.get("last_operation_json"))
    if not (op and op.get("finishedAt")):
        return False
    if task_row is None:
        task_row = _read_build_task_readonly(registry, instance_id)
    if task_row is _BUILD_TASK_READ_ERROR:
        return False
    if not isinstance(task_row, dict) or not task_row:
        # 无持久化任务行时，旧终态操作不能否定仍存活的槽位/实例锁证据。
        return False
    row_token = str(task_row.get("build_token") or "")
    row_status = str(task_row.get("status") or "")
    source = str(op.get("source") or "")
    build_id = str(op.get("buildId") or "")
    if build_id and row_token and build_id != row_token:
        # lastOperation 属于其它构建代次（历史成功/失败记录），不得否定新任务。
        return False
    if source == "build_queue" and build_id and row_token and build_id == row_token:
        # 同一 build_token 已由 lastOperation 收口为终态，残留任务行属于旧代次。
        return row_status not in _BUILD_TASK_TERMINAL_STATUSES or bool(
            op.get("finishedAt")
        )
    # 无 buildId 的主机内层操作接管（如 host_static takeover）仅在它晚于当前
    # 任务行更新时间时才可判定任务行滞留；更早的终态历史记录不得短路新构建。
    finished_epoch = _iso_epoch(op.get("finishedAt"))
    updated_at = task_row.get("updated_at")
    if finished_epoch is not None:
        try:
            updated_epoch = float(updated_at)
        except (TypeError, ValueError):
            updated_epoch = None
        if updated_epoch is not None and finished_epoch + 0.5 < updated_epoch:
            return False
        if updated_epoch is not None:
            return True
    return False


def _build_evidence_active(
    workspace: Workspace | None,
    registry: Registry,
    instance_id: str,
    *,
    task_row: dict[str, Any] | None = None,
) -> bool:
    """是否存在仍存活且代次匹配的构建证据；读库失败时保守视为活跃。"""
    if task_row is None:
        task_row = _read_build_task_readonly(registry, instance_id)
    if task_row is _BUILD_TASK_READ_ERROR:
        return True
    try:
        if _operation_blocks_build_evidence(registry, instance_id, task_row=task_row):
            return False
    except Exception:  # noqa: BLE001 — 读库失败保守视为活跃
        return True
    if isinstance(task_row, dict) and task_row:
        row_status = str(task_row.get("status") or "")
        if row_status in ("queued", "building", "cancelling"):
            row_op = _parse_last_operation(
                (registry.get_instance(instance_id) or {}).get("last_operation_json")
            )
            token = str(task_row.get("build_token") or "")
            generation_mismatch = bool(
                row_op
                and row_op.get("source") == "build_queue"
                and row_op.get("buildId")
                and str(row_op.get("buildId")) != token
            )
            if not generation_mismatch and (
                _pid_alive_with_identity(
                    task_row.get("worker_pid"), task_row.get("worker_identity")
                )
                or _pid_alive_with_identity(
                    task_row.get("owner_pid"), task_row.get("owner_identity")
                )
            ):
                return True
    slot_state = _has_active_build_slot_readonly(registry, instance_id)
    if slot_state is True or slot_state is None:
        return True
    if workspace is not None and _is_instance_lock_held(workspace, instance_id):
        return True
    return False


def has_active_build(
    registry: Registry,
    instance_id: str,
    *,
    workspace: Workspace | None = None,
    config: Config | None = None,
) -> bool:
    """是否存在未超时的活跃构建（builds 行 + 队列任务/槽位/实例锁证据）。"""
    threshold = _effective_build_seconds(config)
    task_row = _read_build_task_readonly(registry, instance_id)
    active_evidence = _build_evidence_active(
        workspace, registry, instance_id, task_row=task_row
    )
    builds = registry.list_builds(instance_id, limit=1)
    if not builds:
        if active_evidence:
            row = registry.get_instance(instance_id) or {}
            stamp = row.get("updated_at")
            if not stamp or _age_seconds(str(stamp)) <= threshold:
                return True
        return False
    latest = builds[0]
    if latest.get("status") != "running":
        return bool(active_evidence)
    started_at = latest.get("started_at")
    if not started_at:
        return True
    age = _age_seconds(str(started_at))
    if age <= float(_STALE_BUILDING_SECONDS):
        return True
    # 超过经典阈值时，只有在合法期限（含宽限）内且有存活任务/槽位/锁证据才视为活跃。
    return bool(active_evidence and age <= threshold)


@dataclass
class InstanceStatus:
    """实例状态快照。"""

    id: str
    name: str
    kind: str
    runtime: str
    serving_mode: str
    resource_profile: str
    status: str
    desired_state: str
    stack: list[str] = field(default_factory=list)
    database: str | None = None
    host_port: int | None = None
    internal_port: int | None = None
    # W08-B05.2：新模型后端主机端口核验状态；明确 missing 时不输出可点击本机链接。
    backend_port_status: str | None = None
    lan_url: str | None = None
    # IMP-006：路径别名（routeMode=name 时从 manifest.network 读取）
    route_host: str | None = None
    route_url: str | None = None
    # IMP-040：LAN 地址新鲜度（读时现算；不盲信落盘 lanUrl）
    current_lan_ip: str | None = None
    persisted_lan_ip: str | None = None
    lan_address_stale: bool = False
    lan_url_source: str | None = None  # live|manual|manifest
    # BUG-923：WSL 下 lanUrl 可能只是 guest/宿主地址；另报范围与 Windows 入口
    lan_reachability: str | None = None
    lan_exposure: str | None = None
    host_lan_ip: str | None = None
    host_lan_url: str | None = None
    wsl_network_mode: str | None = None
    access_scope_note: str | None = None
    dynamic_ip_forwarding: bool = False
    lan_observation: dict[str, Any] | None = None
    lan_observation_stale: bool = False
    windows_listening: bool | None = None
    source_size_bytes: int | None = None
    public_size_bytes: int | None = None
    data_size_bytes: int | None = None
    image_size_bytes: int | None = None
    last_memory_bytes: int | None = None
    last_cpu_percent: float | None = None
    last_error: str | None = None
    last_started_at: str | None = None
    last_health_check_at: str | None = None
    updated_at: str | None = None
    # IMP-033：观测态（与 status 兼容并存）
    observed_state: str | None = None
    observation_error: str | None = None
    observation_message: str | None = None
    last_trusted_state: str | None = None
    last_observed_at: str | None = None
    runtime_access: str | None = None
    # IMP-047：来源类型与关联路径
    source_kind: str | None = "zip"
    source_dir_path: str | None = None
    # IMP-065：git 源身份（url / 真实 ref / ref 类型 / 完整 OID / 打包子目录）
    source_git_url: str | None = None
    source_git_ref: str | None = None
    source_git_ref_kind: str | None = None
    source_git_commit: str | None = None
    source_git_subdir: str | None = None
    # 第二批 CHK-252：验证结论（passed/degraded）在后端与进程状态分离，
    # 从 manifest.verificationSummary 透传给列表 API，前端状态列统一归并为单一状态展示。
    verification_overall: str | None = None
    # S2-05：别名守卫三态 / 最近失败原因 / 采样覆盖（manifest.aliasGuard*，
    # BUG-744/752/758；管理页徽标与详情透出）。
    alias_guard_result: str | None = None
    alias_guard_checked_at: str | None = None
    alias_guard_error: str | None = None
    alias_live_verified_at: str | None = None
    alias_probe_coverage: dict | None = None
    # C.01（IMP-056 后置包）：兼容性预检摘要——manifest.compatibilityFindings
    # 非空时的最高等级与条数；无 findings 时为 None/0（列表输出保持紧凑）。
    compatibility_severity: str | None = None
    compatibility_count: int = 0
    # S1-07 / #56-3：manifest 存在但读取失败时的错误摘要（此时 source_kind 为 None，不显示假默认值）
    manifest_error: str | None = None
    # S2-02 / D4：操作态（{kind, status, buildId, startedAt, finishedAt, error, source}），
    # 与实例 status（观测态）分离；权威来源为 registry last_operation_json
    last_operation: dict[str, Any] | None = None
    # S2-09 / BUG-751：实例内容/配置修订号（registry instances.revision，乐观并发用）。
    # 由更新/重建/部署等变更流程 CAS 递增；start/stop/restart 与状态观测不改 revision
    revision: int = 1
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def port_mapping_label(self) -> str | None:
        """IMP-007：端口映射的人类可读标签（列表与详情统一口径）。

        * 容器实例同时有 internalPort 与 hostPort 且不同 → ``"8000→18100"``；
        * 二者相同、或 internalPort 缺失 → ``None``，前端只显示 hostPort，
          避免给纯静态 HTML 展示误导性的 ``80→hostPort``；
        * 前端/静态项目 scanner 写入的 ``manifest.network.internalPort``（如
          33001）与 hostPort 不同时也会生成映射（IMP-007 扩展）。

        数据口径：``hostPort``=宿主访问端口；``internalPort``=容器/应用内部监听端口。
        """
        if (
            self.internal_port is not None
            and self.host_port is not None
            and self.internal_port != self.host_port
        ):
            return f"{self.internal_port}→{self.host_port}"
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "runtime": self.runtime,
            "servingMode": self.serving_mode,
            "resourceProfile": self.resource_profile,
            "status": self.status,
            "desiredState": self.desired_state,
            "stack": self.stack,
            "database": self.database,
            "hostPort": self.host_port,
            "internalPort": self.internal_port,
            "portMappingLabel": self.port_mapping_label,
            "lanUrl": self.lan_url,
            # 建议项 D（gateway-switch-access-review）：本机回环链接作兜底；
            # W08-B05.2：明确核实后端端口未监听时隐藏失效链接（保留 hostPort 展示）。
            "localhostUrl": (
                f"http://127.0.0.1:{self.host_port}/"
                if self.host_port and self.backend_port_status != "missing"
                else None
            ),
            "routeHost": self.route_host,
            "routeUrl": self.route_url,
            # IMP-040：当前应打开的地址相关元数据（向后兼容可选字段）
            "currentLanIp": self.current_lan_ip,
            "persistedLanIp": self.persisted_lan_ip,
            "lanAddressStale": self.lan_address_stale,
            "lanUrlSource": self.lan_url_source,
            "lanReachability": self.lan_reachability,
            "lanExposure": self.lan_exposure,
            "hostLanIp": self.host_lan_ip,
            "hostLanUrl": self.host_lan_url,
            "wslNetworkMode": self.wsl_network_mode,
            "accessScopeNote": self.access_scope_note,
            "dynamicIpForwarding": self.dynamic_ip_forwarding,
            "lanObservation": self.lan_observation,
            "lanObservationStale": self.lan_observation_stale,
            "windowsListening": self.windows_listening,
            "sourceSizeBytes": self.source_size_bytes,
            "publicSizeBytes": self.public_size_bytes,
            "dataSizeBytes": self.data_size_bytes,
            "imageSizeBytes": self.image_size_bytes,
            "lastMemoryBytes": self.last_memory_bytes,
            "lastCpuPercent": self.last_cpu_percent,
            "lastError": self.last_error,
            "lastStartedAt": self.last_started_at,
            "lastHealthCheckAt": self.last_health_check_at,
            "updatedAt": self.updated_at,
            "observedState": self.observed_state,
            "observationError": self.observation_error,
            "observationMessage": self.observation_message,
            "lastTrustedState": self.last_trusted_state,
            "lastObservedAt": self.last_observed_at,
            "runtimeAccess": self.runtime_access,
            # IMP-047：来源类型与关联路径
            "sourceKind": self.source_kind,
            "sourceDirPath": self.source_dir_path,
            "sourceDirAvailable": (
                bool(self.source_dir_path and Path(self.source_dir_path).is_absolute()
                     and Path(self.source_dir_path).is_dir())
                if self.source_kind == "folder" else None
            ),
            "manifestError": self.manifest_error,
            # IMP-065：git 源身份（refKind 供前端区分 分支/tag 展示）
            "sourceGitUrl": self.source_git_url,
            "sourceGitRef": self.source_git_ref,
            "sourceGitRefKind": self.source_git_ref_kind,
            "sourceGitCommit": self.source_git_commit,
            "sourceGitSubdir": self.source_git_subdir,
            # 第二批 CHK-252：验证结论（passed/degraded/failed）独立于进程状态。
            "verificationOverall": self.verification_overall,
            # S2-05：别名守卫三态 / 最近失败原因 / 采样覆盖（管理页徽标）。
            "aliasGuardResult": self.alias_guard_result,
            "aliasGuardCheckedAt": self.alias_guard_checked_at,
            "aliasGuardError": self.alias_guard_error,
            "aliasLiveVerifiedAt": self.alias_live_verified_at,
            "aliasProbeCoverage": self.alias_probe_coverage,
            # C.01：JSON 稳定字段（非拼接文案）；无 findings 时为 null/0
            "compatibilitySeverity": self.compatibility_severity,
            "compatibilityCount": self.compatibility_count,
            # S2-02 / D4：操作态；status 为观测态，二者分离展示
            "lastOperation": self.last_operation,
            # S2-09 / BUG-751：乐观并发 revision（registry 权威）
            "revision": self.revision,
            **self.extra,
        }


_COMPAT_SEVERITY_ORDER = {"info": 0, "warning": 1, "critical": 2}


def _highest_compatibility_severity(findings: list) -> str:
    """C.01：取 findings 中的最高展示等级（critical > warning > info）。"""
    highest = "info"
    for f in findings:
        sev: str | None = getattr(f, "severity", None)
        if sev is None and isinstance(f, dict):
            sev = f.get("severity")
        if sev is None:
            continue
        if _COMPAT_SEVERITY_ORDER.get(str(sev), -1) > _COMPAT_SEVERITY_ORDER.get(highest, -1):
            highest = str(sev)
    return highest


def instance_status(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    _visibility_entry: dict[str, Any] | None = None,
    _visibility_loaded: bool = False,
) -> InstanceStatus:
    """构造单实例状态快照（WBS-18.04）。"""
    row = registry.get_instance(instance_id)
    if row is None:
        from local_webpage_access.errors import LifecycleError

        raise LifecycleError(f"实例 {instance_id} 不存在", instance_id=instance_id)

    host_port, internal_port = _resolve_ports(workspace, registry, instance_id, row["runtime"])
    net = _resolve_network_urls(
        workspace,
        config,
        instance_id,
        host_port,
        registry=registry,
        visibility_entry=_visibility_entry,
        visibility_loaded=_visibility_loaded,
    )
    resources = registry.get_resources(instance_id) or {}

    # IMP-047：从 manifest 读取来源类型与关联路径
    source_kind: str | None = "zip"
    source_dir_path: str | None = None
    # IMP-065：git 源身份
    source_git_url: str | None = None
    source_git_ref: str | None = None
    source_git_ref_kind: str | None = None
    source_git_commit: str | None = None
    source_git_subdir: str | None = None
    # 第二批 CHK-252：从 manifest.verificationSummary 读取最近一次验证结论。
    verification_overall: str | None = None
    # S2-05：别名守卫三态与采样覆盖（manifest.aliasGuard*，BUG-744/752/758）。
    alias_guard_result: str | None = None
    alias_guard_checked_at: str | None = None
    alias_guard_error: str | None = None
    alias_live_verified_at: str | None = None
    alias_probe_coverage: dict | None = None
    # C.01：兼容性预检摘要（最高等级 + 条数；不读 DB，直接读 manifest）
    compatibility_severity: str | None = None
    compatibility_count = 0
    circuit_note: str | None = None
    manifest_error: str | None = None
    manifest_path = workspace.app_manifest_path(instance_id)
    if manifest_path.is_file():
        try:
            from local_webpage_access.models import InstanceManifest

            manifest = InstanceManifest.load(manifest_path)
            source_kind = getattr(manifest, "sourceKind", "zip") or "zip"
            source_dir_path = getattr(manifest, "sourceDirPath", None)
            source_git_url = getattr(manifest, "sourceGitUrl", None)
            source_git_ref = getattr(manifest, "sourceGitRef", None)
            source_git_ref_kind = getattr(manifest, "sourceGitRefKind", None)
            source_git_commit = getattr(manifest, "sourceGitCommit", None)
            source_git_subdir = getattr(manifest, "sourceGitSubdir", None)
            summary = getattr(manifest, "verificationSummary", None)
            if isinstance(summary, dict):
                verification_overall = summary.get("overallStatus")
            # S2-05：别名守卫结果随列表/详情 API 透出（管理页徽标与失败原因）。
            alias_guard_result = getattr(manifest, "aliasGuardResult", None)
            alias_guard_checked_at = getattr(manifest, "aliasGuardCheckedAt", None)
            alias_guard_error = getattr(manifest, "aliasGuardError", None)
            alias_live_verified_at = getattr(manifest, "aliasLiveVerifiedAt", None)
            alias_probe_coverage = getattr(manifest, "aliasProbeCoverage", None)
            findings = getattr(manifest, "compatibilityFindings", None) or []
            if findings:
                compatibility_severity = _highest_compatibility_severity(findings)
                compatibility_count = len(findings)
            from local_webpage_access.reconcile_circuit import status_note

            circuit_note = status_note(manifest)
        except Exception as exc:  # noqa: BLE001 - manifest 读取失败不阻断状态，但必须可见
            manifest_error = _manifest_error_summary(instance_id, exc)
            source_kind = None
    elif manifest_path.exists():
        manifest_error = _manifest_error_summary(
            instance_id, IsADirectoryError(f"manifest 路径不是普通文件：{manifest_path}")
        )
        source_kind = None
    else:
        manifest_error = _manifest_error_summary(
            instance_id, FileNotFoundError(f"manifest 文件缺失：{manifest_path}")
        )
        source_kind = None

    return InstanceStatus(
        id=row["id"],
        name=row["name"],
        kind=row["kind"],
        runtime=row["runtime"],
        serving_mode=row["serving_mode"],
        resource_profile=row["resource_profile"],
        status=row["status"],
        desired_state=row["desired_state"],
        stack=_parse_stack(row.get("stack_json")),
        database=row.get("database_type"),
        host_port=host_port,
        internal_port=internal_port,
        backend_port_status=net.get("backend_port_status"),
        lan_url=net["lan_url"],
        route_host=net["route_host"],
        route_url=net["route_url"],
        current_lan_ip=net["current_lan_ip"],
        persisted_lan_ip=net["persisted_lan_ip"],
        lan_address_stale=net["lan_address_stale"],
        lan_url_source=net["lan_url_source"],
        lan_reachability=net.get("lan_reachability"),
        lan_exposure=net.get("lan_exposure"),
        host_lan_ip=net.get("host_lan_ip"),
        host_lan_url=net.get("host_lan_url"),
        wsl_network_mode=net.get("wsl_network_mode"),
        access_scope_note=net.get("access_scope_note"),
        dynamic_ip_forwarding=bool(net.get("dynamic_ip_forwarding")),
        lan_observation=net.get("lan_observation"),
        lan_observation_stale=bool(net.get("lan_observation_stale")),
        windows_listening=net.get("windows_listening"),
        source_size_bytes=_as_int(resources.get("source_size_bytes")),
        public_size_bytes=_as_int(resources.get("public_size_bytes")),
        data_size_bytes=_as_int(resources.get("data_size_bytes")),
        image_size_bytes=_as_int(resources.get("image_size_bytes")),
        last_memory_bytes=_as_int(resources.get("last_memory_bytes")),
        last_cpu_percent=_as_float(resources.get("last_cpu_percent")),
        last_error=row.get("last_error"),
        last_started_at=row.get("last_started_at"),
        last_health_check_at=row.get("last_health_check_at"),
        updated_at=row.get("updated_at"),
        observed_state=row.get("observed_state"),
        observation_error=row.get("observation_error"),
        observation_message=row.get("observation_message"),
        last_trusted_state=row.get("last_trusted_state"),
        last_observed_at=row.get("last_observed_at"),
        runtime_access=row.get("runtime_access"),
        source_kind=source_kind,
        source_dir_path=source_dir_path,
        source_git_url=source_git_url,
        source_git_ref=source_git_ref,
        source_git_ref_kind=source_git_ref_kind,
        source_git_commit=source_git_commit,
        source_git_subdir=source_git_subdir,
        verification_overall=verification_overall,
        alias_guard_result=alias_guard_result,
        alias_guard_checked_at=alias_guard_checked_at,
        alias_guard_error=alias_guard_error,
        alias_live_verified_at=alias_live_verified_at,
        alias_probe_coverage=alias_probe_coverage,
        compatibility_severity=compatibility_severity,
        compatibility_count=compatibility_count,
        manifest_error=manifest_error,
        last_operation=_reconcile_in_flight_operation(
            workspace,
            registry,
            instance_id,
            _parse_last_operation(row.get("last_operation_json")),
        ),
        revision=_as_int(row.get("revision")) or 1,
        extra={
            **({"reconcileCircuit": circuit_note} if circuit_note else {}),
            **(
                {
                    "visibilityPrivateScopes": net["visibility_private_scopes"],
                    "visibilityPrivateUrls": net.get("visibility_private_urls", {}),
                    "visibilityHttpShare": net.get("visibility_http_share", {}),
                }
                if net.get("visibility_private_scopes") is not None
                else {}
            ),
        },
    )


_MANIFEST_ERROR_LOGGED: set[tuple[str, str]] = set()


def _manifest_error_summary(instance_id: str, exc: Exception) -> str:
    """manifest 读取失败的摘要；同一实例的同一错误只告警一次（S1-07 限流）。"""
    summary = f"{type(exc).__name__}: {str(exc)[:200]}".strip()
    key = (instance_id, summary)
    if key not in _MANIFEST_ERROR_LOGGED:
        _MANIFEST_ERROR_LOGGED.add(key)
        log.warning("实例 %s 的 manifest 读取失败（同一错误仅记录一次）：%s", instance_id, summary)
    return summary


def all_statuses(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    refresh_names: bool = True,
) -> list[InstanceStatus]:
    """全部实例状态快照（按创建时间排序）。

    ``refresh_names=False`` 用于只读命令/诊断：不写回 manifest 显示名（W08-6）。
    """
    from local_webpage_access.importer import refresh_display_name_from_homepage

    visibility_entries: dict[str, Any] | None = None
    try:
        from local_webpage_access.visibility_runtime import uses_visibility_model

        if uses_visibility_model(config):
            visibility_entries = _load_visibility_snapshot_entries(
                workspace, config, registry
            )
    except Exception:  # noqa: BLE001
        visibility_entries = None
    statuses: list[InstanceStatus] = []
    for row in registry.list_instances():
        # 自动美化名 → 主页 <title> 一次性回填（用户自定义名不改）
        if refresh_names:
            with contextlib.suppress(Exception):
                refresh_display_name_from_homepage(workspace, registry, row["id"])
        if visibility_entries is not None:
            statuses.append(
                instance_status(
                    workspace,
                    config,
                    registry,
                    row["id"],
                    _visibility_entry=visibility_entries.get(row["id"]),
                    _visibility_loaded=True,
                )
            )
        else:
            statuses.append(instance_status(workspace, config, registry, row["id"]))
    return statuses


def sync_status(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str | None = None,
) -> dict[str, str]:
    """对单个或全部实例做状态观测回写（WBS-18.08 / 18.10）。

    返回 ``{instance_id: observed_status}``，仅包含**发生状态变化**的实例。
    """
    from local_webpage_access.lifecycle import observe_status

    ids = [instance_id] if instance_id else [r["id"] for r in registry.list_instances()]
    changed: dict[str, str] = {}
    for iid in ids:
        before = _registry_status(registry, iid)
        if before in {
            Status.PENDING.value,
            Status.QUEUED.value,
        }:
            _recover_stale_last_operation(workspace, registry, iid, config=config)
            continue
        if before == Status.BUILDING.value:
            # 孤儿 building 回收（BUG-048）：构建进程崩溃后实例可能永久卡在 building。
            # 先判断是否 stale，是则回写 failed 并清理孤儿 builds 行；未超时则保留
            # building（观测无法判定仍在进行的构建，交给构建流程自己收尾）。
            # 须在 BUG-119 孤儿行清理之前执行，否则最新 running 行被先收尾后
            # 本函数看不到 running，实例会继续卡在 building。
            if _recover_stale_building(registry, iid, workspace=workspace, config=config):
                changed[iid] = Status.FAILED.value
                _recover_orphan_running_builds(
                    registry, iid, workspace=workspace, config=config
                )
                _recover_stale_last_operation(workspace, registry, iid, config=config)
                continue
            _recover_orphan_running_builds(
                registry, iid, workspace=workspace, config=config
            )
            _recover_stale_last_operation(workspace, registry, iid, config=config)
            # BUG-166：无活跃构建时允许 observe——关机打断的 host_static 可能
            # 站点已可探活，或应回写 gateway_down/stopped 以便 reconcile 自愈。
            if not has_active_build(
                registry, iid, workspace=workspace, config=config
            ):
                try:
                    observed = observe_status(workspace, config, registry, iid)
                except Exception:  # noqa: BLE001 — 单实例观测失败不影响其它
                    continue
                if observed.value != before:
                    changed[iid] = observed.value
            continue
        # BUG-119：非 building 实例也要回收被后续成功记录遮蔽的超时 running 行。
        _recover_orphan_running_builds(
            registry, iid, workspace=workspace, config=config
        )
        # BUG-1669：回收已中断进程的在途 lastOperation（如被杀掉的 restart），避免持久卡死。
        _recover_stale_last_operation(workspace, registry, iid, config=config)
        try:
            observed = observe_status(workspace, config, registry, iid)
        except Exception:  # noqa: BLE001 — 单实例观测失败不影响其它
            continue
        if observed.value != before:
            changed[iid] = observed.value
    return changed


def _recover_orphan_running_builds(
    registry: Registry,
    instance_id: str,
    *,
    workspace: Workspace | None = None,
    config: Config | None = None,
) -> list[int]:
    """回收超时仍为 running 的构建行（BUG-119 / M21）。

    与 BUG-048 不同：不要求实例仍处于 building，也不要求最新 builds 行
    为 running——可清理被后续 success 遮蔽的历史孤儿行。不改实例 status。
    存活的任务/槽位/实例锁 + 合法期限内的长构建不得误回收；条件收口一次。
    """
    classic_threshold = float(_STALE_BUILDING_SECONDS)
    effective_threshold = _effective_build_seconds(config)
    task_row = _read_build_task_readonly(registry, instance_id)
    active_evidence = _build_evidence_active(
        workspace, registry, instance_id, task_row=task_row
    )
    if active_evidence:
        return []
    recovered: list[int] = []
    for build in registry.list_builds(instance_id, limit=200):
        if build.get("status") != "running":
            continue
        started_at = build.get("started_at")
        if not started_at:
            continue
        age = _age_seconds(str(started_at))
        # 活跃证据已在函数入口整体保护；无活跃证据时超过经典阈值即可回收
        # （effective_threshold 仅作为存在活跃证据时的封顶宽限上限）。
        if age <= classic_threshold or (
            active_evidence and age <= effective_threshold
        ):
            continue
        try:
            claimed = registry.finish_build_if_running(
                build["id"],
                status="failed",
                error_summary="孤儿 running 构建回收（被后续构建遮蔽或进程已结束）",
            )
            if claimed:
                recovered.append(int(build["id"]))
        except Exception:  # noqa: BLE001
            pass
    if recovered:
        log.warning(
            "实例 %s 回收孤儿 running 构建：%s",
            instance_id,
            ",".join(str(i) for i in recovered),
        )
    return recovered


def _recover_stale_building(
    registry: Registry,
    instance_id: str,
    *,
    workspace: Workspace | None = None,
    config: Config | None = None,
) -> bool:
    """检测并回收孤儿 building 状态（BUG-048 / BUG-129）。

    判据（任一满足即视为孤儿）：
    1. 该实例最新 builds 行 status=running 且 started_at 距今超过阈值
       （覆盖前端/容器构建——它们进入 building 时会 add_build）；
    2. 最新 builds 行已 success/failed，但 finished_at（回退 started_at）已超时，
       说明构建已收尾而实例状态未同步（BUG-129）；
    3. 无 builds 行（如静态托管 host_static 只写 status 不写 builds），
       但实例 updated_at 距今超过阈值（粗略兜底）。

    回收动作：把实例 status 置 failed、写 last_error、写 build_recover 事件、
    把孤儿 running builds 行标记为 failed。返回是否执行了回收。
    """
    builds = registry.list_builds(instance_id, limit=1)
    classic_threshold = float(_STALE_BUILDING_SECONDS)
    effective_threshold = _effective_build_seconds(config)
    task_row = _read_build_task_readonly(registry, instance_id)
    active_evidence = _build_evidence_active(
        workspace, registry, instance_id, task_row=task_row
    )
    is_stale = False
    detail = ""
    latest_build_id: int | None = None
    if builds:
        latest = builds[0]
        if latest.get("status") == "running":
            started_at = latest.get("started_at")
            if started_at:
                age = _age_seconds(str(started_at))
                if age > classic_threshold and not (
                    active_evidence and age <= effective_threshold
                ):
                    is_stale = True
                    latest_build_id = int(latest["id"])
                    detail = f"构建已运行 {age:.0f}s 未结束"
        elif latest.get("status") in {"success", "failed"}:
            # BUG-129：构建记录已经结束，但实例可能因进程在两次写入之间崩溃
            # 而永久留在 building。结束记录超过阈值即可确认不是正常过渡窗口。
            finished_at = latest.get("finished_at") or latest.get("started_at")
            if finished_at:
                finished_age = _age_seconds(str(finished_at))
                if finished_age > classic_threshold and not (
                    active_evidence and finished_age <= effective_threshold
                ):
                    is_stale = True
                detail = (
                    f"最新构建已为 {latest.get('status')}，"
                    f"但 building 状态仍停留 {_age_seconds(str(finished_at)):.0f}s"
                )
    else:
        # 无 builds 行：用 instances.updated_at 兜底（host_static 路径）。
        # 阈值短于有 builds 的长构建窗口（BUG-166）。
        row = registry.get_instance(instance_id)
        if row:
            updated_at = row.get("updated_at")
            if updated_at:
                age = _age_seconds(str(updated_at))
                if age > float(_STALE_BUILDING_NO_BUILD_SECONDS) and not (
                    active_evidence and age <= effective_threshold
                ):
                    is_stale = True
                    detail = f"building 状态已停留 {age:.0f}s（无 builds 行）"

    if not is_stale:
        return False

    error_msg = f"构建进程疑似崩溃，已自动回收 stale building（{detail}）"
    # 原子条件收口：并发/重复 sync 只有第一个能把 building 迁移为 failed。
    claimed = registry.cas_update_status(
        instance_id,
        expected_status=Status.BUILDING.value,
        status=Status.FAILED.value,
        last_error=error_msg,
    )
    if not claimed:
        return False
    if latest_build_id is not None:
        with contextlib.suppress(Exception):
            registry.finish_build_if_running(
                latest_build_id,
                status="failed",
                error_summary="构建进程疑似崩溃（stale building 回收）",
            )
    with contextlib.suppress(Exception):
        registry.add_event(instance_id, "build_recover", error_msg)
    log.warning("实例 %s %s", instance_id, error_msg)
    return True


def _age_seconds(iso_ts: str) -> float:
    """ISO 时间戳距今的秒数（解析失败返回 0，保守视为未超时）。"""
    try:
        # 兼容带/不带微秒、带/不带时区的 ISO 字符串
        dt = datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
        now = datetime.now(dt.tzinfo) if dt.tzinfo else datetime.now()
        return max(0.0, (now - dt).total_seconds())
    except (ValueError, TypeError):
        return 0.0


def status_counts(registry: Registry) -> dict[str, int]:
    """各状态的实例计数，供管理页顶部统计（WBS-18.04）。"""
    return registry.status_counts()


# ---- 辅助 -------------------------------------------------------------------


def _resolve_ports(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    runtime: str,
) -> tuple[int | None, int | None]:
    host_port: int | None = None
    internal_port: int | None = None
    if runtime == "docker-compose":
        row = registry.get_container(instance_id)
        if row:
            host_port = _as_int(row.get("host_port"))
            internal_port = _as_int(row.get("internal_port"))
    else:
        row = registry.get_static_site(instance_id)
        if row:
            host_port = _as_int(row.get("host_port"))
    # IMP-007：internalPort 也可能只在 manifest（静态/前端 scanner 识别结果），
    # static_sites 表无 internal_port 列；registry 缺失时从 manifest 补齐。
    if internal_port is None:
        internal_port = _resolve_internal_port_from_manifest(workspace, instance_id)
    # IMP-040：hostPort 亦可能仅在 manifest（未写入 static_sites 时）
    if host_port is None:
        host_port = _resolve_host_port_from_manifest(workspace, instance_id)
    return host_port, internal_port


def _resolve_host_port_from_manifest(workspace: Workspace, instance_id: str) -> int | None:
    """从 ``local-web.json`` 读取 ``network.hostPort`` / ``static.hostPort``。"""
    manifest_path = workspace.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None
    from local_webpage_access.models import InstanceManifest

    try:
        manifest = InstanceManifest.load(manifest_path)
    except Exception:  # noqa: BLE001
        return None
    if manifest.network and manifest.network.hostPort is not None:
        return _as_int(manifest.network.hostPort)
    if manifest.static and manifest.static.hostPort is not None:
        return _as_int(manifest.static.hostPort)
    return None


def _resolve_internal_port_from_manifest(workspace: Workspace, instance_id: str) -> int | None:
    """从 ``local-web.json`` 读取 ``network.internalPort``（或 container 段兜底）。"""
    manifest_path = workspace.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None
    from local_webpage_access.models import InstanceManifest

    try:
        manifest = InstanceManifest.load(manifest_path)
    except Exception:  # noqa: BLE001
        return None
    if manifest.network and manifest.network.internalPort is not None:
        return _as_int(manifest.network.internalPort)
    if manifest.container and manifest.container.internalPort is not None:
        return _as_int(manifest.container.internalPort)
    return None


def _resolve_lan_url(workspace: Workspace, instance_id: str, host_port: int | None) -> str | None:
    """兼容旧调用：仅读落盘 lanUrl（测试 / 内部兜底）。IMP-040 主路径用
    :func:`_resolve_network_urls`。"""
    if not host_port:
        return None
    manifest_path = workspace.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None
    from local_webpage_access.models import InstanceManifest

    try:
        manifest = InstanceManifest.load(manifest_path)
    except Exception:  # noqa: BLE001
        return None
    if manifest.network and manifest.network.lanUrl:
        return manifest.network.lanUrl
    return None


def _resolve_route(workspace: Workspace, instance_id: str) -> tuple[str | None, str | None]:
    """IMP-006：读取路径别名与统一入口 URL（``routeMode=name`` 时）。"""
    manifest_path = workspace.app_manifest_path(instance_id)
    if not manifest_path.is_file():
        return None, None
    from local_webpage_access.models import InstanceManifest

    try:
        manifest = InstanceManifest.load(manifest_path)
    except Exception:  # noqa: BLE001
        return None, None
    net = manifest.network
    if net and net.routeMode == "name":
        return net.routeHost, net.routeUrl
    return None, None


def _wsl_access_overlay(
    config: Config,
    host_port: int | None,
    route_host: str | None,
    observation: Any | None = None,
) -> dict[str, Any]:
    """BUG-923：附加 WSL 地址范围；非 WSL 或探测失败时字段为 None。"""
    empty = {
        "lan_reachability": None,
        "lan_exposure": None,
        "host_lan_ip": None,
        "host_lan_url": None,
        "wsl_network_mode": None,
        "access_scope_note": None,
        "dynamic_ip_forwarding": False,
        "wsl_guest_ip": None,
        "lan_observation": None,
        "lan_observation_stale": False,
        "windows_listening": None,
    }
    from local_webpage_access.wsl_network import (
        collect_wsl_network_snapshot,
        describe_instance_access,
        observation_from_dict,
    )

    parsed = observation_from_dict(observation if isinstance(observation, dict) else None)
    empty["lan_observation"] = parsed.to_dict() if parsed else None
    try:
        snap = collect_wsl_network_snapshot()
    except Exception:  # noqa: BLE001 — 状态页不得因 Windows 探测失败而整体不可用
        return empty
    if snap is None:
        return empty
    view = describe_instance_access(
        snap,
        host_port=host_port,
        route_host=route_host,
        config=config,
        observation=parsed,
    )
    return {
        "lan_reachability": view.guest_reachability,
        "lan_exposure": view.lan_exposure,
        "host_lan_ip": snap.host_lan_ip,
        "host_lan_url": view.host_lan_url,
        "wsl_network_mode": snap.networking_mode,
        "access_scope_note": view.note,
        "dynamic_ip_forwarding": view.dynamic_ip_forwarding,
        "wsl_guest_ip": snap.guest_ip,
        "lan_observation": view.observation.to_dict() if view.observation else None,
        "lan_observation_stale": view.observation_stale,
        "windows_listening": view.windows_listening,
    }


def _load_visibility_snapshot_entries(
    workspace: Workspace, config: Config, registry: Registry
) -> dict[str, Any] | None:
    try:
        from local_webpage_access.visibility_status import (
            build_visibility_probes,
            collect_visibility_snapshot,
        )

        probes = build_visibility_probes(
            workspace, config, registry, include_platform=False
        )
        snapshot = collect_visibility_snapshot(
            workspace,
            config=config,
            registry=registry,
            runtime_loader=probes.get("runtime_loader"),
            listener_checker=probes.get("listener_checker"),
            host_ports=probes.get("host_ports"),
            host_port_checker=probes.get("host_port_checker"),
            gateway_running=probes.get("gateway_running"),
            auto_detect_gateway=False,
        )
        return dict(snapshot.get("instances") or {})
    except Exception:  # noqa: BLE001
        return None


def _resolve_visibility_network_urls(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    host_port: int | None,
    empty: dict[str, Any],
    *,
    registry: Registry | None = None,
    visibility_entry: dict[str, Any] | None = None,
    visibility_loaded: bool = False,
) -> dict[str, Any]:
    """W08-B05.1：只展示共享可见范围快照核实后的推荐私网地址。

    网关未运行、运行配置/监听未核实、后端未监听或地址失效时 lan_url/route_url
    保持为空；同时支持仅 Tailscale 且无别名的私网入口作为 route_url 兜底。
    """
    from local_webpage_access.ports import resolve_lan_ip

    result = dict(empty)
    result["current_lan_ip"] = resolve_lan_ip(config)
    # 即使快照不可用也标明新模型，禁止管理页回退到旧式主机名替换。
    result["visibility_private_scopes"] = []
    result["visibility_private_urls"] = {}
    result["visibility_http_share"] = {}
    if registry is None:
        return result
    entry = visibility_entry
    if entry is None and not visibility_loaded:
        entries = _load_visibility_snapshot_entries(workspace, config, registry)
        if entries is None:
            return result
        entry = entries.get(instance_id)
    if not isinstance(entry, dict):
        return result
    host_port_info = entry.get("hostPort")
    if isinstance(host_port_info, dict):
        port_status = str(host_port_info.get("status") or "").strip()
        if port_status:
            result["backend_port_status"] = port_status
    recommended = [
        item
        for item in (entry.get("recommendedUrls") or [])
        if isinstance(item, dict) and item.get("url")
    ]
    share_info = entry.get("httpShare")
    result["visibility_http_share"] = (
        dict(share_info) if isinstance(share_info, dict) else {}
    )
    private_urls = [
        item
        for item in recommended
        if str(item.get("kind") or "").startswith("private-")
    ]
    if not private_urls:
        return result
    lan_candidates = [
        str(item["url"])
        for item in private_urls
        if item.get("kind") == "private-lan"
    ]
    tailscale_candidates = [
        str(item["url"])
        for item in private_urls
        if item.get("kind") == "private-tailscale"
    ]
    result["visibility_private_urls"] = {
        scope: urls[0]
        for scope, urls in (("lan", lan_candidates), ("tailscale", tailscale_candidates))
        if urls
    }
    lan_url = lan_candidates[0] if lan_candidates else None
    alias_urls = []
    for item in private_urls:
        url = str(item["url"])
        path = url.split("://", 1)[-1]
        slash = path.find("/")
        path_part = path[slash:] if slash >= 0 else "/"
        if path_part and path_part != "/":
            alias_urls.append(url)
    if alias_urls:
        route_url = alias_urls[0]
    elif tailscale_candidates:
        route_url = tailscale_candidates[0]
    else:
        route_url = None
    route_host = None
    if route_url:
        path = route_url.split("://", 1)[-1]
        slash = path.find("/")
        path_part = path[slash:] if slash >= 0 else ""
        first = path_part.strip("/").split("/", 1)[0] if path_part else ""
        if first:
            route_host = first
    result["lan_url"] = lan_url
    result["route_url"] = route_url
    result["route_host"] = route_host
    authorized = entry.get("authorized") or {}
    if isinstance(authorized, dict):
        result["visibility_private_scopes"] = list(authorized.get("private") or [])
    else:
        result["visibility_private_scopes"] = []
    if lan_url or route_url:
        result["lan_url_source"] = "visibility-route"
        result["lan_address_stale"] = False
    _ = host_port
    return result

def _resolve_network_urls(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    host_port: int | None,
    *,
    registry: Registry | None = None,
    visibility_entry: dict[str, Any] | None = None,
    visibility_loaded: bool = False,
) -> dict[str, Any]:
    """IMP-040 方案 A：读时用当前 ``resolve_lan_ip`` 合成 lanUrl/routeUrl。

    不盲信落盘 ``manifest.network.lanUrl``；``manual`` 用配置 IP 合成。
    探测失败时回退落盘（若有）或 ``None``，``localhostUrl`` 仍由 hostPort 保证。
    """
    from local_webpage_access.lan_network import is_benchmark_ip, lan_url_host
    from local_webpage_access.ports import (
        build_lan_url,
        build_route_url,
        resolve_lan_ip,
    )

    empty: dict[str, Any] = {
        "lan_url": None,
        "route_host": None,
        "route_url": None,
        "current_lan_ip": None,
        "persisted_lan_ip": None,
        "lan_address_stale": False,
        "lan_url_source": None,
        "lan_reachability": None,
        "lan_exposure": None,
        "host_lan_ip": None,
        "host_lan_url": None,
        "wsl_network_mode": None,
        "access_scope_note": None,
        "dynamic_ip_forwarding": False,
        "lan_observation": None,
        "lan_observation_stale": False,
        "windows_listening": None,
    }
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        return _resolve_visibility_network_urls(
            workspace,
            config,
            instance_id,
            host_port,
            empty,
            registry=registry,
            visibility_entry=visibility_entry,
            visibility_loaded=visibility_loaded,
        )

    manifest_path = workspace.app_manifest_path(instance_id)
    persisted_lan_url: str | None = None
    route_host: str | None = None
    persisted_route: str | None = None
    route_mode_name = False
    observation: dict[str, Any] | None = None
    if manifest_path.is_file():
        from local_webpage_access.models import InstanceManifest

        try:
            manifest = InstanceManifest.load(manifest_path)
        except Exception:  # noqa: BLE001
            manifest = None
        if manifest and manifest.network:
            net = manifest.network
            persisted_lan_url = net.lanUrl
            if net.routeMode == "name":
                route_mode_name = True
                route_host = net.routeHost
                persisted_route = net.routeUrl
            raw_obs = net.externalLanObservation
            if isinstance(raw_obs, dict):
                observation = raw_obs

    persisted_lan = lan_url_host(persisted_lan_url)
    persisted_route_ip = lan_url_host(persisted_route)
    if not host_port:
        # 无端口时仍返回路径别名元数据（停服实例 PATCH path-alias 依赖 routeHost）
        empty["route_host"] = route_host if route_mode_name else None
        empty["persisted_lan_ip"] = persisted_lan
        empty["lan_observation"] = observation
        return empty

    from local_webpage_access.ports import lan_entry_port

    bad_lan = bool(persisted_lan_url and (not persisted_lan or is_benchmark_ip(persisted_lan)))
    bad_route = bool(persisted_route and (not persisted_route_ip or is_benchmark_ip(persisted_route_ip)))
    current_ip = resolve_lan_ip(config)
    bad_current = is_benchmark_ip(current_ip)
    if bad_current:
        current_ip = None
    source = "manual" if config.lanIpStrategy == "manual" else "live"
    overlay = _wsl_access_overlay(
        config,
        host_port,
        route_host if route_mode_name else None,
        observation,
    )
    guest_ip = overlay.pop("wsl_guest_ip", None)
    if guest_ip and current_ip and guest_ip != current_ip:
        current_ip = guest_ip
        source = "live"
    if current_ip:
        # BUG-714：读时合成同样按 TLS 入口（lan_entry_port + config）——
        # 否则 TLS 模式下管理页展示指向已关闭的 8080 明文入口死链接；
        # lanUrl 保持直连明文语义（BUG-713 口径一致）。
        lan_url = build_lan_url(current_ip, host_port)
        route_url = (
            build_route_url(current_ip, lan_entry_port(config), route_host, config=config)
            if route_mode_name and route_host
            else None
        )
    else:
        # 探测失败：保留落盘，避免用错误结果污染展示
        source = "manifest"
        lan_url = None if bad_lan else persisted_lan_url
        route_url = persisted_route if route_mode_name and not bad_route else None
        current_ip = None

    # 评审-组7：IPv6 zone-id（fe80::1%eth0）与 IPv4-mapped（::ffff:1.2.3.4）
    # 先归一化再比较，否则恒 stale；非法/主机名形式保持原比较语义。
    from local_webpage_access.ports import _normalize_ip

    current_host = _normalize_ip(current_ip or "") or current_ip
    stale = bad_current or bad_lan or bad_route or any(
        (_normalize_ip(host) or host) not in (current_host, "127.0.0.1", "::1", "localhost")
        for host in (persisted_lan, persisted_route_ip) if host
    )
    result = {
        "lan_url": lan_url,
        "route_host": route_host if route_mode_name else None,
        "route_url": route_url if route_mode_name else None,
        "current_lan_ip": current_ip,
        "persisted_lan_ip": persisted_lan,
        "lan_address_stale": stale,
        "lan_url_source": source,
        **overlay,
    }
    if observation and not result.get("lan_observation"):
        result["lan_observation"] = observation
    return result


def _registry_status(registry: Registry, instance_id: str) -> str | None:
    row = registry.get_instance(instance_id)
    return row["status"] if row else None


def _as_int(v: Any) -> int | None:
    if v is None:
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _as_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_stack(raw: Any) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(item) for item in raw]
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    return [str(item) for item in data]


def _parse_last_operation(raw: Any) -> dict[str, Any] | None:
    """S2-02 / D4：解析 registry ``last_operation_json``；损坏时按 None 处理。"""
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _is_instance_lock_held(workspace: Workspace, instance_id: str) -> bool:
    """非阻塞探测 ``lifecycle-<id>.lock`` 是否正被活跃操作持有（BUG-1669）。

    仅探测已有锁文件、绝不新建锁文件，保持状态查询零写入副作用。
    """
    from local_webpage_access.file_lock import release_exclusive, try_acquire_exclusive

    lock_path = workspace.run / f"lifecycle-{instance_id}.lock"
    if not lock_path.is_file():
        return False
    fd: int | None = None
    acquired = False
    try:
        fd = os.open(str(lock_path), os.O_RDWR)
        try_acquire_exclusive(fd)
        acquired = True
        return False
    except BlockingIOError:
        return True
    except OSError:
        return True
    finally:
        if acquired and fd is not None:
            release_exclusive(fd)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


def _detect_interrupted_operation_reason(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    op: dict[str, Any],
    *,
    task_snapshot: dict[str, Any] | None = None,
    config: Config | None = None,
) -> str | None:
    """判断一条无 finishedAt 的在途 lastOperation 是否已因进程中断变成孤儿（BUG-1669）。"""
    if op.get("finishedAt") or op.get("status") not in ("running", "building", "queued"):
        return None

    from local_webpage_access.lifecycle import _pid_alive

    pid = op.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        if not _pid_alive(pid):
            return f"操作进程（PID {pid}）已中断，状态已自动释放"

    source = str(op.get("source") or "")
    if source == "restart":
        # restart_instance 全程持有 instance_lock；锁未被任何进程持有说明已中断。
        if not _is_instance_lock_held(workspace, instance_id):
            return "重启进程已中断（实例锁已释放），状态已自动释放"
    elif source == "host_static":
        started_at = op.get("startedAt")
        if (
            started_at
            and not _is_instance_lock_held(workspace, instance_id)
            and _age_seconds(str(started_at)) > _STALE_BUILDING_NO_BUILD_SECONDS
        ):
            return "静态部署进程疑似中断，状态已自动释放"
    elif source == "host_container" and op.get("status") == "building":
        # 实例锁仍被持有说明部署/切换仍在进行：镜像构建完成后 builds 行即写为
        # success，但 _swap_in_new_container 仍需救数据/停旧容器/起新容器，不能
        # 仅凭 builds 终态判操作中断。仅在锁已释放（进程真正中断）时才回收。
        if _is_instance_lock_held(workspace, instance_id):
            return None
        build_id = op.get("buildId")
        if isinstance(build_id, int) and not isinstance(build_id, bool):
            for build in registry.list_builds(instance_id, limit=5):
                if build.get("id") == build_id:
                    if build.get("status") in ("success", "failed", "cancelled"):
                        return "构建已结束但操作记录未收尾，状态已自动释放"
                    break
        started_at = op.get("startedAt")
        if (
            started_at
            and not has_active_build(
                registry, instance_id, workspace=workspace, config=config
            )
            and _age_seconds(str(started_at)) > _STALE_BUILDING_NO_BUILD_SECONDS
        ):
            return "容器构建进程疑似中断，状态已自动释放"
    elif source == "build_queue" and op.get("status") in ("queued", "building"):
        # 与 host_container 对称：实例锁或构建槽仍被持有说明该构建/收尾仍在进行，
        # 不得抢先判为孤儿并覆盖真实错误、succeeded 或 last_error（BUG-1675/1686/1708）。
        if _is_instance_lock_held(workspace, instance_id):
            return None
        slot_state = _has_active_build_slot_readonly(registry, instance_id)
        if slot_state is True or slot_state is None:
            return None
        build_token = op.get("buildId")
        if isinstance(build_token, str) and build_token:
            task_row = task_snapshot
            if task_row is _BUILD_TASK_READ_ERROR:
                return None
            if task_row is None:
                task_row = _read_build_task_readonly(registry, instance_id)
            if task_row is _BUILD_TASK_READ_ERROR:
                return None
            if task_row is not None:
                row_token = str(task_row.get("build_token") or "")
                row_status = str(task_row.get("status") or "")
                if row_token == build_token and row_status in (
                    "success",
                    "failed",
                    "cancelled",
                    "cancel_failed",
                ):
                    return "构建队列任务已结束但操作记录未收尾，状态已自动释放"
                if row_token and row_token != build_token:
                    return "构建队列任务已被新构建取代，状态已自动释放"
        started_at = op.get("startedAt")
        if pid is None and started_at and _age_seconds(str(started_at)) > _STALE_BUILDING_SECONDS:
            return "排队构建进程疑似中断，状态已自动释放"

    return None


def _gate_db_readonly_uri(gate_db: Path) -> str:
    """M21：用 Path.as_uri() 正确转义空格/非 ASCII/特殊字符目录。"""
    return f"{gate_db.resolve().as_uri()}?mode=ro"


def _has_active_build_slot_readonly(
    registry: Registry, instance_id: str
) -> bool | None:
    """只读查询 build_slots 判断该实例是否仍持有活跃构建槽；绝不新建文件或写库。

    返回 ``True`` 活跃、``False`` 无活跃槽、``None`` 读库失败（调用方保守处理）。
    """
    from local_webpage_access.build_queue import _gate_db_path

    try:
        gate_db = _gate_db_path(registry)
    except Exception:  # noqa: BLE001
        return None
    if not gate_db.is_file():
        return False
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_gate_db_readonly_uri(gate_db), uri=True, timeout=0.5)
        row = conn.execute(
            "SELECT pid FROM build_slots WHERE instance_id = ? LIMIT 1",
            (instance_id,),
        ).fetchone()
        if row is None:
            return False
        return _pid_alive_with_identity(row[0])
    except Exception as exc:  # noqa: BLE001
        if "no such table" in str(exc).lower():
            return False
        return None
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _read_build_task_readonly(
    registry: Registry, instance_id: str
) -> dict[str, Any] | None | object:
    """只读查询 build_queue 持久化任务表；绝不新建文件或产生写副作用。

    返回任务 dict；明确无任务/无表返回 ``None``；读库异常返回
    :data:`_BUILD_TASK_READ_ERROR`（与「找不到任务」区分，调用方保守处理）。
    """
    from local_webpage_access.build_queue import _gate_db_path

    try:
        gate_db = _gate_db_path(registry)
    except Exception:  # noqa: BLE001
        return _BUILD_TASK_READ_ERROR
    if not gate_db.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(_gate_db_readonly_uri(gate_db), uri=True, timeout=0.5)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT build_token, status, owner_pid, owner_identity, "
            "worker_pid, worker_identity, updated_at "
            "FROM build_tasks WHERE instance_id = ?",
            (instance_id,),
        ).fetchone()
        return dict(row) if row is not None else None
    except Exception as exc:  # noqa: BLE001
        if "no such table" in str(exc).lower():
            return None
        return _BUILD_TASK_READ_ERROR
    finally:
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()


def _detect_interrupted_operation_recovery(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    op: dict[str, Any],
    *,
    config: Config | None = None,
) -> tuple[str, str | None] | None:
    """判断一条无 finishedAt 的在途 lastOperation 是否应回收及其目标终态。

    返回 ``(target_status, reason)``：
    * 若 ``build_queue`` 同 token 任务在 ``build_tasks`` 中已真实结束为 ``success``，
      按 ``("succeeded", None)`` 补全终态而非误标为 ``failed``（BUG-1718）；
    * 若已真实结束为 ``cancelled``，按 ``("cancelled", reason)`` 补全；
    * 其余中断/失败情形按 ``("failed", reason)`` 回收。
    """
    if op.get("finishedAt") or op.get("status") not in ("running", "queued", "building"):
        return None
    # 判定中断和恢复终态使用同一快照，避免两次读取之间换代或瞬时读失败。
    snapshot = None
    if op.get("source") == "build_queue":
        raw_snapshot = _read_build_task_readonly(registry, instance_id)
        if raw_snapshot is _BUILD_TASK_READ_ERROR:
            # 读库失败无法确认代次/终态，保守不回收，等待下次成功读取。
            return None
        snapshot = raw_snapshot or {}
    reason = _detect_interrupted_operation_reason(
        workspace,
        registry,
        instance_id,
        op,
        task_snapshot=snapshot,
        config=config,
    )
    if reason is None:
        return None
    if snapshot and op.get("buildId") and snapshot.get("build_token") == op["buildId"]:
        if snapshot.get("status") == "success":
            return ("succeeded", None)
        if snapshot.get("status") == "cancelled":
            return ("cancelled", "构建队列任务已取消，状态已自动同步")
    return ("failed", reason)


def _reconcile_in_flight_operation(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    op: dict[str, Any] | None,
    *,
    config: Config | None = None,
) -> dict[str, Any] | None:
    """只读归一孤儿在途操作，避免崩溃后的无 finishedAt 记录永久禁用管理页按钮（BUG-1669/1718）。"""
    if not op:
        return op
    recovery = _detect_interrupted_operation_recovery(
        workspace, registry, instance_id, op, config=config
    )
    if recovery is None:
        return op
    target_status, reason = recovery
    recovered = dict(op)
    recovered.pop("pid", None)
    recovered["status"] = target_status
    recovered["finishedAt"] = str(op.get("startedAt") or now_iso())
    if reason:
        recovered["error"] = reason
    else:
        recovered.pop("error", None)
    return recovered


def _recover_stale_last_operation(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    *,
    config: Config | None = None,
) -> bool:
    """在 sync_status 写路径持久化清理孤儿在途 lastOperation（BUG-1669/1718）。"""
    row = registry.get_instance(instance_id)
    if not row:
        return False
    raw = row.get("last_operation_json")
    op = _parse_last_operation(raw)
    if not op:
        return False
    recovery = _detect_interrupted_operation_recovery(
        workspace, registry, instance_id, op, config=config
    )
    if recovery is None:
        return False
    target_status, reason = recovery
    recovered = dict(op)
    recovered.pop("pid", None)
    recovered["status"] = target_status
    recovered["finishedAt"] = now_iso()
    if reason:
        recovered["error"] = reason
    else:
        recovered.pop("error", None)
    try:
        # 条件更新：若探测期间该操作已成功/失败收尾并写入新记录，不得覆盖。
        if not registry.cas_update_last_operation(
            instance_id,
            raw if isinstance(raw, str) else None,
            recovered,
        ):
            return False
        event_msg = reason or f"构建队列任务已结束为 {target_status}，操作状态已自动同步"
        registry.add_event(instance_id, "operation_recover", event_msg)
        log.warning("实例 %s 回收孤儿在途操作：%s", instance_id, event_msg)
        return True
    except Exception:  # noqa: BLE001
        return False


__all__ = [
    "InstanceStatus",
    "has_active_build",
    "instance_status",
    "all_statuses",
    "sync_status",
    "status_counts",
]
