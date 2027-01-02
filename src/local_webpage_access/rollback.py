"""S3-01 有限回滚：把实例恢复到上一个（或指定的）留档版本（DEV-157 / issue #51 远期 / D8）。

范围声明（D8）：**只回滚镜像与生成配置（compose.yaml / Dockerfile / .env 的快照），
不回滚 ``data/``**。回滚用快照中的生成物 + 对应 ``b<build_id>`` 镜像执行 up，
随后跑实证验证与别名守卫；验证失败时补偿恢复原生成物与原镜像并重新 up。
当前 manifest 的 ``entry.start`` / ``preStart`` / ``buildHooks``，或目标版本留档的启动/构建命令
（旧镜像 CMD 里的 preStart）含迁移命令时，必须显式 ``yes=True``（CLI 即
``--yes``），否则抛 :class:`RollbackNeedsYes`。回滚后的旧代码可能与新数据库
结构不兼容，且 ``runtime.up()`` 会执行旧镜像里的迁移命令；``data/`` 不回滚，
验证失败后的镜像补偿也无法撤销这些数据库修改。

revision 语义同 S2-09：回滚是生命周期操作。manifest、回滚目标、迁移确认与
补偿现场都在持锁之后读取，成功落盘与 revision CAS 也在同一把锁内完成，
避免锁前陈旧副本或锁外 save 覆盖并发操作。指纹写入 ``rollbackBuildId``，
start/restart 在显式 rebuild 前不再按当前源码重渲染生成物。
"""

from __future__ import annotations

import contextlib
import re
from pathlib import Path
from typing import Any

import yaml

from local_webpage_access import rebuild_txn, versions
from local_webpage_access.docker_runtime import DockerRuntime
from local_webpage_access.errors import DockerError, HostingError
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.models import DesiredState, InstanceManifest, Status
from local_webpage_access.paths import Workspace
from local_webpage_access.registry.dao import Registry
from local_webpage_access.visibility_service import operation_locked

log = get_logger("rollback")

GENERATED_FILES = rebuild_txn.ALL_GENERATED_FILES

#: 启动/构建命令中的迁移命令特征（小写子串匹配）。
MIGRATION_KEYWORDS = ("alembic", "migrate", "prisma")


class RollbackNeedsYes(HostingError):
    """D8：启动/构建命令含迁移，回滚必须显式确认（CLI 用 --yes）。"""

    code = "rollback_needs_yes"


def text_has_migration(text: str | None) -> bool:
    """命令文本是否含数据库迁移类关键字（大小写不敏感）。"""
    if not text:
        return False
    blob = text.lower()
    return any(kw in blob for kw in MIGRATION_KEYWORDS)


def migration_commands_blob(manifest: InstanceManifest) -> str:
    """该版本镜像的实际启动命令、preStart 与 buildHooks 原文。"""
    parts: list[str] = []
    if manifest.entry.start:
        parts.append(manifest.entry.start)
    if manifest.preStart:
        parts.append(manifest.preStart)
    parts.extend(hook for hook in (manifest.buildHooks or []) if hook)
    return "\n".join(parts)


def prestart_has_migration(manifest: InstanceManifest) -> bool:
    """manifest 的启动/构建命令是否含数据库迁移（D8 确认门槛）。"""
    return text_has_migration(migration_commands_blob(manifest))


def _dockerfile_command_text(dockerfile: str) -> str:
    """抽出 Dockerfile 里会进镜像的 CMD/RUN/ENTRYPOINT（含续行），忽略注释。"""
    chunks: list[str] = []
    capturing = False
    for raw in dockerfile.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            capturing = False
            continue
        upper = line.upper()
        if upper.startswith(("CMD ", "RUN ", "ENTRYPOINT ")):
            chunks.append(line)
            capturing = line.endswith("\\")
            continue
        if capturing:
            chunks.append(line)
            capturing = line.endswith("\\")
    return "\n".join(chunks)


def archive_version_migration(
    workspace: Workspace,
    instance_id: str,
    build_id: int,
    manifest: InstanceManifest,
) -> None:
    """把当前 manifest 的迁移命令随该版本快照留档。"""
    versions.write_migration_archive(
        workspace,
        instance_id,
        build_id,
        migration_commands_blob(manifest),
    )


def target_version_has_migration(
    workspace: Workspace,
    instance_id: str,
    build_id: int,
) -> bool:
    """目标留档版本的启动/构建命令是否含迁移。

    合并检查显式命令留档与快照 Dockerfile 的 CMD/RUN/ENTRYPOINT，避免旧版
    不完整的命令留档遮蔽镜像里的实际迁移命令。
    """
    archived = versions.read_migration_archive(workspace, instance_id, build_id)
    if archived is None:
        return False
    text, source = archived
    if source == "dockerfile":
        return text_has_migration(_dockerfile_command_text(text))
    if text_has_migration(text):
        return True
    dockerfile = versions.build_snapshot_dir(workspace, instance_id, build_id) / "Dockerfile"
    return dockerfile.is_file() and text_has_migration(
        _dockerfile_command_text(dockerfile.read_text(encoding="utf-8"))
    )


def rollback_needs_confirmation(
    manifest: InstanceManifest | None,
    workspace: Workspace,
    instance_id: str,
    build_id: int,
) -> bool:
    """回滚到 ``build_id`` 是否必须显式确认。

    当前配置与目标版本留档命令任一含迁移即需要确认。管理页的
    ``requiresConfirm`` 与这里使用同一判断。
    """
    current = prestart_has_migration(manifest) if manifest is not None else False
    return current or target_version_has_migration(workspace, instance_id, build_id)


def _normalize_image_id(value: Any) -> str | None:
    """镜像 ID 归一化（统一入口在 versions.normalize_image_id，BUG-800/801）。"""
    return versions.normalize_image_id(value)


def _repo_latest_image_id(repo: str) -> str | None:
    """``repo:latest`` 当前实际镜像 ID（W02/H7 补偿启动前核实标签指向）。"""
    try:
        return versions.resolve_repo_image_id(repo)
    except Exception:  # noqa: BLE001 — 查询失败按未核实处理（不得视为已确认）
        return None


def select_rollback_target(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    *,
    exclude_build_id: int | None = None,
    exclude_image_id: str | None = None,
) -> dict[str, Any] | None:
    """最近一个可回滚版本：验证通过后留档、快照齐全且镜像仍在。

    资格见 :func:`versions.is_rollback_candidate`（``status=success`` 且已写入
    镜像引用）。镜像构建成功但部署验证失败的行没有这份资格。
    ``exclude_build_id`` 用于 daemon 自愈——排除触发本次失败的构建本身。
    ``exclude_image_id`` 用于手动回滚（未指定 ``--to``）——排除当前在用的镜像，
    否则当前版本本身会被当作“上一可用版本”选中，回滚等于原地重部署。
    """
    in_use = _normalize_image_id(exclude_image_id)
    for row in registry.list_builds(instance_id, limit=100):
        if int(row["id"]) == exclude_build_id:
            continue
        if in_use and _normalize_image_id(row.get("image_id")) == in_use:
            continue
        if not versions.is_rollback_candidate(row):
            continue
        if not versions.snapshot_complete(workspace, instance_id, int(row["id"])):
            continue
        if not versions.image_exists(str(row["image_ref"])):
            continue
        return dict(row)
    return None


def _read_generated(docker_dir: Path) -> dict[str, bytes | None]:
    """内存暂存生成物及可选 helper（None=不存在），供回滚失败时无损恢复。"""
    out: dict[str, bytes | None] = {}
    for name in GENERATED_FILES:
        path = docker_dir / name
        out[name] = path.read_bytes() if path.is_file() else None
    return out


def _align_restored_host_port(env_path: Path, host_port: int | None) -> None:
    """快照 .env 可能含历史 HOST_PORT；容器必须继续监听当前已分配端口。"""
    if host_port is None:
        return
    line = f"HOST_PORT={int(host_port)}"
    if not env_path.is_file():
        env_path.write_text(line + "\n", encoding="utf-8")
        return
    text = env_path.read_text(encoding="utf-8")
    if re.search(r"(?m)^HOST_PORT=", text):
        text = re.sub(r"(?m)^HOST_PORT=.*$", line, text)
    else:
        text = text.rstrip("\n") + "\n" + line + "\n"
    env_path.write_text(text, encoding="utf-8")


def _generated_matches(docker_dir: Path, expected: dict[str, bytes | None]) -> bool:
    """磁盘上的三件生成物是否与补偿前暂存的原内容一致。"""
    for name, content in expected.items():
        path = docker_dir / name
        if content is None:
            if path.exists():
                return False
            continue
        if not path.is_file() or path.read_bytes() != content:
            return False
    return True


def _write_generated(docker_dir: Path, data: dict[str, bytes | None]) -> None:
    docker_dir.mkdir(parents=True, exist_ok=True)
    for name, content in data.items():
        path = docker_dir / name
        if content is None:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
        else:
            path.write_bytes(content)


_ROLLBACK_RESERVATION_REASON = "version rollback in progress"


def _validate_restored_compose_loopback(
    workspace: Workspace,
    config: Any,
    instance_id: str,
    *,
    files: dict[str, bytes | None] | None = None,
) -> None:
    """新模型回滚前校验恢复的 compose 端口发布只绑定回环地址。

    历史快照可能含 ``0.0.0.0`` 或通配 ``${HOST_PORT}:${INTERNAL_PORT}`` 发布；
    直接 ``up`` 会让应用后端重新暴露到局域网/公网，必须 fail-closed。
    """
    from local_webpage_access.visibility_runtime import (
        compose_publish_bind,
        uses_visibility_model,
    )

    if not uses_visibility_model(config):
        return
    required = compose_publish_bind(config)
    if required != "127.0.0.1":
        raise HostingError(
            f"新模型容器发布只允许绑定 127.0.0.1，当前解析为 {required!r}",
            instance_id=instance_id,
        )
    if files is not None and "compose.yaml" in files:
        raw = files.get("compose.yaml")
    else:
        path = workspace.app_compose_path(instance_id)
        raw = path.read_bytes() if path.is_file() else None
    if raw is None:
        raise HostingError("恢复后的 compose.yaml 缺失，无法确认回环发布约束", instance_id=instance_id)
    try:
        doc = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as exc:
        raise HostingError(
            f"恢复后的 compose.yaml 无法解析：{exc}", instance_id=instance_id
        ) from exc
    services = doc.get("services") if isinstance(doc, dict) else None
    if not isinstance(services, dict) or not services:
        raise HostingError("恢复后的 compose.yaml 缺少 services", instance_id=instance_id)
    checked = 0
    for svc_name, svc in services.items():
        if not isinstance(svc, dict) or "ports" not in svc:
            continue
        ports = svc.get("ports") or []
        if not isinstance(ports, list):
            raise HostingError(
                f"恢复后的 compose.yaml 服务 {svc_name} ports 格式异常",
                instance_id=instance_id,
            )
        for item in ports:
            checked += 1
            text = str(item).strip().strip('"').strip("'")
            if text.startswith("[") and "]" in text:
                host_part = text[1 : text.index("]")]
                ok = host_part == required
            else:
                host_part = text.split(":", 1)[0] if text.count(":") >= 2 else ""
                ok = host_part == required
            if not ok:
                raise HostingError(
                    f"恢复后的 compose.yaml 服务 {svc_name} 端口发布 {text!r} "
                    f"未绑定 {required}，拒绝拉起旧版本",
                    instance_id=instance_id,
                )
    if checked == 0:
        raise HostingError(
            "恢复后的 compose.yaml 未声明端口发布，无法确认新模型回环约束",
            instance_id=instance_id,
        )


def _sync_visibility_routes_after_rollback(
    workspace: Workspace, config: Any, registry: Registry, instance_id: str
) -> None:
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        return
    from local_webpage_access.static_gateway import StaticGateway

    static = StaticGateway(workspace, config)
    if static.detect_backend() == "caddy":
        from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

        route_result = StaticVisibilityGateway(workspace, config).sync_workspace_routes()
        if not route_result.get("ok") or route_result.get("status") != "verified":
            raise HostingError(
                f"回滚后的可见范围路由未通过核实：{route_result}",
                instance_id=instance_id,
            )
    else:
        # builtin 后端无 Caddy 路由可同步，只按新状态刷新清单文件；
        # 不能调用仅支持 Caddy 的 sync_workspace_routes 导致回滚必败。
        from local_webpage_access.visibility_routes import refresh_workspace_route_manifest

        refresh_workspace_route_manifest(workspace, config, registry)


_ROLLBACK_ROUTE_ISOLATION_STAGE = "rollback_compensation_isolation"


def _set_rollback_route_isolation_marker(
    workspace: Workspace, instance_id: str, host_port: int | None, *, present: bool
) -> None:
    """在统一网关锁内写入/移除回滚补偿期的转发隔离标记（保留其他待撤回项）。"""
    from local_webpage_access.logging import now_iso
    from local_webpage_access.static_gateway import _gateway_mutation_lock
    from local_webpage_access.visibility_apply import _write_state, read_apply_state_strict

    with _gateway_mutation_lock(workspace):
        state = read_apply_state_strict(workspace) or {}
        raw = state.get("pending_route_withdrawals")
        entries = [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        kept = [
            item
            for item in entries
            if not (
                item.get("stage") == _ROLLBACK_ROUTE_ISOLATION_STAGE
                and str(item.get("instance_id") or "") == instance_id
                and item.get("host_port") == host_port
            )
        ]
        if present:
            kept.append(
                {
                    "instance_id": instance_id,
                    "host_port": int(host_port) if host_port else None,
                    "root": None,
                    "previous_static_enabled": False,
                    "previous_host_port": None,
                    "stage": _ROLLBACK_ROUTE_ISOLATION_STAGE,
                    "marked_at": now_iso(),
                }
            )
        if kept == entries and state.get("stage") != _ROLLBACK_ROUTE_ISOLATION_STAGE:
            if not present:
                return
        if kept:
            state["pending_route_withdrawals"] = kept
            last = kept[-1]
            state["pending_instance_id"] = last.get("instance_id")
            state["pending_host_port"] = last.get("host_port")
            state["pending_previous_static_enabled"] = bool(
                last.get("previous_static_enabled", False)
            )
            state["pending_previous_host_port"] = last.get("previous_host_port")
        else:
            state.pop("pending_route_withdrawals", None)
            for key in (
                "pending_instance_id",
                "pending_host_port",
                "pending_previous_static_enabled",
                "pending_previous_host_port",
            ):
                state.pop(key, None)
        state["updated_at"] = now_iso()
        _write_state(workspace, state)


def _verify_rollback_route_isolation(
    workspace: Workspace, instance_id: str, host_port: int | None
) -> tuple[bool, str]:
    """核实补偿期转发隔离：标记仍在且已应用路由不含该实例目标端口。"""
    try:
        from local_webpage_access.visibility_apply import read_apply_state_strict
        from local_webpage_access.visibility_routes import RoutePlan

        state = read_apply_state_strict(workspace) or {}
        raw = state.get("pending_route_withdrawals")
        entries = [dict(item) for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
        marker = any(
            item.get("stage") == _ROLLBACK_ROUTE_ISOLATION_STAGE
            and str(item.get("instance_id") or "") == instance_id
            and item.get("host_port") == (int(host_port) if host_port else None)
            for item in entries
        )
        if not marker:
            return False, "缺少回滚补偿转发隔离记录"
        applied_raw = state.get("applied_plan")
        if isinstance(applied_raw, dict):
            plan = RoutePlan.from_dict(applied_raw)
            for route in plan.routes:
                if route.scope == "management" or str(route.instance_id or "") != instance_id:
                    continue
                route_port = (
                    int(route.upstream_port)
                    if route.serve == "proxy" and route.upstream_port is not None
                    else int(route.listen_port)
                )
                if host_port is None or route_port == int(host_port):
                    return False, f"已应用路由仍指向实例 {instance_id} 端口 {route_port}"
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _isolate_visibility_routes_for_compensation(
    workspace: Workspace, config: Any, registry: Registry, instance_id: str, host_port: int | None
) -> tuple[bool, str]:
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        return True, ""
    try:
        _set_rollback_route_isolation_marker(workspace, instance_id, host_port, present=True)
        from local_webpage_access.static_gateway import StaticGateway

        gateway = StaticGateway(workspace, config)
        if gateway.detect_backend() == "caddy":
            gateway.reapply_visibility_routes()
        return _verify_rollback_route_isolation(workspace, instance_id, host_port)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _restore_visibility_routes_for_compensation(
    workspace: Workspace, config: Any, registry: Registry, instance_id: str, host_port: int | None
) -> tuple[bool, str]:
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if not uses_visibility_model(config):
        _sync_visibility_routes_after_rollback(workspace, config, registry, instance_id)
        return True, ""
    try:
        _set_rollback_route_isolation_marker(workspace, instance_id, host_port, present=False)
        _sync_visibility_routes_after_rollback(workspace, config, registry, instance_id)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        # 恢复失败时重新确保隔离保持，绝不让路由在未核实情况下指向旧端口。
        iso_ok, iso_detail = _isolate_visibility_routes_for_compensation(
            workspace, config, registry, instance_id, host_port
        )
        message = f"原版本恢复后的可见范围路由同步失败：{exc}"
        if not iso_ok:
            message += f"；隔离复核失败：{iso_detail}"
        return False, message


def _stop_compensation_container_and_verify_isolation(
    runtime: Any,
    workspace: Workspace,
    config: Any,
    registry: Registry,
    instance_id: str,
    host_port: int | None,
    residual: list[str],
) -> tuple[bool, bool]:
    """验证失败/异常时停下补偿容器并核实路由隔离；返回 (已确认停止, 隔离核实通过)。"""
    stop_error = ""
    try:
        runtime.down(instance_id)
    except Exception as exc:  # noqa: BLE001
        stop_error = str(exc)
        residual.append(f"补偿容器停止失败：{exc}")
    running_known: bool | None = None
    checker = getattr(runtime, "is_running", None)
    if callable(checker):
        try:
            value = checker(instance_id)
            if isinstance(value, bool):
                running_known = value
        except Exception:  # noqa: BLE001
            running_known = None
    stopped = not stop_error and running_known is False
    if not stopped:
        residual.append("补偿容器未确认停止，保留实际容器身份与风险")
    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        iso_ok, iso_detail = _verify_rollback_route_isolation(
            workspace, instance_id, host_port
        )
        if not iso_ok:
            residual.append(f"补偿失败后转发隔离未核实：{iso_detail}")
    else:
        iso_ok = True
    return stopped, iso_ok


def _cleanup_rollback_reservations(
    registry: Registry,
    instance_id: str,
    previous_rows: list[dict[str, Any]],
    *,
    outcome: str,
    restored: bool = True,
    previous_complete: bool = True,
    workspace: Any | None = None,
    config: Any | None = None,
) -> None:
    """清理回滚期间写入的临时保留，并恢复此前已有保留的原因/用途。

    fail-closed：补偿未恢复原版本，或此前保留快照读取失败时，不得释放任何
    临时保留；释放无前序记录的临时保留时也必须带工作区上下文，由存储层重新
    核对有效授权、生效路由与实际监听，不能伪造 ``verified_clear``。
    """
    if not restored or not previous_complete:
        return
    from local_webpage_access.visibility_store import (
        active_reservations,
        release_reservation,
        reserve_resource,
    )

    try:
        rows = active_reservations(registry)
    except Exception:  # noqa: BLE001 — 清理失败不遮蔽回滚主结果
        return
    previous = {
        (
            int(r.get("port") or 0),
            str(r.get("address_family") or "ipv4"),
            str(r.get("listen_host") or ""),
            str(r.get("alias") or ""),
        ): r
        for r in previous_rows
    }
    for row in rows:
        if row.get("instance_id") != instance_id:
            continue
        if row.get("reason") != _ROLLBACK_RESERVATION_REASON:
            continue
        key = (
            int(row.get("port") or 0),
            str(row.get("address_family") or "ipv4"),
            str(row.get("listen_host") or ""),
            str(row.get("alias") or ""),
        )
        prev = previous.get(key)
        if prev is not None:
            with contextlib.suppress(Exception):
                reserve_resource(
                    registry,
                    port=key[0],
                    address_family=key[1],
                    listen_host=key[2],
                    alias=(prev.get("alias") or None),
                    instance_id=instance_id,
                    instance_identity=row.get("instance_identity"),
                    purpose=str(prev.get("purpose") or "public"),
                    reason=str(prev.get("reason") or "active reservation"),
                    workspace_id=row.get("workspace_id"),
                )
        else:
            with contextlib.suppress(Exception):
                release_reservation(
                    registry,
                    port=key[0],
                    address_family=key[1],
                    listen_host=key[2],
                    alias=(row.get("alias") or None),
                    verified_clear=True,
                    confirmed_by="rollback",
                    release_reason=f"version rollback {outcome} cleanup",
                    release_evidence={
                        "active_connections": 0,
                        "backend_clear": True,
                        "external_mapping": "confirmed_removed",
                    },
                    workspace=workspace,
                    config=config,
                )


def _validate_target(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    to_build_id: int,
) -> dict[str, Any]:
    row = next(
        (r for r in registry.list_builds(instance_id, limit=200) if int(r["id"]) == to_build_id),
        None,
    )
    if row is None:
        raise HostingError(
            f"实例 {instance_id} 不存在构建 #{to_build_id}，无法回滚", instance_id=instance_id
        )
    if not versions.is_rollback_candidate(row):
        if row.get("status") == "success":
            # 产物列被 GC 置空（BUG-802）或 S3-01 之前的老行
            raise HostingError(
                f"实例 {instance_id} 构建 #{to_build_id} 的镜像留档已被 GC 清理，"
                "无法回滚（可调大 imageRetention 后重建留档）",
                instance_id=instance_id,
            )
        raise HostingError(
            f"实例 {instance_id} 构建 #{to_build_id} 不是成功构建（status={row.get('status')}），"
            "没有可回滚的镜像留档",
            instance_id=instance_id,
        )
    if not versions.snapshot_complete(workspace, instance_id, to_build_id):
        raise HostingError(
            f"实例 {instance_id} 构建 #{to_build_id} 的生成物快照缺失或不完整，无法回滚",
            instance_id=instance_id,
        )
    if not versions.image_exists(str(row["image_ref"])):
        raise HostingError(
            f"实例 {instance_id} 构建 #{to_build_id} 的镜像 {row['image_ref']} 已被清理，"
            "无法回滚（可调大 imageRetention 后重建留档）",
            instance_id=instance_id,
        )
    return dict(row)


@operation_locked
def rollback_instance(
    workspace: Workspace,
    config: Any,
    registry: Registry,
    instance_id: str,
    *,
    to_build_id: int | None = None,
    yes: bool = False,
    expected_revision: int | None = None,
    expected_desired_state: str | None = None,
    source: str = "cli",
    run_alias_guard: bool = True,
) -> InstanceManifest:
    """把容器实例回滚到指定（或上一个可用）留档版本；返回更新后的 manifest。

    D8：只回滚镜像与生成配置，不动 ``data/``；preStart/buildHooks 含迁移命令时
    必须 ``yes=True``。验证失败时补偿恢复原版本并抛 :class:`HostingError`。
    """
    from local_webpage_access import hosting as hosting_mod
    from local_webpage_access.lifecycle import _ensure_revision_locked, instance_lock

    DockerRuntime.ensure_available()
    runtime = DockerRuntime(workspace, registry)
    started_at = now_iso()
    docker_dir = workspace.app_docker(instance_id)
    # BUG-799：停机成功后的任何失败（快照恢复失败 / docker tag 失败 / up 失败 /
    # 验证失败）都必须补偿拉回原版本——不能按「现场未被改写」收尾，否则容器
    # 已停、无人拉起，服务中断且文案误导。补偿各步对未改写的现场幂等。
    stopped = False

    def _record(status: str, *, error: str | None = None) -> None:
        operation = {
            "kind": "rollback",
            "status": status,
            "toBuildId": target_id,
            "startedAt": started_at,
            "finishedAt": now_iso(),
            "source": source,
        }
        if error:
            operation["error"] = error[:500]
        with contextlib.suppress(Exception):
            registry.update_last_operation(instance_id, operation)
        manifest.lastOperation = operation
        if error:
            manifest.lastError = error[:500]
        with contextlib.suppress(Exception):
            manifest.save(workspace.app_manifest_path(instance_id))

    with instance_lock(workspace, instance_id):
        # 锁前读到的 manifest / 目标 / 补偿现场会盖掉等锁期间已完成的配置或回滚。
        manifest = InstanceManifest.load(workspace.app_manifest_path(instance_id))
        if str(manifest.id) != str(instance_id):
            from local_webpage_access.errors import LifecycleError

            raise LifecycleError(
                f"实例身份不一致（请求 {instance_id}，manifest.id={manifest.id}），已拒绝回滚",
                code="instance_identity_mismatch",
                instance_id=instance_id,
            )
        if expected_desired_state is not None:
            from local_webpage_access.errors import LifecycleError

            expected_desired = str(expected_desired_state).strip().lower()
            actual_desired = str(
                getattr(manifest.desiredState, "value", manifest.desiredState)
            ).strip().lower()
            if actual_desired != expected_desired:
                raise LifecycleError(
                    f"实例 {instance_id} 运行状态已变化（期望 desiredState={expected_desired}，"
                    f"当前 {actual_desired}），操作被拒绝；请刷新后重试",
                    code="state_conflict",
                    instance_id=instance_id,
                    expected=expected_desired,
                    actual=actual_desired,
                )
        if manifest.runtime.value != "docker-compose" or manifest.container is None:
            raise HostingError(
                f"实例 {instance_id} 不是容器实例（runtime={manifest.runtime.value}），无法回滚镜像版本",
                instance_id=instance_id,
                runtime=manifest.runtime.value,
            )
        if to_build_id is None:
            in_use_image = (registry.get_container(instance_id) or {}).get(
                "image_id"
            ) or manifest.container.imageId
            target = select_rollback_target(
                workspace, registry, instance_id, exclude_image_id=in_use_image
            )
            if target is None:
                raise HostingError(
                    f"实例 {instance_id} 没有可回滚的留档版本（需要成功构建 + 镜像仍在 + 快照齐全）",
                    instance_id=instance_id,
                )
        else:
            target = _validate_target(workspace, registry, instance_id, to_build_id)
        target_id = int(target["id"])
        target_ref = str(target["image_ref"])
        repo = rebuild_txn.image_repo(manifest)
        current_migration = prestart_has_migration(manifest)
        target_migration = target_version_has_migration(workspace, instance_id, target_id)
        if (current_migration or target_migration) and not yes:
            parts: list[str] = []
            if current_migration:
                parts.append("当前启动/构建命令")
            if target_migration:
                parts.append(f"目标构建 #{target_id} 留档的启动或构建命令")
            raise RollbackNeedsYes(
                f"实例 {instance_id} 的{'、'.join(parts)}含数据库迁移命令：回滚只还原镜像与"
                "生成配置，不回滚 data/。启动旧镜像可能执行其中的迁移命令，"
                "验证失败后的镜像补偿也无法撤销数据库修改；旧版本代码可能无法兼容当前数据库结构。"
                "如确认继续，请显式加 --yes（管理页勾选「我已了解风险」）",
                instance_id=instance_id,
            )
        _ensure_revision_locked(registry, instance_id, expected_revision)
        observed_revision = registry.get_revision(instance_id)
        # M18：乐观并发 CAS 必须在任何破坏性副作用（停机/恢复快照/打 tag/up/
        # manifest 落盘/撤回保留写入）之前完成；CAS 冲突时现场保持原样。
        if observed_revision is not None:
            from local_webpage_access.errors import LifecycleError, RegistryError

            try:
                registry.cas_increment_revision(instance_id, observed_revision)
            except RegistryError as exc:
                if exc.code == "revision_conflict":
                    raise LifecycleError(
                        f"实例 {instance_id} 已被其他通道更新（revision 冲突）",
                        code="revision_conflict",
                        instance_id=instance_id,
                    ) from exc
                raise
        # W02.05：版本回滚会重启容器并重放旧生成物；先持久化撤回意图/端口别名保留，
        # 防止切换/窗口期旧入口目标被复用（撤回优先，失败恢复也不丢审计）。
        from local_webpage_access.visibility_runtime import uses_visibility_model
        from local_webpage_access.visibility_service import (
            create_restored_authorization_context,
            verify_workspace_host,
        )
        from local_webpage_access.visibility_store import (
            active_reservations,
            current_host_identity,
            get_instance_state,
            get_workspace_host_identity,
            list_grants,
            reserve_alias_retraction,
            reserve_public_retraction,
        )

        previous_reservations: list[dict[str, Any]] = []
        previous_reservations_ok = True
        if uses_visibility_model(config):
            try:
                previous_reservations = [
                    dict(row)
                    for row in active_reservations(registry)
                    if row.get("instance_id") == instance_id
                ]
            except Exception:  # noqa: BLE001 — 无法留存前序保留时不得在清理阶段误删
                previous_reservations_ok = False
            host_check = verify_workspace_host(registry, workspace=workspace, config=config)
            state_vis = get_instance_state(registry, instance_id)
            if host_check.get("restored") and state_vis:
                create_restored_authorization_context(
                    registry,
                    instance_id,
                    source_identity=state_vis.get("source_identity"),
                    snapshot={"public": bool(host_check.get("suspended"))},
                    default_private=list(state_vis.get("private_scope") or []),
                    workspace_id=state_vis.get("workspace_id"),
                    host_identity=current_host_identity(),
                    stored_host_identity=get_workspace_host_identity(registry),
                )
                state_vis = get_instance_state(registry, instance_id)
            if state_vis and state_vis.get("state") == "active":
                for grant in list_grants(registry, instance_id=instance_id):
                    if grant.get("scope") == "public" and grant.get("status") in (
                        "pending",
                        "active",
                        "revoking",
                    ):
                        reserve_public_retraction(
                            registry,
                            instance_id,
                            mode=grant.get("public_mode"),
                            address_family=grant.get("address_family") or "ipv4",
                            listen_host=grant.get("listen_host") or "",
                            listen_port=int(grant.get("listen_port") or 0),
                            reason="version rollback in progress",
                        )
                alias_name = None
                if manifest.static is not None and manifest.static.routeMode == "name":
                    alias_name = manifest.static.routeHost
                elif manifest.container is not None and manifest.container.routeMode == "name":
                    alias_name = manifest.container.routeHost
                if alias_name:
                    reserve_alias_retraction(
                        registry,
                        instance_id,
                        str(alias_name),
                        reason="version rollback in progress",
                    )
        current_files = _read_generated(docker_dir)
        current_image = manifest.container.imageId
        if not current_image:
            with contextlib.suppress(Exception):
                current_image = runtime.image_id(instance_id)
        host_port = manifest.container.hostPort
        try:
            hosting_mod.stop_or_abort(runtime, instance_id, purpose="回滚")
            stopped = True
            if not versions.restore_config_snapshot(workspace, instance_id, target_id):
                raise HostingError(
                    f"实例 {instance_id} 构建 #{target_id} 的生成物快照缺失，回滚中止",
                    instance_id=instance_id,
                )
            _align_restored_host_port(workspace.app_env_path(instance_id), host_port)
            _validate_restored_compose_loopback(workspace, config, instance_id)
            # 目标镜像打回 :latest，compose up 直接使用留档镜像，不再构建
            rebuild_txn.tag_image(target_ref, f"{repo}:{rebuild_txn.LATEST_TAG}")
            runtime.up(instance_id)
            _sync_visibility_routes_after_rollback(workspace, config, registry, instance_id)
            verification = hosting_mod._evaluate_container_verification(
                host_port, manifest, workspace, registry, instance_id
            )
            if verification["overall_status"] == "failed":
                detail = verification.get("error", "必选探针未通过")
                raise HostingError(
                    f"回滚后验证失败（host_port={host_port}）：{detail}",
                    instance_id=instance_id,
                )
        except Exception as exc:
            if stopped:
                # 补偿：down → 恢复原生成物 → 原镜像打回 latest → up → 恢复原版本。
                # 停机后、改写前的失败同样适用：文件重写为原内容、latest 本就指向
                # 原镜像（重打一次无害），最终 up 把原版本拉回服务。
                residual: list[str] = []
                files_restored = False
                image_retagged = False
                compensated_up = False
                with contextlib.suppress(Exception):
                    runtime.down(instance_id)
                try:
                    _write_generated(docker_dir, current_files)
                    files_restored = _generated_matches(docker_dir, current_files)
                    if not files_restored:
                        residual.append("生成物恢复后与原内容不一致")
                except OSError as wexc:  # noqa: PERF203
                    residual.append(f"生成物恢复失败：{wexc}")
                if current_image:
                    try:
                        rebuild_txn.tag_image(current_image, f"{repo}:{rebuild_txn.LATEST_TAG}")
                        image_retagged = True
                    except DockerError as texc:
                        residual.append(f"原镜像打回 latest 失败：{texc}")
                else:
                    residual.append("缺少原镜像 ID，无法确认镜像已恢复")
                # W02/H7：补偿启动前必须核实原镜像身份、生成物与运行参数。
                # 任一项不满足就不启动（避免把仍占用 latest 的故障目标版本再拉起来）。
                restart_args_ok = False
                if not files_restored:
                    if not any("生成物" in item for item in residual):
                        residual.append("生成物未确认恢复，拒绝补偿启动")
                elif not current_image:
                    residual.append("缺少原镜像 ID，拒绝补偿启动")
                elif not image_retagged:
                    # tag 失败或 latest 指向不符时，image_retagged 已为 False；
                    # 绝不在标签未确认时启动（否则可能拉起仍占用 latest 的故障版本）。
                    if not any("latest" in item or "原镜像" in item for item in residual):
                        residual.append("原镜像未确认打回 latest，拒绝补偿启动")
                else:
                    try:
                        if not versions.image_exists(current_image):
                            residual.append("原镜像不存在，拒绝补偿启动")
                        else:
                            latest_actual = _normalize_image_id(
                                _repo_latest_image_id(repo)
                            )
                            if latest_actual != _normalize_image_id(current_image):
                                residual.append(
                                    "原镜像未确认打回 latest（latest 指向不一致），拒绝补偿启动"
                                )
                            else:
                                if uses_visibility_model(config):
                                    _validate_restored_compose_loopback(
                                        workspace,
                                        config,
                                        instance_id,
                                        files=current_files,
                                    )
                                restart_args_ok = True
                    except Exception as pre_exc:  # noqa: BLE001
                        residual.append(f"补偿启动前核实失败，拒绝启动：{pre_exc}")
                # W02/R03：补偿启动前先隔离原有转发，防止未核实版本继续接收流量。
                route_isolated, route_isolation_detail = (
                    _isolate_visibility_routes_for_compensation(
                        workspace, config, registry, instance_id, host_port
                    )
                )
                if not route_isolated:
                    residual.append(f"原有转发未确认隔离：{route_isolation_detail}")
                if restart_args_ok and route_isolated:
                    try:
                        runtime.up(instance_id)
                        compensated_up = True
                    except Exception as upexc:  # noqa: BLE001
                        residual.append(f"原版本重新拉起失败：{upexc}")
                # 启动后核实镜像身份与健康，核实通过前绝不恢复可见范围路由/流量。
                route_synced = False
                restored = False
                observed_cid = None
                observed_image = None
                service_recovered = False
                image_id_matches = False
                keep_container_identity = False
                if compensated_up:
                    with contextlib.suppress(Exception):
                        observed_cid = runtime.container_id(instance_id)
                    with contextlib.suppress(Exception):
                        observed_image = runtime.image_id(instance_id)
                    observed_norm = _normalize_image_id(observed_image)
                    original_norm = _normalize_image_id(current_image)
                    image_id_matches = (
                        original_norm is not None and observed_norm == original_norm
                    )
                    if not image_id_matches:
                        residual.append(
                            "观测到的镜像与原镜像不一致，不能视为已恢复原版本"
                        )
                        # 隔离错误版本：停止错误容器并核实停止与转发隔离。
                        stopped_ok, _isolation_ok = (
                            _stop_compensation_container_and_verify_isolation(
                                runtime,
                                workspace,
                                config,
                                registry,
                                instance_id,
                                host_port,
                                residual,
                            )
                        )
                        if not stopped_ok:
                            keep_container_identity = True
                    else:
                        try:
                            compensation_verification = (
                                hosting_mod._evaluate_container_verification(
                                    host_port,
                                    manifest,
                                    workspace,
                                    registry,
                                    instance_id,
                                )
                            )
                            service_recovered = (
                                compensation_verification.get("overall_status")
                                != "failed"
                            )
                        except Exception as excv:  # noqa: BLE001 — 验证异常按未恢复处理
                            residual.append(f"原版本恢复验证异常：{excv}")
                            service_recovered = False
                        if not service_recovered:
                            residual.append(
                                "原版本拉起后验证未通过（服务未确认恢复）"
                            )
                            # W02/R03：验证失败或异常必须停下补偿容器并核实路由隔离。
                            stopped_ok, _isolation_ok = (
                                _stop_compensation_container_and_verify_isolation(
                                    runtime,
                                    workspace,
                                    config,
                                    registry,
                                    instance_id,
                                    host_port,
                                    residual,
                                )
                            )
                            if not stopped_ok:
                                keep_container_identity = True
                        elif not image_retagged:
                            if not any("镜像" in item for item in residual):
                                residual.append("原镜像未确认打回 latest")
                        elif (
                            service_recovered
                            and files_restored
                            and image_retagged
                            and image_id_matches
                        ):
                            # 只有镜像身份与健康都核实通过后才恢复路由流量。
                            route_ok, route_detail = (
                                _restore_visibility_routes_for_compensation(
                                    workspace,
                                    config,
                                    registry,
                                    instance_id,
                                    host_port,
                                )
                            )
                            if route_ok:
                                route_synced = True
                            else:
                                residual.append(route_detail)
                                keep_container_identity = True
                    if (
                        service_recovered
                        and files_restored
                        and image_retagged
                        and image_id_matches
                        and route_synced
                    ):
                        if observed_cid:
                            manifest.container.containerId = observed_cid
                        if observed_image:
                            manifest.container.imageId = observed_image
                        manifest.status = Status.RUNNING
                        manifest.desiredState = DesiredState.RUNNING
                        restored = True
                    else:
                        # 补偿失败：停止已核实则清 containerId 防误 start（BUG-300）；
                        # 未确认停止或路由隔离失败时保留实际身份与风险，绝不假装已清理。
                        if keep_container_identity:
                            if observed_cid:
                                manifest.container.containerId = observed_cid
                            if observed_image:
                                manifest.container.imageId = observed_image
                        else:
                            manifest.container.containerId = None
                        manifest.status = Status.FAILED
                        manifest.desiredState = DesiredState.RUNNING
                else:
                    manifest.container.containerId = None
                    manifest.status = Status.FAILED
                    manifest.desiredState = DesiredState.RUNNING
                suffix = "" if not residual else "；补偿残留：" + "；".join(residual)
                if residual:
                    with contextlib.suppress(Exception):
                        registry.add_event(
                            instance_id,
                            "rollback_failed",
                            f"回滚验证失败且补偿存在残留：{'；'.join(residual)}",
                        )
                _record("failed", error=str(exc))
                with contextlib.suppress(Exception):
                    registry.upsert_from_manifest(manifest)
                    registry.update_status(
                        instance_id,
                        manifest.status.value,
                        desired_state=DesiredState.RUNNING.value,
                    )
                _cleanup_rollback_reservations(
                    registry,
                    instance_id,
                    previous_reservations,
                    outcome="failed",
                    restored=restored,
                    previous_complete=previous_reservations_ok,
                    workspace=workspace,
                    config=config,
                )
                outcome = "已恢复原版本" if restored else "未能恢复原版本"
                raise HostingError(
                    f"实例 {instance_id} 回滚到构建 #{target_id} 失败：{exc}，{outcome}{suffix}",
                    instance_id=instance_id,
                ) from exc
            # 停机失败：现场未被改写，旧容器仍在服务，当前版本未受影响
            _record("failed", error=str(exc))
            _cleanup_rollback_reservations(
                registry,
                instance_id,
                previous_reservations,
                outcome="failed",
                restored=True,
                previous_complete=previous_reservations_ok,
                workspace=workspace,
                config=config,
            )
            raise

        # 成功落盘必须在锁内：锁外 save 会覆盖并发 stop 写下的 STOPPED。
        with contextlib.suppress(Exception):
            cid = runtime.container_id(instance_id)
            if cid:
                manifest.container.containerId = cid
        observed_image = None
        with contextlib.suppress(Exception):
            observed_image = runtime.image_id(instance_id)
        manifest.container.imageId = observed_image or target.get("image_id")
        manifest.status = Status.RUNNING
        manifest.desiredState = DesiredState.RUNNING
        manifest.lastError = None
        try:
            from local_webpage_access.lifecycle import _compute_deployment_fingerprints

            fps = _compute_deployment_fingerprints(workspace, manifest)
            fps["rollbackBuildId"] = target_id
            manifest.deploymentFingerprints = fps
        except Exception:  # noqa: BLE001 — 指纹失败仍钉住，避免 start 按当前源码重建
            log.debug("实例 %s 回滚后指纹计算失败，仅写入 rollbackBuildId", instance_id)
            prev = dict(manifest.deploymentFingerprints or {})
            prev["rollbackBuildId"] = target_id
            manifest.deploymentFingerprints = prev
        manifest.touch()
        manifest.save(workspace.app_manifest_path(instance_id))
        registry.upsert_from_manifest(manifest)
        registry.update_status(
            instance_id, Status.RUNNING.value, desired_state=DesiredState.RUNNING.value,
            clear_last_error=True,
        )
        registry.record_started(instance_id)
        _record("succeeded")
        _cleanup_rollback_reservations(
            registry,
            instance_id,
            previous_reservations,
            outcome="succeeded",
            restored=True,
            previous_complete=previous_reservations_ok,
            workspace=workspace,
            config=config,
        )
        registry.add_event(
            instance_id,
            "rollback",
            f"已回滚到构建 #{target_id}（镜像 {target_ref}，源码哈希 "
            f"{(target.get('source_hash') or '?')[:12]}）；data/ 未回滚",
        )
        if run_alias_guard:
            from local_webpage_access.path_alias import maybe_verify_alias_after_start

            alias_fragment_preexisting = workspace.app_alias_config(instance_id).is_file()
            maybe_verify_alias_after_start(
                workspace,
                config,
                registry,
                instance_id,
                manifest,
                alias_fragment_preexisting=alias_fragment_preexisting,
            )
            with contextlib.suppress(Exception):
                manifest.save(workspace.app_manifest_path(instance_id))
    return manifest


__all__ = [
    "RollbackNeedsYes",
    "MIGRATION_KEYWORDS",
    "text_has_migration",
    "migration_commands_blob",
    "prestart_has_migration",
    "archive_version_migration",
    "target_version_has_migration",
    "rollback_needs_confirmation",
    "select_rollback_target",
    "rollback_instance",
]
