"""实例生命周期编排（WBS-17）。

统一静态实例与容器实例的 ``start`` / ``stop`` / ``restart`` / ``rebuild`` /
``remove`` 操作，并负责：

* ``desiredState`` 与用户操作保持一致（WBS-17.06）；
* 所有生命周期动作写入 events（WBS-17.11）；
* 同一实例的并发操作用文件锁串行化（WBS-17.12），避免孤儿进程 / 端口冲突；
* ``status`` 的观测与回写（WBS-17.07），见 :func:`observe_status`。

设计参考：V1 设计说明 §8.1（desiredState 与 status）、§14（共享静态托管）。
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from local_webpage_access.config import Config
from local_webpage_access.errors import DataNonemptyError, InstanceLockBusyError, LifecycleError, LwaError
from local_webpage_access.file_lock import (
    ensure_lockable,
    release_exclusive,
    try_acquire_exclusive,
    write_lock_payload,
)
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.models import InstanceManifest, Status
from local_webpage_access.paths import Workspace
from local_webpage_access.registry import Registry
from local_webpage_access.security import is_os_metadata_name
from local_webpage_access.visibility_service import operation_locked

log = get_logger("lifecycle")

_LOCK_TIMEOUT = 30.0  # 实例级锁默认等待上限（秒）
# 进程崩溃未释放锁时的兜底观测阈值（心跳超时提示）；互斥本身由 file_lock 保证。
_STALE_LOCK_SECONDS = 1800.0
# 心跳刷新间隔：明显小于 _STALE_LOCK_SECONDS，确保长耗时 rebuild/build
# 期间锁不会被误判陈旧（BUG-046）。取 staleness 的 1/3 且上限 300s。
_LOCK_HEARTBEAT_INTERVAL = min(_STALE_LOCK_SECONDS / 3.0, 300.0)

# Gate-C 成本控制（IMP-058 §6.5）
_MAX_FALLBACK_CANDIDATES = 3  # 最多尝试的 fallback 候选数（不含 top-1）
_CANDIDATE_TIMEOUT_SECONDS = 300.0  # 单候选 Layer 3 超时（5 分钟）

# Gate-C C.07 fallback 策略
_FALLBACK_CONFIRM = "confirm"  # 默认：需用户确认才降级
_FALLBACK_AUTO_EQUIVALENT = "auto-equivalent"  # 自动降级（仅能力等价）
_FALLBACK_DISABLED = "disabled"  # 禁止降级

# 进程内每个实例一把可重入锁；与文件锁叠加，使同一进程的线程也互斥，
# 避免文件锁的 PID 检查在同进程多线程下失效（PID 相同）。
_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()


def _get_thread_lock(instance_id: str) -> threading.RLock:
    with _thread_locks_guard:
        lock = _thread_locks.get(instance_id)
        if lock is None:
            lock = threading.RLock()
            _thread_locks[instance_id] = lock
        return lock


# ---- 并发锁（WBS-17.12）-----------------------------------------------------


def _read_lock_payload(lock_path: Path, *, attempts: int = 3) -> tuple[int, float]:
    """读取 PID/心跳载荷，容忍并发刷新期间的短暂不完整内容。

    BUG-606：锁文件是运行中观测数据，读者不应因一次空读或
    单行读取而误判。重试全部失败时保留可解析的 PID，让调用方
    仍可用 mtime 兜底；完全无效则返回安全占位。
    """
    last_pid = 0
    for _ in range(max(1, attempts)):
        try:
            content = lock_path.read_text(encoding="utf-8").strip().splitlines()
            if not content:
                continue
            pid = int(content[0])
            last_pid = pid
            if len(content) < 2:
                continue
            return pid, float(content[1])
        except (OSError, ValueError):
            continue
    return last_pid, 0.0


def _touch_lock_heartbeat(
    lock_path: Path, stop: "threading.Event | None" = None
) -> None:
    """刷新锁文件的心跳时间戳（BUG-046）。

    原地改写同一 inode（不得 ``os.replace`` / unlink），以免打断持有者的文件锁。
    锁文件不存在或不可读时为空操作（仅在已持锁时调用，故不应发生）。
    """
    if stop is not None and stop.is_set():
        return  # 评审-组2：锁已（或即将）释放，不再写心跳
    try:
        with open(lock_path, "r+", encoding="utf-8") as fh:
            content = fh.read().strip().splitlines()
            pid_line = content[0] if content else str(os.getpid())
            # 评审-组2：join(5s) 超时后锁可能已释放；写前由调用方传入 stop 复查
            payload = f"{pid_line}\n{time.time():.3f}\n".encode()
            # BUG-606：先完整覆盖再截断，不暴露 truncate→write 空窗口。
            write_lock_payload(fh.fileno(), payload)
    except OSError:
        return


def _lock_timeout_message(instance_id: str, lock_path: Path, timeout: float) -> str:
    """issue#1 问题3 / BUG-604（issue #17）：锁等待失败的错误按持有者状态分流。

    读锁文件首行 PID 与心跳时间戳（BUG-046 写入格式），区分两种本质不同
    的状态，不再统一输出"等待超时 + 请稍候重试"：

    - 持有者存活且心跳新鲜（≤ :data:`_STALE_LOCK_SECONDS`）：正常进行中的
      长耗时操作（如 Docker 构建可持续数十分钟），只提示等待完成，**不**
      出现"超时/请重试"字样，避免被误读为死锁而 kill 持有者；
    - 持有者存活但心跳停滞：疑似持有者异常退出或卡死，提示排查并**安全
      终止持有进程**——flock 随进程退出自动释放，锁文件不动、同 inode
      互斥（BUG-213）不受影响。项目无 unlock 命令，绝不建议"强制解锁"
      或手工删锁文件（BUG-605：会破坏 inode 级互斥，可能并行持锁）；
    - 持有者已退出：其文件锁已被系统释放，稍候重试即可接管。
    """
    generic = f"实例 {instance_id} 正在被其他操作占用，等待超时（{timeout}s）"
    pid, ts = _read_lock_payload(lock_path)
    if ts <= 0.0:
        # 无心跳行（异常现场）：以锁文件 mtime 兜底，与 _lock_is_stale 同口径
        try:
            ts = lock_path.stat().st_mtime
        except OSError:
            return generic
    if not pid:
        return generic
    age = max(0.0, time.time() - ts)
    if not _pid_alive(pid):
        return (
            f"{generic}（持有者 PID {pid} 已退出，其文件锁已随进程退出释放）："
            f"可稍候重试"
        )
    if age <= _STALE_LOCK_SECONDS:
        return (
            f"实例 {instance_id} 正由 PID {pid} 执行另一操作"
            f"（心跳 {age:.0f} 秒前仍在刷新，属正常进行中的长耗时操作，"
            f"已等待 {timeout}s）：请耐心等待该操作完成，无需手动重试"
        )
    return (
        f"实例 {instance_id} 的操作持有者 PID {pid} 心跳已停滞 {age:.0f} 秒"
        f"（超过 {_STALE_LOCK_SECONDS:.0f} 秒观测阈值），疑似持有者异常退出"
        f"或卡死：可排查该进程，确认无有效工作后安全终止它"
        f"（其文件锁会随进程退出自动释放），再重试本操作；"
        f"请勿手工删除锁文件（会破坏锁互斥）"
    )


def _ensure_revision_locked(
    registry: Registry, instance_id: str, expected_revision: int | None
) -> None:
    """BUG-706（设计 §6.3）：在实例锁内复验调用方期望的 revision。

    仅在已持有 :func:`instance_lock` 时调用——受理/认领时的锁外预检与
    实际执行之间，CLI/daemon 等通道的更新可能已递增 revision；不在锁内
    复验会让旧请求操作到并发更新后的实例。Agent 生命周期操作传入
    ``expected_revision``，既有调用缺省 None 行为不变。
    """
    if expected_revision is None:
        return
    current = registry.get_revision(instance_id)
    if current is None or int(current) != int(expected_revision):
        raise LifecycleError(
            f"实例 {instance_id} revision 与期望不符"
            f"（期望 {int(expected_revision)}，当前 {current}），操作被拒绝；"
            "请重新读取实例状态后再试",
            code="revision_conflict",
            instance_id=instance_id,
            expected=int(expected_revision),
            actual=current,
        )


@contextlib.contextmanager
def instance_lock(
    workspace: Workspace,
    instance_id: str,
    *,
    timeout: float = _LOCK_TIMEOUT,
) -> Iterator[None]:
    """同一实例的生命周期操作互斥锁。

    双层锁：
    1. 进程内 ``threading.RLock`` —— 同进程多线程（如 daemon）串行；
    2. 跨进程 :mod:`file_lock`（POSIX flock / Windows msvcrt）—— 多进程串行。

    锁文件写入持有进程 PID 与时间戳，供观测与心跳（BUG-046）。释放时**不
    unlink**，避免等待者锁旧 inode、第三者新建并锁新 inode 的并行持锁竞态
    （BUG-213）。超时仍拿不到锁抛 :class:`LifecycleError`。

    实例 ID 在入口校验（BUG-025），避免 ``..`` / ``/`` 等片段把锁文件
    写到 ``run/`` 之外。
    """
    from local_webpage_access.paths import validate_instance_id

    validate_instance_id(instance_id)
    tlock = _get_thread_lock(instance_id)
    if not tlock.acquire(timeout=timeout):
        raise InstanceLockBusyError(
            _lock_timeout_message(
                instance_id, workspace.run / f"lifecycle-{instance_id}.lock", timeout
            ),
            instance_id=instance_id,
        )
    fd: int | None = None
    file_acquired = False
    lock_path = workspace.run / f"lifecycle-{instance_id}.lock"
    heartbeat_stop: threading.Event | None = None
    heartbeat_thread: threading.Thread | None = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        while True:
            try:
                ensure_lockable(fd)
                try_acquire_exclusive(fd)
                write_lock_payload(fd, f"{os.getpid()}\n{time.time():.3f}\n".encode())
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise InstanceLockBusyError(
                        _lock_timeout_message(instance_id, lock_path, timeout),
                        instance_id=instance_id,
                    )
                time.sleep(0.1)
        file_acquired = True

        # 启动心跳线程：长耗时 rebuild/build 期间持续刷新时间戳（BUG-046）
        heartbeat_stop = threading.Event()

        def _heartbeat_loop() -> None:
            while not heartbeat_stop.wait(_LOCK_HEARTBEAT_INTERVAL):
                _touch_lock_heartbeat(lock_path, heartbeat_stop)

        heartbeat_thread = threading.Thread(
            target=_heartbeat_loop,
            name=f"lwa-lock-hb-{instance_id}",
            daemon=True,
        )
        heartbeat_thread.start()

        try:
            yield
        finally:
            if heartbeat_stop is not None:
                heartbeat_stop.set()
            if heartbeat_thread is not None:
                heartbeat_thread.join(timeout=5.0)
                if heartbeat_thread.is_alive():
                    # 评审-组2：心跳线程卡在慢速 FS 写上，锁释放后其 stop 复查
                    # 会拦截绝大多数迟到写；仍存活时告警供诊断（不阻塞释放）。
                    log.warning(
                        "实例 %s 锁心跳线程 5s 未退出（可能有迟到写，仅影响陈旧观测）",
                        instance_id,
                    )
            if file_acquired and fd is not None:
                release_exclusive(fd)
                # BUG-213：释放后不 unlink，保持同一 inode 供后续竞争者复用
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        tlock.release()


def _lock_is_stale(lock_path: Path) -> bool:
    """锁是否可视为陈旧（观测用）：持有进程已不存活，或存活但超过 :data:`_STALE_LOCK_SECONDS`。

    互斥已由 :mod:`file_lock` 保证；本函数保留供测试与诊断，不再用于抢锁。
    """
    pid, ts = _read_lock_payload(lock_path)
    if pid and _pid_alive(pid):
        # 进程仍在：仅超时才视为陈旧
        if ts <= 0.0:
            # 无心跳行：用 mtime 兜底
            try:
                ts = lock_path.stat().st_mtime
            except OSError:
                return True
        return (time.time() - ts) > _STALE_LOCK_SECONDS
    return True


def _pid_alive(pid: int) -> bool:
    """跨平台的进程存活探测。"""
    if pid <= 0:
        return False
    try:
        if sys.platform == "win32":
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            SYNCHRONIZE = 0x00100000
            handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
            if not handle:
                return False
            kernel32.CloseHandle(handle)
            return True
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ProcessLookupError):
        return False


# ---- 内部辅助 ---------------------------------------------------------------


def _load(workspace: Workspace, instance_id: str) -> InstanceManifest:
    from local_webpage_access.hosting import _load_manifest

    return _load_manifest(workspace, instance_id)


def _load_optional(workspace: Workspace, instance_id: str) -> InstanceManifest | None:
    path = workspace.app_manifest_path(instance_id)
    if not path.is_file():
        return None
    try:
        return InstanceManifest.load(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("实例 %s manifest 损坏，remove 将按 registry 降级清理：%s", instance_id, exc)
        return None


def _is_deployed_container(manifest: InstanceManifest) -> bool:
    """容器实例是否已部署过（有 containerId 落库），可走轻量 start。"""
    return (
        manifest.runtime.value == "docker-compose"
        and manifest.container is not None
        and bool(manifest.container.containerId)
    )


# ---- 公开生命周期入口 -------------------------------------------------------


def _refuse_pending_start(manifest: InstanceManifest) -> None:
    """pending 是未确认形态，不能启动。确认后的实例状态是 stopped。"""
    if manifest.status != Status.PENDING:
        return
    raise LifecycleError(
        f"实例 {manifest.id} 仍为 pending（未识别或未确认形态），已拒绝启动。"
        "请用 lwa configure --kind 与 --runtime 确认形态，或修正项目后执行 lwa scan。",
        instance_id=manifest.id,
    )


def _has_pending_host_build(manifest: InstanceManifest) -> bool:
    from local_webpage_access.host_build import configured_host_build

    return bool(
        manifest.runtime.value == "docker-compose"
        and manifest.hostBuildPending
        and configured_host_build(manifest)
    )


def _finish_host_build(workspace: Workspace, manifest: InstanceManifest) -> None:
    """只有宿主预构建与容器重建均已成功，才清除持久化待处理标记。"""
    if manifest.hostBuildPending:
        manifest.hostBuildPending = False
        manifest.save(workspace.app_manifest_path(manifest.id))


def start_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    fallback_policy: str = _FALLBACK_CONFIRM,
    from_reconcile: bool = False,
    expected_revision: int | None = None,
    ignore_alias_guard: bool = False,
    expected_desired_state: str | None = None,
) -> InstanceManifest:
    """启动实例（WBS-17.01）。

    * 容器实例已部署过 → :func:`start_container`（容器仍在则 ``compose start``；
      外部 down 后若 compose/镜像仍在则 ``up -d`` 自愈；否则回退完整重建）；
    * 否则（首次启动 / 静态 / 前端）→ 全量 :func:`host_instance`。

    Gate-C（IMP-058 §6.5 / §6.1.1 / C.06-C.07）：首次部署的 docker-compose 实例
    若 top-1 候选 build/start 失败：

    1. 记录失败诊断并**回滚本次 attempt**（容器、端口、生成文件、manifest 选中状态）；
    2. 仅当回滚成功且 ``automatic_fallback_safe=True`` 时，才尝试下一个候选；
    3. 降级策略由 ``fallback_policy`` 控制：
       - ``"confirm"``（默认）：交互式 CLI 由上层展示等价计划并等待确认；
         非交互调用返回 :class:`FallbackConfirmationRequired`。
       - ``"auto-equivalent"``：自动降级到能力契约等价的候选。
       - ``"disabled"``：不降级，直接失败。
    4. 能力守恒（§6.1.1）：后端候选不得降级到静态/前端候选。
    5. 最多尝试 ``_MAX_FALLBACK_CANDIDATES`` 个等价候选。
    6. 全部失败时输出 Layer 4 诊断报告。

    最终 ``desiredState=running``。
    ``from_reconcile=True`` 时不在入口清熔断（由 daemon 按熔断窗口决定是否调用）。
    """
    from local_webpage_access.hosting import host_instance, start_container
    from local_webpage_access.reconcile_circuit import clear_circuit

    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        uses_visibility_model,
    )

    # W09-B16：所有模型都必须先过启动守卫，旧配置的恢复态/冲突态同样拦截。
    assert_workspace_startable(workspace, config)
    if uses_visibility_model(config):
        from local_webpage_access.visibility_service import verify_workspace_host

        verify_workspace_host(
            registry, workspace=workspace, config=config
        )
    with instance_lock(workspace, instance_id):
        _ensure_revision_locked(registry, instance_id, expected_revision)
        manifest = _load(workspace, instance_id)
        if str(manifest.id) != str(instance_id):
            raise LifecycleError(
                f"实例身份不一致（请求 {instance_id}，manifest.id={manifest.id}），已拒绝启动",
                code="instance_identity_mismatch",
                instance_id=instance_id,
            )
        if expected_desired_state is not None:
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
        _refuse_pending_start(manifest)
        pending_host_build = _has_pending_host_build(manifest)
        if pending_host_build and from_reconcile:
            raise LifecycleError(
                f"实例 {instance_id} 有待执行的宿主预构建，请手动 start 或 rebuild；"
                "自动恢复不会执行用户宿主命令",
                instance_id=instance_id,
            )

        host_call = host_instance
        if pending_host_build:
            def host_call(ws, cfg, reg, iid):
                from local_webpage_access.host_build import run_host_build

                run_host_build(ws, cfg, reg, manifest)
                result = host_instance(ws, cfg, reg, iid)
                _finish_host_build(ws, result)
                return result

        if not from_reconcile:
            clear_circuit(manifest)
            with contextlib.suppress(Exception):
                manifest.save(workspace.app_manifest_path(instance_id))
        if _is_deployed_container(manifest) and not pending_host_build:
            # C.R06 / CHK-252：指纹变化 → full rebuild / runtime recreate / 轻量 start
            # S2-04：决策前先按 manifest 收敛生成物（start/restart/recover 共用）
            action, changed_fields = _deployed_action(
                workspace, config, registry, instance_id, manifest
            )
            if action == "full_rebuild":
                log.info(
                    "实例 %s 指纹变化（%s），禁止轻量 start，强制重建",
                    instance_id,
                    ", ".join(changed_fields),
                )
                registry.add_event(
                    instance_id,
                    "lifecycle_stage",
                    f"Gate-C C.R06 指纹变化（{', '.join(changed_fields)}），强制重建",
                )
                manifest = _try_host_with_fallback(
                    workspace,
                    config,
                    registry,
                    instance_id,
                    manifest,
                    host_call,
                    fallback_policy=fallback_policy,
                )
            elif action == "runtime_recreate":
                log.info(
                    "实例 %s 仅运行时配置变化（%s），compose recreate（不 rebuild）",
                    instance_id,
                    ", ".join(changed_fields),
                )
                registry.add_event(
                    instance_id,
                    "lifecycle_stage",
                    f"运行时配置变化（{', '.join(changed_fields)}），compose recreate",
                )
                from local_webpage_access.hosting import recreate_container_runtime

                manifest = recreate_container_runtime(workspace, config, registry, instance_id)
            else:
                log.info("实例 %s 已部署且指纹未变，使用轻量 start", instance_id)
                manifest = start_container(workspace, config, registry, instance_id)
        else:
            # Gate-C：尝试 top-1 候选，失败时降级到 fallback
            manifest = _try_host_with_fallback(
                workspace,
                config,
                registry,
                instance_id,
                manifest,
                host_call,
                fallback_policy=fallback_policy,
            )
        # BUG-084 / IMP-021：首次启动前设置的容器别名此时才拿到 hostPort，
        # 同步生成别名片段（端口漂移时也会重写）；静态别名由 _enable_static 处理，
        # 此处对其为 no-op（conf 已是正确端口）。
        # issue #21：片段在本轮同步前是否已在盘——存量实例的别名已跑过完整
        # 部署周期的旁证；启动后活验证失败时据此保留别名而非清除。
        alias_conf_path = workspace.app_alias_config(instance_id)
        alias_fragment_preexisting = alias_conf_path.is_file()
        _sync_alias_port(workspace, config, instance_id, manifest)
        from local_webpage_access.path_alias import maybe_verify_alias_after_start

        maybe_verify_alias_after_start(
            workspace,
            config,
            registry,
            instance_id,
            manifest,
            skip_compat_check=ignore_alias_guard,
            alias_fragment_preexisting=alias_fragment_preexisting,
        )
        clear_circuit(manifest)
        with contextlib.suppress(Exception):
            manifest.save(workspace.app_manifest_path(instance_id))

    from local_webpage_access.path_alias import maybe_restore_desired_alias_after_start

    if maybe_restore_desired_alias_after_start(
        workspace, config, registry, instance_id, manifest
    ):
        manifest = InstanceManifest.load(workspace.app_manifest_path(instance_id))
    return manifest


def _try_host_with_fallback(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    host_fn: Any,
    *,
    fallback_policy: str = _FALLBACK_CONFIRM,
) -> InstanceManifest:
    """Gate-C C.06/C.07/C.08：尝试 top-1 候选，失败时按策略降级到 fallback。

    仅对 docker-compose 实例的首次部署生效（已部署容器走轻量 start，不进此路径）。
    静态/前端实例通常无 fallback 候选，直接走原逻辑。

    IMP-058 §6.1.1 硬性约束（能力守恒）：不得把后端容器降级为前端静态站并
    仍声明部署成功。降级前必须验证 fallback 候选与 top-1 候选能力等价——
    后端候选（kind=python/node, form=backend-container/fullstack-sqlite）
    只能降级到同族后端候选，不得降级到 static / frontend-static。

    事务模型（§6.5 候选切换事务）：
    1. Prepare：快照 manifest 选中状态
    2. Execute：尝试 host（独立 attempt ID）
    3. Verify：评估成功谓词（由 host_fn 内部完成）
    4. Commit：验证成功 → 写入选中计划、容器 ID、网络入口、RUNNING
    5. Rollback：验证失败 → 回滚容器、端口、生成文件、manifest 选中状态

    回滚边界：``rollback_succeeded`` 只表示已声明的回滚步骤全部成功。
    若 attempt 可能执行了数据库迁移、队列发布或外部 API 写入，
    则只有满足下列任一条件才允许 ``automatic_fallback_safe=True``：
    1. 副作用运行在可丢弃的隔离环境；
    2. 已有可验证的事务回滚；
    3. 已从本次快照恢复，并通过恢复后探针。

    降级策略（``fallback_policy``）：
    - ``"confirm"``（默认）：非交互调用 → :class:`FallbackConfirmationRequired`。
    - ``"auto-equivalent"``：自动降级到等价候选。
    - ``"disabled"``：不降级。
    """
    from local_webpage_access.errors import DockerError, HostingError
    from local_webpage_access.models import (
        CandidateDiagnosis,
        DiagnosisReport,
        VerificationResult,
    )

    # BUG-998：拒绝不安全替换必须早于 attempt/fallback 的清理，避免预检
    # 已保留的旧容器又被 _rollback_attempt down 掉。
    existing_deployment = _is_deployed_container(manifest)
    if existing_deployment:
        from local_webpage_access import rebuild_txn

        rebuild_txn.ensure_env_rollback_ready(workspace, manifest)

    # C.R04：Prepare 阶段快照--在 attempt 前捕获可恢复状态
    snapshot = _snapshot_attempt(workspace, registry, instance_id, manifest)

    # BUG-990：start/full_rebuild 的构建同样经 BuildQueue 登记执行——否则
    # build_tasks 无记录、docker worker PID 不落库（build_token 仅在
    # queue.run 的 enter_build_context 中设置），进行中的首次构建对
    # cancel-build 不可见（返回 noop、停不掉 compose 进程）。登记口径与
    # rebuild_instance 的 _builder 一致；取消时 queue.run 抛 LifecycleError，
    # 不进下方 (HostingError, DockerError) 回滚/降级链，直接上抛。
    from local_webpage_access.build_queue import get_build_queue

    def _make_builder(call: Any) -> Any:
        def _builder(iid: str) -> InstanceManifest:
            from local_webpage_access.build_sources import (
                clear_build_owner,
                mark_build_owner,
            )

            mark_build_owner(
                workspace, iid, owner="manual", reason="lwa start / 用户发起"
            )
            try:
                return call(iid)
            finally:
                clear_build_owner(workspace, iid)

        return _builder

    queue = get_build_queue(config, registry)

    def _host_top1(iid: str) -> InstanceManifest:
        return host_fn(workspace, config, registry, iid)

    # 尝试 top-1
    attempt_id = f"attempt-{instance_id}-0"
    try:
        return queue.run(instance_id, _make_builder(_host_top1))
    except (HostingError, DockerError) as exc:
        # C.R05：从异常 context 提取副作用记录
        exc_context = getattr(exc, "context", {}) or {}
        if existing_deployment:
            # BUG-998：已部署实例由内层重建事务负责补偿；首次部署的
            # attempt 清理/候选降级不适用，不能 down 已恢复或尚未动过的旧容器。
            # 在调用前记录此事实，不能读取可能已被内层清空的 containerId。
            raise
        side_effect_records = exc_context.get("side_effect_records", [])
        side_effects_auto_recoverable = exc_context.get("side_effects_auto_recoverable", True)

        # CHK-192/P1：DockerError（build/start 最常见失败）也需进入 fallback 流程，
        # 不能只捕获 HostingError 而让 DockerError 绕过降级。
        # C.06/C.R04/C.R05：回滚本次 attempt（容器、端口、生成文件、manifest 选中状态）
        rollback = _rollback_attempt(
            workspace,
            config,
            registry,
            instance_id,
            manifest,
            attempt_id=attempt_id,
            snapshot=snapshot,
            side_effect_records=side_effect_records,
            side_effects_auto_recoverable=side_effects_auto_recoverable,
        )

        # 构建 top-1 失败诊断
        top1_diagnosis = CandidateDiagnosis(
            candidateIndex=0,
            candidateTier="primary",
            attemptId=attempt_id,
            failureLayer=_infer_failure_layer(exc),
            failureReason=str(exc)[:500],
            fixSuggestion=_suggest_fix(exc),
            verification=VerificationResult(
                attemptId=attempt_id,
                candidateIndex=0,
                candidateTier="primary",
                buildSucceeded=False,
                overallStatus="failed",
                error=str(exc)[:500],
            ),
            rollback=rollback,
        )

        # C.R01：优先从 deploymentPlans 读取 fallback，回退到 deploymentCandidates
        fallbacks = _get_fallback_plans(manifest)
        if not fallbacks:
            # 无 fallback → 直接输出诊断
            _write_diagnosis(
                workspace,
                registry,
                instance_id,
                DiagnosisReport(
                    instanceId=instance_id,
                    overallStatus="failed",
                    candidatesTried=[top1_diagnosis],
                    recommendedAction="无 fallback 候选；请检查 Dockerfile 与源码兼容性",
                ),
            )
            raise

        # fallback_policy="disabled" → 不降级
        if fallback_policy == _FALLBACK_DISABLED:
            _write_diagnosis(
                workspace,
                registry,
                instance_id,
                DiagnosisReport(
                    instanceId=instance_id,
                    overallStatus="failed",
                    candidatesTried=[top1_diagnosis],
                    recommendedAction="fallback_policy=disabled，未尝试降级",
                ),
            )
            raise

        # 静态实例不参与降级
        if manifest.runtime.value == "shared-static":
            raise

        # C.R02：能力守恒（§6.1.1）-- 优先用完整 CapabilityContract 对比
        primary_contract = _manifest_capability_contract(manifest)
        equivalent_fallbacks = []
        skipped_inequivalent = []

        if primary_contract:
            # C.R02：完整契约对比
            for i, plan_dict in enumerate(fallbacks):
                cand_contract = _plan_capability_contract(plan_dict)
                if _contracts_equivalent(primary_contract, cand_contract):
                    equivalent_fallbacks.append((i, plan_dict))
                else:
                    diff = _contract_diff(primary_contract, cand_contract) or "无契约信息"
                    skipped_inequivalent.append((i, plan_dict))
                    log.info(
                        "实例 %s C.R02 契约不等价：fallback #%d 差异=%s",
                        instance_id,
                        i + 1,
                        diff,
                    )
        else:
            # 向后兼容：无 contract 时回退到 3-value family 比较
            primary_capability = _candidate_capability_family(manifest)
            for i, plan_dict in enumerate(fallbacks):
                # plan_dict 可能是 DeploymentPlan 或扁平候选
                if "components" in plan_dict:
                    cand_dict = _plan_to_candidate_dict(plan_dict)
                else:
                    cand_dict = plan_dict
                cand_capability = _dict_capability_family(cand_dict)
                if _capabilities_equivalent(primary_capability, cand_capability):
                    equivalent_fallbacks.append((i, plan_dict))
                else:
                    skipped_inequivalent.append((i, plan_dict))

        if skipped_inequivalent:
            contract_desc = "完整契约对比" if primary_contract else "3-value family"
            log.warning(
                "实例 %s 能力守恒（%s）：跳过 %d 个不等价 fallback 候选",
                instance_id,
                contract_desc,
                len(skipped_inequivalent),
            )
            registry.add_event(
                instance_id,
                "lifecycle_stage",
                f"Gate-C 能力守恒（{contract_desc}）：跳过 {len(skipped_inequivalent)} 个"
                f"不等价 fallback 候选（后端不得降级为静态）",
            )

        if not equivalent_fallbacks:
            _write_diagnosis(
                workspace,
                registry,
                instance_id,
                DiagnosisReport(
                    instanceId=instance_id,
                    overallStatus="failed",
                    candidatesTried=[top1_diagnosis],
                    recommendedAction="所有 fallback 候选能力不等价，未降级",
                ),
            )
            raise

        # C.06：回滚不成功 → 不允许自动降级
        if not rollback.rollbackSucceeded:
            log.warning(
                "实例 %s top-1 回滚失败（%s），不允许自动降级",
                instance_id,
                ", ".join(rollback.rolledBackItems) or "无",
            )
            top1_diagnosis.rollback = rollback
            _write_diagnosis(
                workspace,
                registry,
                instance_id,
                DiagnosisReport(
                    instanceId=instance_id,
                    overallStatus="failed",
                    candidatesTried=[top1_diagnosis],
                    recommendedAction="回滚未完成，不允许自动降级；请手动检查残留容器/端口",
                ),
            )
            raise

        # C.07：confirm 策略 → 需用户确认（非交互调用抛 FallbackConfirmationRequired）
        if fallback_policy == _FALLBACK_CONFIRM:
            raise FallbackConfirmationRequired(
                instance_id,
                primary_failure=str(exc)[:500],
                equivalent_candidates=[
                    {"index": i + 1, **c}
                    for i, c in equivalent_fallbacks[:_MAX_FALLBACK_CANDIDATES]
                ],
            )

        # CHK-192/P1：auto-equivalent 策略需检查 automaticFallbackSafe。
        # confirm 策略已在上方处理（用户可手动确认覆盖不安全状态）。
        # 若回滚标记为不安全（容器已启动且项目需要迁移），禁止自动降级。
        if not rollback.automaticFallbackSafe:
            log.warning(
                "实例 %s top-1 回滚标记 automaticFallbackSafe=False（可能已执行不可逆操作），"
                "禁止自动降级",
                instance_id,
            )
            top1_diagnosis.rollback = rollback
            _write_diagnosis(
                workspace,
                registry,
                instance_id,
                DiagnosisReport(
                    instanceId=instance_id,
                    overallStatus="failed",
                    candidatesTried=[top1_diagnosis],
                    recommendedAction="回滚不安全（可能已执行迁移等不可逆操作），"
                    "禁止自动降级；请手动检查数据一致性后重试",
                ),
            )
            raise

        # C.07：auto-equivalent → 自动降级
        log.warning(
            "实例 %s top-1 候选失败（%s），开始尝试 %d 个等价 fallback 候选",
            instance_id,
            str(exc)[:200],
            min(len(equivalent_fallbacks), _MAX_FALLBACK_CANDIDATES),
        )

        diagnoses: list[CandidateDiagnosis] = [top1_diagnosis]

        # 尝试等价 fallback 候选/计划
        for attempt, (orig_index, plan_dict) in enumerate(
            equivalent_fallbacks[:_MAX_FALLBACK_CANDIDATES]
        ):
            tier = plan_dict.get("confidenceTier", "fallback")
            fb_attempt_id = f"attempt-{instance_id}-{attempt + 1}"
            log.info(
                "实例 %s 尝试 fallback 候选 %d/%d（tier=%s）",
                instance_id,
                attempt + 1,
                min(len(equivalent_fallbacks), _MAX_FALLBACK_CANDIDATES),
                tier,
            )
            registry.add_event(
                instance_id,
                "lifecycle_stage",
                f"Gate-C 降级：尝试 fallback 候选 {attempt + 1}（tier={tier}）",
            )
            # C.R04：fallback attempt 前也做快照
            fb_snapshot = _snapshot_attempt(workspace, registry, instance_id, manifest)

            def _host_fallback(iid: str, _plan: dict = plan_dict) -> InstanceManifest:
                return _apply_plan_and_host(
                    workspace, config, registry, iid, manifest, _plan, host_fn
                )

            try:
                return queue.run(instance_id, _make_builder(_host_fallback))
            except LifecycleError:
                # BUG-990：取消/排队超时不视为候选失败——直接上抛，
                # 不回滚、不继续尝试后续 fallback 候选。
                raise
            except Exception as fallback_exc:  # noqa: BLE001
                # CHK-192/P1：fallback 候选的 DockerError 同样需要捕获；
                # 评审-组2：OSError/sqlite/pydantic 等非业务异常也不得炸穿
                # 整条降级链（否则剩余候选不再尝试、Layer-4 诊断不写）。
                log.warning(
                    "实例 %s fallback 候选 %d 失败：%s",
                    instance_id,
                    attempt + 1,
                    str(fallback_exc)[:200],
                )
                # C.R05：从异常 context 提取副作用记录
                fb_exc_context = getattr(fallback_exc, "context", {}) or {}
                fb_se_records = fb_exc_context.get("side_effect_records", [])
                fb_se_auto = fb_exc_context.get("side_effects_auto_recoverable", True)
                fb_rollback = _rollback_attempt(
                    workspace,
                    config,
                    registry,
                    instance_id,
                    manifest,
                    attempt_id=fb_attempt_id,
                    snapshot=fb_snapshot,
                    side_effect_records=fb_se_records,
                    side_effects_auto_recoverable=fb_se_auto,
                )
                diagnoses.append(
                    CandidateDiagnosis(
                        candidateIndex=orig_index + 1,
                        candidateTier=tier,
                        failureLayer=_infer_failure_layer(fallback_exc),
                        failureReason=str(fallback_exc)[:500],
                        fixSuggestion=_suggest_fix(fallback_exc),
                        verification=VerificationResult(
                            attemptId=fb_attempt_id,
                            candidateIndex=orig_index + 1,
                            candidateTier=tier,
                            buildSucceeded=False,
                            overallStatus="failed",
                            error=str(fallback_exc)[:500],
                        ),
                        rollback=fb_rollback,
                    )
                )
                continue

        # 全部失败 → Layer 4 诊断报告
        report = DiagnosisReport(
            instanceId=instance_id,
            overallStatus="failed",
            candidatesTried=diagnoses,
            recommendedAction="所有候选均部署失败；请检查源码、Dockerfile 或手动配置",
            notes=[d.failureReason for d in diagnoses if d.failureReason],
        )
        _write_diagnosis(workspace, registry, instance_id, report)
        raise HostingError(
            f"实例 {instance_id} 所有候选均部署失败（{len(diagnoses)} 个尝试）；"
            f"诊断报告已写入 lastError",
            instance_id=instance_id,
        )


def _candidate_capability_family(manifest: InstanceManifest) -> str:
    """推断 manifest（top-1 候选）的能力族。

    IMP-058 §6.1.1：用于能力守恒校验。返回 ``"backend"`` / ``"static"`` /
    ``"frontend"``。后端候选含 API/DB 能力，不得降级到 static/frontend。

    InstanceManifest 没有 ``form`` 字段（那是 DetectionResult / DeploymentCandidate
    的），用 ``kind`` + ``servingMode`` + ``hasDatabase`` 做代理判断：
    - 容器化 python/node → backend（含 API 能力，可能含 DB）
    - shared-static + node kind → frontend（构建型静态站）
    - shared-static + static kind → static（纯静态）
    """
    kind = _enum_value(manifest.kind).lower()
    serving_mode = _enum_value(manifest.servingMode).lower()
    if serving_mode == "container" and kind in ("python", "node"):
        return "backend"
    if kind == "node" and serving_mode == "shared_static":
        return "frontend"
    return "static"


# ---- Gate-C C.06/C.07/C.08 辅助 ---------------------------------------------


# ---- C.R06：四类部署指纹 -----------------------------------------------------


def _compute_source_fingerprint(app_path: str | None) -> str:
    """C.R06：计算源码目录指纹（SHA256）。

    基于源码文件的相对路径 + 内容做有序哈希。
    与 ``folder_source.compute_source_hash`` 语义对齐但独立实现，
    因为此处可能面对 zip 解压目录而非文件夹源。
    """
    if not app_path:
        return ""
    src_dir = Path(app_path)
    if not src_dir.is_dir():
        return ""
    h = hashlib.sha256()
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache"}
    skip_files = {".DS_Store", "Thumbs.db"}
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip_dirs)
        root_path = Path(root)
        for fname in sorted(files):
            # BUG-991：与 folder_source.compute_source_hash 同口径，
            # AppleDouble ``._*`` 不参与指纹，避免元文件导致无谓重建。
            if fname in skip_files or is_os_metadata_name(fname):
                continue
            fpath = root_path / fname
            if fpath.is_symlink() or not fpath.is_file():
                continue
            arcname = str(fpath.relative_to(src_dir))
            h.update(arcname.encode("utf-8"))
            h.update(b"\0")
            try:
                with fpath.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
            except OSError:
                continue
    return h.hexdigest()


def _compute_plan_fingerprint(plan_dict: dict | None) -> str:
    """C.R06：计算部署计划指纹（SHA256）。

    对计划字典做规范化 JSON 序列化后取 SHA256。
    """
    if not plan_dict:
        return ""
    import json

    canonical = json.dumps(plan_dict, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_config_fingerprint(
    compose_path: Path | None,
    dockerfile_path: Path | None,
    env_path: Path | None,
) -> str:
    """C.R06：计算生成配置指纹（SHA256，向后兼容合并值）。

    对 compose.yaml + Dockerfile + .env 的内容做有序拼接哈希。
    """
    h = hashlib.sha256()
    files = [
        ("compose", compose_path),
        ("dockerfile", dockerfile_path),
        ("env", env_path),
    ]
    if isinstance(dockerfile_path, Path):
        helper = dockerfile_path.with_name("lwa_static_wsgi.py")
        if helper.is_file():
            files.append(("static-wsgi", helper))
    for label, path in files:
        h.update(label.encode("utf-8"))
        h.update(b"\0")
        if path and isinstance(path, Path) and path.is_file():
            try:
                content = path.read_bytes()
                h.update(content)
            except OSError:
                h.update(b"<read-error>")
        else:
            h.update(b"<missing>")
    return h.hexdigest()


# BUG-1068：BUG-1062 起 Dockerfile 每个 FROM 阶段后多一行无敏感值、无副作用的
# ``ARG NODE_USE_ENV_PROXY``。V0.10.3 存量实例的基线按无此行的字节计算，若把它计入
# 构建指纹，升级后首次 start 会因 buildConfigHash 变化误触发 full_rebuild。
# 哈希前剔除这些声明行：新旧 Dockerfile 指纹一致，其它任何构建内容变化仍触发重建。
_NODE_PROXY_ARG_LINE_RE = re.compile(rb"(?m)^[ \t]*ARG[ \t]+NODE_USE_ENV_PROXY[ \t]*\r?\n?")


def _build_dockerfile_bytes(raw: bytes) -> bytes:
    return _NODE_PROXY_ARG_LINE_RE.sub(b"", raw)


def _compute_build_config_fingerprint(
    dockerfile_path: Path | None,
    *,
    system_deps: list[str] | None = None,
) -> str:
    """CHK-252 / CHK-326：Dockerfile + systemDeps 的构建指纹。"""
    h = hashlib.sha256()
    h.update(b"dockerfile\0")
    if dockerfile_path and isinstance(dockerfile_path, Path) and dockerfile_path.is_file():
        try:
            h.update(_build_dockerfile_bytes(dockerfile_path.read_bytes()))
        except OSError:
            h.update(b"<read-error>")
    else:
        h.update(b"<missing>")
    if isinstance(dockerfile_path, Path):
        helper = dockerfile_path.with_name("lwa_static_wsgi.py")
        if helper.is_file():
            h.update(b"static-wsgi\0")
            try:
                h.update(helper.read_bytes())
            except OSError:
                h.update(b"<read-error>")
    deps = [str(d).strip() for d in (system_deps or []) if str(d).strip()]
    if deps:
        h.update(b"systemDeps\0")
        for dep in deps:
            h.update(dep.encode("utf-8"))
            h.update(b"\0")
    return h.hexdigest()


# BUG-992：v3 起运行指纹纳入 docker/.env.local（业务环境文件）——其存在、内容
# 变化与删除都须触发 runtime recreate（compose stop/start 不会重读 env_file）。
# 不做 v2→v3 静默迁移：v2 及更早的基线从未记录 .env.local，无法证明运行中容器的
# 环境与当前文件一致，静默迁移会把用户在升级前对 .env.local 的修改/删除吞掉
# （基线被推进而新值始终不注入）。存量实例升级后首次 start/restart/recover 会有
# 一次轻量 force-recreate（不重建镜像、保留数据卷与端口），随后写入 v3 基线。
_RUNTIME_CONFIG_HASH_VERSION = 3


def _runtime_compose_bytes(raw: bytes) -> bytes:
    """BUG-976：运行指纹只覆盖运行配置——剔除 Compose ``build`` 段。

    ``build.args`` / ``build.extra_hosts``（含工作区构建代理）只影响镜像构建，
    仅修改构建代理不应导致下一次 start/restart/recover 重建应用容器。
    端口、环境、卷等运行字段变化仍须触发 recreate。解析失败或非映射结构时
    退回原始字节（保守：无法识别结构时任何变化都视为运行配置变化）。
    """
    import yaml

    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        return raw
    if not isinstance(data, dict):
        return raw
    services = data.get("services")
    if isinstance(services, dict):
        for service in services.values():
            if isinstance(service, dict):
                service.pop("build", None)
    return yaml.safe_dump(data, sort_keys=True, allow_unicode=True).encode("utf-8")


def _compute_runtime_config_fingerprint(
    compose_path: Path | None,
    env_path: Path | None,
    env_local_path: Path | None = None,
    *,
    legacy: bool = False,
) -> str:
    """CHK-252：Compose + .env 的运行时指纹（变更时 compose recreate，不 rebuild）。

    BUG-976：Compose 侧只哈希运行段（剔除 ``build``），构建参数变化不触发
    容器重建。BUG-992：传入 ``env_local_path`` 时（v3 口径）把 ``.env.local``
    字节一并纳入——业务环境文件的创建/修改/删除都改变指纹，文件缺失哈希为
    ``<missing>`` 哨兵。与 ``.env`` 同口径按字节哈希，日志只暴露字段名。
    不传 ``env_local_path`` 保持 v2 口径（仅供旧基线校验），``legacy`` 只供
    BUG-977 校验存量原始字节指纹。
    """
    entries: list[tuple[str, Path | None]] = [("compose", compose_path), ("env", env_path)]
    if env_local_path is not None:
        entries.append(("env-local", env_local_path))
    h = hashlib.sha256()
    for label, path in entries:
        h.update(label.encode("utf-8"))
        h.update(b"\0")
        if path and isinstance(path, Path) and path.is_file():
            try:
                content = path.read_bytes()
                if label == "compose" and not legacy:
                    content = _runtime_compose_bytes(content)
                h.update(content)
            except OSError:
                h.update(b"<read-error>")
        else:
            h.update(b"<missing>")
    return h.hexdigest()


def _compute_deployment_fingerprints(
    workspace: Workspace,
    manifest: InstanceManifest,
) -> dict:
    """C.R06：计算四类部署指纹。

    Returns:
        ``{"sourceHash": str, "planHash": str, "configHash": str, "imageId": str}``
    """
    # source fingerprint
    source_hash = _compute_source_fingerprint(manifest.appPath)

    # plan fingerprint：优先从 deploymentPlans 找选中的计划
    plan_dict = None
    selected_id = getattr(manifest, "selectedPlanId", None)
    plans = getattr(manifest, "deploymentPlans", []) or []
    if selected_id:
        plan_dict = next((p for p in plans if p.get("planId") == selected_id), None)
    if not plan_dict and plans:
        plan_dict = plans[0]
    plan_hash = _compute_plan_fingerprint(plan_dict)

    # generated-config fingerprint
    compose_path = None
    dockerfile_path = None
    env_path = None
    env_local_path = None
    if manifest.container:
        if manifest.container.composePath:
            compose_path = Path(manifest.container.composePath)
        if manifest.container.dockerfilePath:
            dockerfile_path = Path(manifest.container.dockerfilePath)
        env_path = workspace.app_env_path(manifest.id)
        env_local_path = workspace.app_env_local_path(manifest.id)
    config_hash = _compute_config_fingerprint(compose_path, dockerfile_path, env_path)
    build_hash = _compute_build_config_fingerprint(
        dockerfile_path,
        system_deps=list(getattr(manifest, "systemDeps", None) or []),
    )
    runtime_hash = _compute_runtime_config_fingerprint(compose_path, env_path, env_local_path)

    # image fingerprint
    image_id = ""
    if manifest.container:
        image_id = manifest.container.imageId or ""

    return {
        "sourceHash": source_hash,
        "planHash": plan_hash,
        "configHash": config_hash,
        "buildConfigHash": build_hash,
        "runtimeConfigHash": runtime_hash,
        "runtimeConfigHashVersion": _RUNTIME_CONFIG_HASH_VERSION,
        "imageId": image_id,
    }


def _deployed_action(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
) -> tuple[str, list[str]]:
    """S2-04：已部署容器的启动决策（start / restart / recover 共用）。

    顺序：快照盘上生成物 → 按 manifest 重渲染（含审计，覆盖手改）→ 指纹决策。
    决策为 full_rebuild 时先把盘上恢复为快照（旧状态），由 host_container 重新渲染并
    快照这份旧状态，使先建后换失败后的补偿能精确回到旧版本；决策为 runtime_recreate
    时保留新渲染，补偿时由 recreate 使用快照恢复。
    """
    from local_webpage_access import rebuild_txn
    from local_webpage_access.generated_convergence import converge_generated_artifacts

    stored_pin = getattr(manifest, "deploymentFingerprints", None) or {}
    if stored_pin.get("rollbackBuildId"):
        # 回滚钉住留档镜像与快照生成物，直到显式 rebuild（host_container 会重算指纹并清钉）。
        # 否则 start/restart 会按当前源码重渲染，等于把刚回滚掉的版本再部署回来。
        log.info(
            "实例 %s 处于回滚钉住状态（build #%s），start/restart 不按当前源码重渲染",
            instance_id,
            stored_pin.get("rollbackBuildId"),
        )
        return "none", []

    # 快照盘上生成物：full_rebuild 决策时恢复旧状态用，runtime_recreate 的补偿
    # （hosting._recreate_restore_previous）也依赖这份 .prev 快照拉起旧容器。
    rebuild_txn.snapshot_generated(workspace, instance_id)
    artifacts_missing = not (
        workspace.app_compose_path(instance_id).is_file()
        and workspace.app_dockerfile_path(instance_id).is_file()
    )
    if artifacts_missing:
        # BUG-382：生成物缺失说明部署状态已不完整（镜像也未必存在），保持完整重建语义，
        # 不因重渲染而退化为仅 up。
        return "full_rebuild", ["generatedArtifacts"]
    stored_fps = getattr(manifest, "deploymentFingerprints", None)
    result = converge_generated_artifacts(workspace, config, manifest)
    if result.manual_overwritten:
        with contextlib.suppress(Exception):
            registry.add_event(
                instance_id,
                "lifecycle_stage",
                "生成物被手工修改，已按 manifest 覆盖（持久化修改请使用 manifest 字段）",
            )
    if not result.rendered:
        return "full_rebuild", ["hostPort"]
    current_fps = _compute_deployment_fingerprints(workspace, manifest)
    # BUG-992：v3 之前的运行基线不含 .env.local，不做静默迁移——旧基线与 v3
    # 当前值必然不同，走一次轻量 runtime_recreate 后由部署流程写入 v3 基线。
    action, changed_fields = _fingerprint_change_action(stored_fps, current_fps)
    if action == "full_rebuild":
        rebuild_txn.restore_generated(workspace, instance_id)
    elif action == "none":
        # 仅安全的无变化路径就地同步基线；真实变化在部署成功后由已有流程登记指纹。
        # BUG-989：converge 自身改写生成物（如仅 buildProxy 变化，决策哈希不含
        # build 段 → action 仍为 none）时，须同步 configHash 基线，否则下次 start
        # 会把 before != stored 误判为手工修改。真手改（manual_overwritten）与
        # 「盘=渲染值≠基线」场景 result.baseline_advanced 为 False，基线不动。
        if stored_fps and result.baseline_advanced:
            manifest.deploymentFingerprints = {**stored_fps, "configHash": current_fps["configHash"]}
            manifest.save(workspace.app_manifest_path(instance_id))
            log.info("实例 %s 生成物内容已按配置更新，configHash 基线已同步", instance_id)
    return action, changed_fields


def _fingerprint_change_action(
    stored: dict | None,
    current: dict,
) -> tuple[str, list[str]]:
    """CHK-252：判定指纹变化应触发的启动路径。

    Returns:
        ``(action, changed_fields)`` — action 为 ``none`` / ``runtime_recreate`` / ``full_rebuild``
    """
    if not stored:
        return "none", []
    if stored.get("rollbackBuildId"):
        return "none", []
    # BUG-583：新格式指纹（含 build/runtime 拆分）决策只用拆分后的 hash 字段。
    # 真实 .env/Compose 变化会同时改写 runtimeConfigHash 与聚合 configHash，
    # 若把 configHash 纳入新格式决策，changed_fields 不可能只含
    # runtimeConfigHash，runtime_recreate 永远不可达。legacy configHash 仅用于
    # 旧格式实例迁移兼容时的比对。
    new_format = "buildConfigHash" in stored or "runtimeConfigHash" in stored
    changed_fields: list[str] = []
    for key in (
        "sourceHash",
        "planHash",
        "buildConfigHash",
        "runtimeConfigHash",
        "configHash",
        "imageId",
    ):
        if new_format and key == "configHash":
            continue
        if stored.get(key, "") != current.get(key, ""):
            changed_fields.append(key)

    if not changed_fields:
        return "none", []

    build_keys = {"sourceHash", "planHash", "buildConfigHash", "imageId", "configHash"}

    # 旧实例仅有 configHash：任一 config 变化仍走 full rebuild（保守）
    if not new_format:
        if "configHash" in changed_fields:
            return "full_rebuild", changed_fields
        return "full_rebuild" if any(k in changed_fields for k in build_keys - {"configHash"}) else (
            "runtime_recreate" if changed_fields else "none"
        ), changed_fields

    if any(k in changed_fields for k in build_keys - {"configHash"}):
        return "full_rebuild", changed_fields
    return "runtime_recreate", changed_fields


def _fingerprints_changed(
    stored: dict | None,
    current: dict,
) -> tuple[bool, list[str]]:
    """C.R06：比较存储的指纹与当前指纹。

    Returns:
        ``(changed, changed_fields)`` -- 是否有变化，以及变化的字段名列表。

    向后兼容：无存储指纹（旧实例 / 首次部署）时不强制重建，
    指纹将在下次 ``host_container`` 成功后写入。
    """
    if not stored:
        return False, []
    changed_fields = []
    for key in ("sourceHash", "planHash", "configHash", "imageId"):
        stored_val = stored.get(key, "")
        current_val = current.get(key, "")
        if stored_val != current_val:
            changed_fields.append(key)
    return bool(changed_fields), changed_fields


def _snapshot_attempt(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
) -> dict:
    """C.R04：Prepare 阶段快照--在 attempt 执行前捕获可恢复状态。

    快照内容：
    - manifest 关键字段（selectedPlanId, kind, runtime, servingMode, entry,
      sourceSubdir, container, network, capabilityContract）
    - 生成文件内容（compose.yaml, Dockerfile, .env, alias.conf）--若文件存在
    - 端口分配（hostPort from manifest.container）
    issue #21 纵深防御：别名片段 + network.routeMode/routeHost 一并入快照，
    避免将来新回滚路径漏掉已验证别名。

    返回 dict 可直接序列化。
    """
    snapshot: dict = {
        "manifestFields": {
            "selectedPlanId": getattr(manifest, "selectedPlanId", None),
            "kind": _enum_value(manifest.kind),
            "runtime": _enum_value(manifest.runtime),
            "servingMode": _enum_value(manifest.servingMode),
            "entry": manifest.entry.model_dump() if manifest.entry else None,
            "sourceSubdir": manifest.sourceSubdir,
            "container": manifest.container.model_dump() if manifest.container else None,
            "network": manifest.network.model_dump() if manifest.network else None,
            "capabilityContract": getattr(manifest, "capabilityContract", None),
        },
        "files": {},
        "unreadableFiles": [],
        # BUG-510：捕获 attempt 前实例登记的端口，供回滚精确释放“本轮新分配”端口。
        "ports": _instance_ports_safe(registry, instance_id),
    }

    # 快照生成文件内容
    for name, path in [
        ("compose.yaml", workspace.app_compose_path(instance_id)),
        ("Dockerfile", workspace.app_dockerfile_path(instance_id)),
        (".env", workspace.app_env_path(instance_id)),
        ("lwa_static_wsgi.py", workspace.app_docker(instance_id) / "lwa_static_wsgi.py"),
        ("alias.conf", workspace.app_alias_config(instance_id)),
    ]:
        # 防御 MagicMock 测试环境：只处理真实 Path
        if not isinstance(path, Path):
            continue
        if path.is_file():
            try:
                snapshot["files"][name] = path.read_text(encoding="utf-8")
            except Exception as exc:  # noqa: BLE001
                snapshot["unreadableFiles"].append(name)
                log.debug("实例 %s 快照文件 %s 失败：%s", instance_id, name, exc)

    return snapshot


def _instance_ports_safe(registry: Registry, instance_id: str) -> list[int]:
    """读取实例当前登记的端口；registry 不可用/无该方法时返回空列表。

    防御 MagicMock 等测试替身：``instance_ports`` 缺失或返回非列表时按空处理。
    """
    method = getattr(registry, "instance_ports", None)
    if not callable(method):
        return []
    try:
        ports = method(instance_id)
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(ports, (list, tuple, set)):
        return []
    out: list[int] = []
    for p in ports:
        try:
            out.append(int(p))
        except (TypeError, ValueError):
            continue
    return out


def _restore_from_snapshot(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    snapshot: dict,
) -> tuple[list[str], list[str]]:
    """C.R04：从快照恢复--按逆序恢复生成文件和 manifest 字段。

    返回 (restored_items, residual_items)。
    任一步失败后记录残留项但继续尝试后续步骤（best-effort 恢复）。
    """
    from local_webpage_access.models import (
        ContainerConfig,
        EntryConfig,
        Kind,
        NetworkConfig,
        Runtime,
        ServingMode,
    )

    restored: list[str] = []
    residuals: list[str] = []

    # 逆序恢复：先恢复生成文件，再恢复 manifest 字段

    # 1. 恢复生成文件（覆盖或删除本次 attempt 生成的文件）
    files = snapshot.get("files", {})
    file_paths = {
        "Dockerfile": workspace.app_dockerfile_path(instance_id),
        "compose.yaml": workspace.app_compose_path(instance_id),
        ".env": workspace.app_env_path(instance_id),
        "lwa_static_wsgi.py": workspace.app_docker(instance_id) / "lwa_static_wsgi.py",
        "alias.conf": workspace.app_alias_config(instance_id),
    }
    for name in ("Dockerfile", "compose.yaml", ".env", "lwa_static_wsgi.py", "alias.conf"):
        path = file_paths[name]
        # 防御 MagicMock 测试环境：只处理真实 Path
        if not isinstance(path, Path):
            continue
        if name in snapshot.get("unreadableFiles", []):
            residuals.append(f"file:{name}（快照读取失败，未恢复）")
        elif name in files:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(files[name], encoding="utf-8")
                restored.append(f"file:{name}")
            except Exception as exc:  # noqa: BLE001
                log.warning("实例 %s 恢复文件 %s 失败：%s", instance_id, name, exc)
                residuals.append(f"file:{name}（恢复失败：{exc}）")
        else:
            # 仅当快照能证明文件原本不存在时才删除本次生成物；读取失败必须保留现场。
            if path.is_file():
                try:
                    path.unlink()
                    restored.append(f"file:{name}:removed")
                except Exception as exc:  # noqa: BLE001
                    residuals.append(f"file:{name}（删除失败：{exc}）")

    # 2. 恢复 manifest 关键字段
    mf = snapshot.get("manifestFields", {})
    try:
        if mf.get("selectedPlanId"):
            manifest.selectedPlanId = mf["selectedPlanId"]
        if mf.get("kind"):
            try:
                manifest.kind = Kind(mf["kind"])
            except ValueError:
                pass
        if mf.get("runtime"):
            try:
                manifest.runtime = Runtime(mf["runtime"])
            except ValueError:
                pass
        if mf.get("servingMode"):
            try:
                manifest.servingMode = ServingMode(mf["servingMode"])
            except ValueError:
                pass
        if mf.get("entry"):
            manifest.entry = EntryConfig(**mf["entry"])
        if mf.get("sourceSubdir") is not None:
            manifest.sourceSubdir = mf["sourceSubdir"]
        if mf.get("container"):
            manifest.container = ContainerConfig(**mf["container"])
        if mf.get("network"):
            manifest.network = NetworkConfig(**mf["network"])
        if mf.get("capabilityContract"):
            manifest.capabilityContract = mf["capabilityContract"]
        manifest.touch()
        manifest_path = workspace.app_manifest_path(instance_id)
        if isinstance(manifest_path, Path):
            manifest.save(manifest_path)
        restored.append("manifest")
    except Exception as exc:  # noqa: BLE001
        log.warning("实例 %s 恢复 manifest 失败：%s", instance_id, exc)
        residuals.append(f"manifest（恢复失败：{exc}）")

    return restored, residuals


def _rollback_attempt(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    *,
    attempt_id: str,
    snapshot: dict | None = None,
    side_effect_records: list | None = None,
    side_effects_auto_recoverable: bool = True,
) -> Any:
    """Gate-C C.06/C.R04/C.R05：回滚单次 attempt 的基础设施状态。

    回滚范围（§6.5 候选切换事务 Rollback 阶段）+ C.R04 扩展：
    - 容器（``docker compose down``）
    - 端口（释放本次 attempt 新分配的端口）
    - 生成文件（compose.yaml / Dockerfile / .env / alias.conf -- 从快照恢复或删除）
    - manifest 选中状态（selectedPlanId / kind / runtime / entry / network 等-- 从快照恢复）

    逆序恢复：manifest -> 文件 -> 端口 -> 容器。

    **回滚边界**（§6.5）：
    ``rollback_succeeded`` 只表示已声明的回滚步骤全部成功，不得解释为
    "系统没有任何副作用"。数据库 schema/data、外部服务写入不因容器 down 自动恢复。
    ``automatic_fallback_safe`` 仅当确认本次 attempt 未执行不可逆操作时才为 True。

    CHK-192/P1：``automaticFallbackSafe`` 不再恒为 False。当回滚成功且
    容器从未启动（build 阶段失败）或项目不需要迁移时，标记为 True，
    允许 auto-equivalent 降级。容器已启动且项目需要迁移时保守标记 False。

    C.R04：``residualItems`` 记录未能恢复的残留项，``snapshotData`` 存储 Prepare 快照。
    若任一步失败，停止自动 fallback 并在 residuals 中列出。
    """
    from local_webpage_access.models import RollbackResult, SideEffectRecord

    rolled_back: list[str] = []
    residuals: list[str] = []
    container_was_running = False

    # 1. 回滚容器（最先执行--停止可能正在运行的副作用）
    try:
        from local_webpage_access.docker_runtime import DockerRuntime

        runtime = DockerRuntime(workspace, registry)
        running = runtime.is_running(instance_id)
        # BUG-1053：启动即崩的容器处在 restarting（偶尔 exited），is_running 为 False，
        # 但容器与网络已经创建。回滚必须把它 down 掉——否则下一步恢复/删除本次生成的
        # compose.yaml 之后，remove 再也定位不到它，留下重启循环的容器和专用网络。
        state = None if running else _existing_container_state(runtime, instance_id)
        if running or state is not None:
            # 已启动过（可能跑过迁移）：除 created 之外的任何状态都算启动过。
            container_was_running = running or state != "created"
            runtime.down(instance_id)
            rolled_back.append("container")
    except Exception as exc:  # noqa: BLE001
        # 容器 down 失败：只有容器确实在运行但无法停止时才算残留。
        # Docker 不可用或容器不存在 -> 不影响回滚完整性。
        if container_was_running:
            log.warning("实例 %s 回滚容器失败（容器在运行但无法停止）：%s", instance_id, exc)
            residuals.append(f"container（down 失败：{exc}）")
        else:
            # 评审-组2（复核后不修）：is_running 抛错（Docker 不可用）时无可靠
            # 判据区分「容器在跑但探测失败」与「docker 不可用且容器从未启动」；
            # 一律保守记残留会误禁构建期失败后的合法跨形态自动降级
            # （Gate-C 测试锁定的行为），误伤大于收益。维持原语义，仅记日志。
            log.debug("实例 %s 回滚容器跳过（Docker 不可用或容器未运行）：%s", instance_id, exc)

    # 2. 回滚端口（仅释放本次 attempt 新分配的，BUG-510）
    try:
        from local_webpage_access.ports import PortAllocator

        allocator = PortAllocator(config, registry)
        # BUG-510：不能再拿 containerId 是否为空当“本轮新分配”的代理——重建会先清
        # containerId，复用的旧端口会被误释放（破坏 BUG-045/182 复用保留契约）。
        # 改为与快照前的端口登记做差集，只释放本轮真正新增的端口。
        snapshot_ports = (snapshot or {}).get("ports")
        if snapshot_ports is not None:
            prev_ports = set(snapshot_ports)
            for port in _instance_ports_safe(registry, instance_id):
                if port not in prev_ports:
                    allocator.release(port)
                    rolled_back.append("port")
        # snapshot 无端口信息时不释放：host_container 已按 fresh_port 自行回滚。
    except Exception as exc:  # noqa: BLE001
        log.debug("实例 %s 回滚端口跳过：%s", instance_id, exc)
        # 端口释放失败不算严重残留（可能是首次部署无端口）

    # 3. C.R04：从快照恢复生成文件和 manifest 字段
    if snapshot is not None:
        restored, file_residuals = _restore_from_snapshot(
            workspace,
            registry,
            instance_id,
            manifest,
            snapshot,
        )
        rolled_back.extend(restored)
        residuals.extend(file_residuals)
    else:
        # 无快照（旧路径或兼容模式）-- manifest 不恢复原值
        # 失败诊断需要写入 manifest.lastError
        pass

    rollback_ok = len(rolled_back) > 0 or not _has_active_resources(
        workspace, registry, instance_id
    )
    # C.R04：有残留项时回滚不算完全成功
    if residuals:
        rollback_ok = False

    # CHK-192/P1：判断 automaticFallbackSafe
    # - 容器从未启动（build 阶段失败）-> 不可能执行迁移 -> safe
    # - 容器已启动但项目不需要迁移 -> safe
    # - 容器已启动且项目需要迁移 -> 可能已执行不可逆操作 -> unsafe
    # C.R04：有残留项时也不 safe
    # C.R05：有不可自动恢复的副作用时也不 safe
    contract = getattr(manifest, "capabilityContract", None)
    requires_migrations = False
    if isinstance(contract, dict):
        requires_migrations = contract.get("requiresMigrations", False)
    automatic_fallback_safe = rollback_ok and (not container_was_running or not requires_migrations)
    # C.R05：副作用不可自动恢复时覆盖为 False
    if not side_effects_auto_recoverable:
        automatic_fallback_safe = False

    # C.R05：构建副作用摘要
    se_summaries: list[str] = []
    if side_effect_records:
        for r in side_effect_records:
            if isinstance(r, dict):
                kind = r.get("kind", "unknown")
                desc = r.get("description", "")
                auto = r.get("autoRecoverable", False)
                se_summaries.append(f"{kind}:{desc[:80]}（autoRecoverable={auto}）")
            else:
                se_summaries.append(str(r))

    return RollbackResult(
        attemptId=attempt_id,
        rollbackSucceeded=rollback_ok,
        rolledBackItems=rolled_back,
        externalSideEffects=se_summaries,
        automaticFallbackSafe=automatic_fallback_safe,
        residualItems=residuals,
        snapshotData=snapshot,
        sideEffectRecords=[
            SideEffectRecord(**r) if isinstance(r, dict) else r for r in (side_effect_records or [])
        ],
    )


def _existing_container_state(runtime: Any, instance_id: str) -> str | None:
    """容器不在 running 时的状态（``restarting`` / ``exited`` / …）；无容器返回 None。

    BUG-1053：回滚不能把「不在 running」等同于「没有容器」。观测失败同样返回
    None——与 :meth:`DockerRuntime.is_running` 抛错时一样，没有可靠判据就不臆断
    容器存在。测试替身返回的不是真实观测快照，同样按无容器处理。
    """
    from local_webpage_access.docker_runtime import ContainerStatus

    try:
        status = runtime.status(instance_id)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(status, ContainerStatus):
        return None
    return status.state or ""


def _has_active_resources(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
) -> bool:
    """检查实例是否有活跃容器。

    评审-组2：docstring 原写"容器或端口登记"与实现不符——**有意**只查容器：
    端口登记在 stop 后按 BUG-045 语义保留（供复用），若计入会把绝大多数
    回滚判为"仍有活跃资源"而永久禁止 auto-equivalent 降级。修正文档而非行为。
    """
    try:
        from local_webpage_access.docker_runtime import DockerRuntime

        runtime = DockerRuntime(workspace, registry)
        if runtime.is_running(instance_id):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _infer_failure_layer(exc: Exception) -> str:
    """Gate-C C.08：从异常推断失败层。"""
    exc_str = str(exc).lower()
    if "build" in exc_str or "dockerfile" in exc_str:
        return "build"
    if "health" in exc_str or "probe" in exc_str or "wait" in exc_str:
        return "health"
    if "up" in exc_str and "compose" in exc_str:
        return "start"
    if "port" in exc_str:
        return "start"
    return "build"


def _suggest_fix(exc: Exception) -> str:
    """Gate-C C.08：从异常推断修复建议。"""
    exc_str = str(exc).lower()
    if "bun.lock" in exc_str or "bun 工具链" in exc_str:
        return "缺少 bun 工具链或 bun monorepo 超出当前托管形态，不要把失败归因于 Dockerfile 语法"
    if "未找到可托管的 html" in exc_str or "hosting_error" in exc_str:
        return "静态托管未找到 HTML；若源码含 bun.lock/官方 Dockerfile，说明未走对应工具链或容器路径，而非 Dockerfile 语法错误"
    if "dockerfile" in exc_str and "语法" in exc_str:
        return "检查 Dockerfile 语法与源码兼容性"
    if "port" in exc_str:
        return "检查端口占用或手动指定端口"
    if "build" in exc_str:
        return "检查构建依赖、源码与 Dockerfile 兼容性"
    if "health" in exc_str:
        return "检查应用启动逻辑与健康探针配置"
    return "检查源码、Dockerfile 或手动配置"


class FallbackConfirmationRequired(LwaError):
    """Gate-C C.07：需要用户确认才能降级到等价候选。

    非交互调用收到此异常后，由调用方决定是否携带明确的计划选择重试
    （``fallback_policy="auto-equivalent"``）。

    该结果**不是**部署成功，也不应被折叠为普通诊断失败。
    """

    def __init__(
        self,
        instance_id: str,
        *,
        primary_failure: str = "",
        equivalent_candidates: list[dict] | None = None,
    ) -> None:
        self.instance_id = instance_id
        self.primary_failure = primary_failure
        self.equivalent_candidates = equivalent_candidates or []
        candidate_desc = ", ".join(
            f"#{c.get('index', '?')}({c.get('kind', '?')})" for c in (equivalent_candidates or [])
        )
        msg = (
            f"实例 {instance_id} top-1 候选部署失败（{primary_failure[:100]}），"
            f"存在 {len(self.equivalent_candidates)} 个等价 fallback 候选"
            f"（{candidate_desc}）。需用户确认后降级。"
        )
        super().__init__(msg, instance_id=instance_id)


def _enum_value(val: Any) -> str:
    """从枚举或字符串获取小写字符串值（兼容 Kind/ServingMode/Runtime 枚举）。"""
    if val is None:
        return ""
    # 枚举成员：优先 .value；字符串直接返回
    value = getattr(val, "value", val)
    return str(value)


def _dict_capability_family(candidate: dict) -> str:
    """推断候选字典的能力族（与 ``_candidate_capability_family`` 对齐）。

    候选字典来自 ``DeploymentCandidate.model_dump()``，可能有 ``form`` 字段
    （candidate_generator 设置）也可能没有（旧版/手写）。优先用 ``form``，
    缺失时用 ``kind`` + ``servingMode`` 做代理判断。
    """
    kind = str(candidate.get("kind", "")).lower()
    form = str(candidate.get("form", "")).lower()
    serving_mode = str(candidate.get("servingMode", "")).lower()
    # 优先用 form（candidate_generator 会设置）
    if kind in ("python", "node") and form in ("backend-container", "fullstack-sqlite"):
        return "backend"
    if form == "frontend-static":
        return "frontend"
    # form 缺失时用 kind + servingMode（与 _candidate_capability_family 一致）
    if serving_mode == "container" and kind in ("python", "node"):
        return "backend"
    if kind == "node" and serving_mode == "shared_static":
        return "frontend"
    return "static"


def _capabilities_equivalent(primary: str, candidate: str) -> bool:
    """两个能力族是否等价（可互相降级）。

    IMP-058 §6.1.1 硬性约束：backend 不得降级到 static/frontend。
    backend 只与 backend 等价；static/frontend 之间互相等价。
    """
    if primary == "backend":
        return candidate == "backend"
    # static / frontend 之间允许互相降级（纯静态站点族）
    return candidate in ("static", "frontend")


# ---- C.R01/C.R02：部署计划执行与能力契约等价 -----------------------------------


def _get_fallback_plans(manifest: InstanceManifest) -> list[dict]:
    """C.R01：从 manifest 读取可降级的部署计划列表。

    优先读取 ``deploymentPlans``（Gate-C C.02 产物），过滤掉 primary 和 diagnostic。
    若 ``deploymentPlans`` 为空，回退到 ``deploymentCandidates``（向后兼容）。

    返回的每个 dict 是一个 ``DeploymentPlan.model_dump()`` 或扁平候选 dict。
    """
    plans = getattr(manifest, "deploymentPlans", None) or []
    if plans:
        # 过滤：只保留 alternate/fallback tier，排除 primary（已尝试）和 diagnostic
        fallback_plans = [p for p in plans if p.get("confidenceTier") in ("alternate", "fallback")]
        if fallback_plans:
            return fallback_plans
        return []  # 有 plans 但无可用 fallback

    # 向后兼容：回退到扁平候选
    return list(getattr(manifest, "deploymentCandidates", []) or [])


def _plan_to_candidate_dict(plan_dict: dict) -> dict:
    """C.R01：从 DeploymentPlan 提取主运行组件的关键字段，转为候选 dict。

    用于 ``_apply_candidate_and_host`` -- 该函数期望 kind/runtime/entry/sourceSubdir
    等扁平字段。从计划的 primary runtime component 提取这些字段。
    """
    components = plan_dict.get("components", [])
    # 找到 runtime 或 build-and-runtime 组件
    runtime_comp = next(
        (c for c in components if c.get("role") in ("runtime", "build-and-runtime")),
        None,
    )
    if runtime_comp is None:
        # 兜底：取第一个组件
        runtime_comp = components[0] if components else {}

    # 从 componentId 推断 kind
    comp_id = str(runtime_comp.get("componentId", ""))
    if comp_id.startswith("python"):
        kind = "python"
    elif comp_id.startswith("node"):
        kind = "node"
    elif comp_id.startswith("static"):
        kind = "static"
    else:
        kind = "python"

    # 从 startCommand 推断 entry
    start_cmd = runtime_comp.get("startCommand") or {}
    entry: dict = {}
    if start_cmd.get("shell"):
        entry["start"] = start_cmd["shell"]
    elif start_cmd.get("argv"):
        entry["start"] = " ".join(start_cmd["argv"])
    build_cmd = runtime_comp.get("buildCommand") or {}
    if build_cmd.get("shell"):
        entry["build"] = build_cmd["shell"]
    elif build_cmd.get("argv"):
        entry["build"] = " ".join(build_cmd["argv"])
    if runtime_comp.get("buildOutputDir"):
        entry["buildOutputDir"] = runtime_comp["buildOutputDir"]

    # runtime/servingMode 推断
    if kind == "static":
        runtime = "shared-static"
        serving_mode = "shared-static"
    else:
        runtime = "docker-compose"
        serving_mode = "container"

    return {
        "kind": kind,
        "runtime": runtime,
        "servingMode": serving_mode,
        "entry": entry,
        "sourceSubdir": runtime_comp.get("sourceSubdir"),
        "internalPort": runtime_comp.get("internalPort"),
        "confidenceTier": plan_dict.get("confidenceTier", "fallback"),
        "form": plan_dict.get("planId", "").replace("plan-", ""),
    }


def _plan_capability_contract(plan_dict: dict) -> dict:
    """C.R02：从 DeploymentPlan 提取 CapabilityContract dict。"""
    return plan_dict.get("capabilityContract") or {}


def _manifest_capability_contract(manifest: InstanceManifest) -> dict:
    """C.R02：从 manifest 获取 top-1 计划的 CapabilityContract。

    优先使用 manifest.capabilityContract（导入期存储），
    否则从 deploymentPlans[0] 提取。
    """
    contract = getattr(manifest, "capabilityContract", None)
    if contract and isinstance(contract, dict):
        return contract
    plans = getattr(manifest, "deploymentPlans", None) or []
    if plans:
        return _plan_capability_contract(plans[0])
    return {}


def _contracts_equivalent(contract_a: dict, contract_b: dict) -> bool:
    """C.R02：比较两个 CapabilityContract 是否完全等价。

    两个计划只有 required capabilities 完全相同时才可互相降级。
    - servesApi 不同 -> 不等价（API 能力不可丢失）
    - requiresDatabase 不同 -> 不等价（数据库能力不可丢失）
    - requiresMigrations 不同 -> 不等价（迁移能力不可丢失）
    - servesUi 不同但其他三个相同 -> 不等价（UI 能力不可丢失）

    对于无 contract 的旧候选（向后兼容），回退到 3-value family 比较。
    """
    if not contract_a or not contract_b:
        # 无 contract 信息 -> 无法精确比较，返回 False（保守策略）
        # 调用方应回退到 _capabilities_equivalent
        return False

    return (
        contract_a.get("servesApi", False) == contract_b.get("servesApi", False)
        and contract_a.get("requiresDatabase", False) == contract_b.get("requiresDatabase", False)
        and contract_a.get("requiresMigrations", False)
        == contract_b.get("requiresMigrations", False)
        and contract_a.get("servesUi", False) == contract_b.get("servesUi", False)
    )


def _contract_diff(contract_a: dict, contract_b: dict) -> str:
    """C.R02：生成两个 CapabilityContract 之间的差异描述。"""
    diffs = []
    for key in ("servesApi", "requiresDatabase", "requiresMigrations", "servesUi"):
        a_val = contract_a.get(key, False)
        b_val = contract_b.get(key, False)
        if a_val != b_val:
            diffs.append(f"{key}: {a_val} -> {b_val}")
    return "; ".join(diffs)


def _apply_plan_and_host(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    plan_dict: dict,
    host_fn: Any,
) -> InstanceManifest:
    """C.R01：将 fallback 部署计划应用到 manifest 并重新尝试 host。

    如果 plan_dict 是 DeploymentPlan（有 ``components``），提取 primary runtime
    组件并转为候选 dict，再委托 ``_apply_candidate_and_host``。
    如果 plan_dict 已经是扁平候选（无 ``components``），直接委托。

    同时更新 manifest.selectedPlanId 以反映当前选中的计划。
    """
    # 如果已经是扁平候选（向后兼容），直接走旧路径
    if "components" not in plan_dict:
        return _apply_candidate_and_host(
            workspace,
            config,
            registry,
            instance_id,
            manifest,
            plan_dict,
            host_fn,
        )

    # C.R01：DeploymentPlan -> 提取 primary runtime component -> 候选 dict
    candidate_dict = _plan_to_candidate_dict(plan_dict)

    # 更新 selectedPlanId
    plan_id = plan_dict.get("planId")
    if plan_id:
        manifest.selectedPlanId = plan_id
        # C.R06：同步更新 selectedPlanHash
        manifest.selectedPlanHash = _compute_plan_fingerprint(plan_dict)
        registry.add_event(
            instance_id,
            "lifecycle_stage",
            f"C.R01 选中部署计划：{plan_id}（tier={plan_dict.get('confidenceTier', 'fallback')}）",
        )

    # 更新 capabilityContract（如果计划携带了新的契约）
    new_contract = _plan_capability_contract(plan_dict)
    if new_contract:
        manifest.capabilityContract = new_contract

    return _apply_candidate_and_host(
        workspace,
        config,
        registry,
        instance_id,
        manifest,
        candidate_dict,
        host_fn,
    )


def _apply_candidate_and_host(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    manifest: InstanceManifest,
    candidate_dict: dict,
    host_fn: Any,
) -> InstanceManifest:
    """Gate-C C.03：将 fallback 候选应用到 manifest 并重新尝试 host。

    只覆盖与部署相关的字段（kind/runtime/entry/sourceSubdir），保留
    id/name/data/路径别名等用户数据。
    """
    # 应用候选配置到 manifest
    from local_webpage_access.models import EntryConfig, Kind, Runtime, ServingMode

    candidate_kind = candidate_dict.get("kind")
    candidate_runtime = candidate_dict.get("runtime", "").replace("-", "_")
    candidate_entry = candidate_dict.get("entry", {})

    if candidate_kind:
        try:
            manifest.kind = Kind(candidate_kind)
        except ValueError:
            pass
    if candidate_runtime:
        try:
            rt = Runtime(candidate_runtime.replace("_", "-"))
            manifest.runtime = rt
            manifest.servingMode = (
                ServingMode.SHARED_STATIC if rt == Runtime.SHARED_STATIC else ServingMode.CONTAINER
            )
        except ValueError:
            pass
    if candidate_entry:
        manifest.entry = EntryConfig(**candidate_entry)
    if "sourceSubdir" in candidate_dict:
        # 评审-组2：仅当候选带子目录时才覆盖，会保留旧值而无法清回 None；
        # 改为显式键存在性判定（含 None 赋值）。
        manifest.sourceSubdir = candidate_dict.get("sourceSubdir")

    manifest.touch()
    manifest.save(workspace.app_manifest_path(instance_id))

    return host_fn(workspace, config, registry, instance_id)


def _write_diagnosis(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    report: Any,
) -> None:
    """Gate-C C.08：将诊断报告写入 manifest.lastError + registry 事件。

    Layer 4 诊断包含每个 attempt 的：
    - 失败层（preflight / build / start / health / api）
    - 失败原因
    - 回滚结果（C.06）
    - 能力差异（C.01/C.07）
    - 修复建议
    """
    lines = []
    lines.append(f"部署诊断（{report.overallStatus}）：")
    lines.append(f"  尝试了 {len(report.candidatesTried)} 个候选")
    for d in report.candidatesTried:
        tier_label = f"[{d.candidateTier}]" if d.candidateTier else ""
        lines.append(
            f"  候选 {d.candidateIndex} {tier_label}: "
            f"{d.failureLayer} 阶段失败 — {d.failureReason[:120]}"
        )
        # C.06：回滚结果
        if d.rollback:
            rb = d.rollback
            lines.append(
                f"    回滚: {'成功' if rb.rollbackSucceeded else '失败'}"
                f"（{', '.join(rb.rolledBackItems) or '无'}）"
            )
            if rb.externalSideEffects:
                lines.append(f"    ⚠️ 残余副作用: {', '.join(rb.externalSideEffects)}")
        # C.01/C.07：能力差异
        if d.capabilityDiff:
            lines.append(f"    能力差异: {d.capabilityDiff}")
    if report.recommendedAction:
        lines.append(f"  建议：{report.recommendedAction}")

    diagnosis_text = "\n".join(lines)[:2000]

    try:
        manifest = _load(workspace, instance_id)
        manifest.lastError = diagnosis_text
        manifest.status = Status.FAILED
        manifest.touch()
        manifest.save(workspace.app_manifest_path(instance_id))
    except Exception:  # noqa: BLE001
        log.warning("实例 %s 写入诊断 manifest 失败", instance_id)

    registry.update_status(instance_id, Status.FAILED.value, last_error=diagnosis_text[:500])
    registry.add_event(
        instance_id,
        "diagnosis",
        f"Gate-C 诊断：{len(report.candidatesTried)} 个候选全部失败",
    )


def stop_instance_op(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    expected_revision: int | None = None,
) -> InstanceManifest:
    """停止实例（WBS-17.02）。最终 ``desiredState=stopped``。

    容器：``compose stop``；静态：禁用网关 + 释放端口。**不删容器与数据**。
    """
    from local_webpage_access.hosting import stop_instance

    with instance_lock(workspace, instance_id):
        _ensure_revision_locked(registry, instance_id, expected_revision)
        return stop_instance(workspace, config, registry, instance_id)


@dataclass
class EnvRecordResult:
    """``lwa env record`` 结果。只含键名，不含任何环境取值。"""

    instance_id: str
    recorded: bool = False
    already_recorded: bool = False
    matches: bool = True
    changed: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unverifiable: list[str] = field(default_factory=list)
    env_file_absent: bool = False


def record_instance_env(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    *,
    force: bool = False,
) -> EnvRecordResult:
    """issue #154：为 v2 基线旧实例补记 last-good 业务环境（官方迁移路径）。

    读取运行容器 ``Config.Env``，与 ``docker/.env.local`` 逐键比对：全部一致才写
    ``.env-good``（0600 + ``recorded``）。任何差异/无法证明的键默认拒绝并只列键名；
    ``force=True`` 表示用户已核对并显式确认，仍记审计事件（含键名，不含取值）。
    已有记录时不覆盖（幂等 no-op）。持实例锁，与生命周期操作互斥。
    """
    from local_webpage_access import rebuild_txn
    from local_webpage_access.docker_runtime import DockerRuntime
    from local_webpage_access.errors import DockerError

    with instance_lock(workspace, instance_id):
        manifest_path = workspace.app_manifest_path(instance_id)
        if not manifest_path.is_file():
            raise LifecycleError(f"实例 {instance_id} 不存在", instance_id=instance_id)
        manifest = InstanceManifest.load(manifest_path)
        if manifest.container is None:
            raise LifecycleError(
                f"实例 {instance_id} 不是容器实例，没有需要记录的容器业务环境",
                instance_id=instance_id,
            )
        result = EnvRecordResult(instance_id=instance_id)
        good_dir = workspace.app_docker(instance_id) / rebuild_txn.LAST_GOOD_DIRNAME
        if (good_dir / "recorded").is_file():
            result.already_recorded = True
            return result

        try:
            container_env = DockerRuntime(workspace, registry).container_env(instance_id)
        except DockerError as exc:
            raise LifecycleError(
                f"无法读取实例 {instance_id} 的容器环境，未记录：{exc}", instance_id=instance_id
            ) from exc
        if container_env is None:
            raise LifecycleError(
                f"实例 {instance_id} 没有可比对的容器（需要已创建的旧容器；"
                "容器不存在时无需迁移，直接 lwa start / rebuild 即可）",
                instance_id=instance_id,
            )

        env_local = workspace.app_env_local_path(instance_id)
        if env_local.is_file():
            values, unverifiable = rebuild_txn.parse_env_file(env_local)
            diff = rebuild_txn.compare_env_to_container(values, unverifiable, container_env)
            result.changed, result.missing = diff.changed, diff.missing
            result.unverifiable = diff.unverifiable
            result.matches = diff.matches
        else:
            compose = workspace.app_compose_path(instance_id)
            references = compose.is_file() and ".env.local" in compose.read_text(encoding="utf-8")
            result.env_file_absent = True
            result.matches = not references  # 引用却缺文件：容器可能带有值，无法证明
        if not result.matches and not force:
            raise LifecycleError(_env_record_refusal(instance_id, result), instance_id=instance_id)

        rebuild_txn.save_last_good_env(workspace, instance_id)
        result.recorded = True
        if result.matches:
            message = "last-good 业务环境已由 lwa env record 补记（运行容器环境与 .env.local 逐键一致）"
        else:
            parts = [
                f"取值不同：{', '.join(result.changed)}" if result.changed else "",
                f"容器缺失：{', '.join(result.missing)}" if result.missing else "",
                f"无法验证：{', '.join(result.unverifiable)}" if result.unverifiable else "",
                "引用 .env.local 但文件缺失" if result.env_file_absent else "",
            ]
            message = (
                "last-good 业务环境由 lwa env record --force 在用户确认下补记，"
                "与运行容器存在差异（" + "；".join(p for p in parts if p) + "）"
            )
        registry.add_event(instance_id, "env_record", message)
        return result


def _env_record_refusal(instance_id: str, result: EnvRecordResult) -> str:
    lines = [f"实例 {instance_id} 的 .env.local 与运行中容器环境不一致，未记录 last-good（只列键名）："]
    if result.env_file_absent:
        lines.append("  - compose 引用 .env.local 但文件缺失，无法证明容器环境")
    if result.changed:
        lines.append(f"  - 取值不同：{', '.join(result.changed)}")
    if result.missing:
        lines.append(f"  - 容器中缺失：{', '.join(result.missing)}")
    if result.unverifiable:
        lines.append(f"  - 无法验证（含 $ 插值或继承宿主环境）：{', '.join(result.unverifiable)}")
    lines.append(
        "请先把 .env.local 恢复为上次成功部署的内容；确认现场文件确实可信且接受风险时，"
        f"可加 --force 显式记录：lwa env record {instance_id} --force"
    )
    return "\n".join(lines)


def restart_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    expected_revision: int | None = None,
    expected_desired_state: str | None = None,
    ignore_alias_guard: bool = False,
) -> InstanceManifest:
    """重启实例（WBS-17.03）。

    在同一把锁内完成，保证原子性。容器实例按收敛决策走轻量 start（先 stop
    再 start）/ runtime recreate / full rebuild（build-first）；静态/前端实例
    与 rebuild 一致走「先建后切」（BUG-864：构建成功前不拆除旧服务）。
    IMP-021：重启后若实例有路径别名且 hostPort 发生漂移，重写别名片段并 reload。
    """
    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        uses_visibility_model,
    )

    assert_workspace_startable(workspace, config)
    if uses_visibility_model(config):
        from local_webpage_access.visibility_service import verify_workspace_host

        verify_workspace_host(registry, workspace=workspace, config=config)

    with instance_lock(workspace, instance_id):
        _ensure_revision_locked(registry, instance_id, expected_revision)
        locked_manifest = _load(workspace, instance_id)
        if expected_desired_state is not None:
            expected_desired = str(expected_desired_state).strip().lower()
            actual_desired = str(
                getattr(locked_manifest.desiredState, "value", locked_manifest.desiredState)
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
        prior_operation = locked_manifest.lastOperation
        operation = {
            "kind": "restart", "status": "running", "startedAt": now_iso(), "source": "restart"
        }
        registry.update_last_operation(instance_id, {**operation, "pid": os.getpid()})
        try:
            result = _restart_instance_locked(
                workspace, config, registry, instance_id, ignore_alias_guard=ignore_alias_guard
            )
        except Exception as exc:
            failed = {
                **operation, "status": "failed", "finishedAt": now_iso(), "error": str(exc)[:500]
            }
            # 内部部署失败可能已有更完整的回滚信息，保留它且不覆盖实例状态。
            with contextlib.suppress(Exception):
                current = _load(workspace, instance_id)
                previous = current.lastOperation or {}
                if previous != prior_operation and previous.get("status") in ("failed", "cancelled"):
                    failed = {**previous, "requestedAction": "restart"}
                current.lastOperation = failed
                if failed.get("error"):
                    current.lastError = str(failed.get("error"))[:500]
                current.save(workspace.app_manifest_path(instance_id))
            registry.update_last_operation(instance_id, failed)
            # M22：操作失败原因持久化到操作错误列与 manifest.lastError
            # （观测错误另存，观测不得抹掉它）。
            with contextlib.suppress(Exception):
                registry.update_last_error(
                    instance_id, str(failed.get("error") or "")[:500]
                )
            raise
        result.lastOperation = _restart_final_operation(result, operation)
        if result.lastOperation.get("status") == "failed":
            error_text = str(result.lastOperation.get("error") or "")[:500]
            result.lastError = error_text or result.lastError
        else:
            # M22：重启真正成功时同时清除 manifest.lastError 与操作错误列；
            # 观测错误/观测说明保留（由观测成功路径单独清理）。
            result.lastError = None
        result.save(workspace.app_manifest_path(instance_id))
        registry.update_last_operation(instance_id, result.lastOperation)
        with contextlib.suppress(Exception):
            if result.lastOperation.get("status") == "failed":
                registry.update_last_error(
                    instance_id, str(result.lastOperation.get("error") or "")[:500]
                )
            else:
                registry.update_last_error(instance_id, None)
        return result


def _restart_final_operation(
    result: InstanceManifest, operation: dict[str, Any]
) -> dict[str, Any]:
    """按返回部署状态/验证结论决定 restart 操作终态，避免验证失败却记为成功。"""
    final = {**operation, "finishedAt": now_iso()}
    verification = getattr(result, "verificationSummary", None)
    verification_failed = (
        isinstance(verification, dict)
        and str(verification.get("overallStatus") or "").strip().lower() == "failed"
    )
    if result.status == Status.FAILED or verification_failed:
        error = (
            result.lastError
            or (
                verification.get("error")
                if isinstance(verification, dict)
                else None
            )
            or "重启后验证未通过"
        )
        final.update({"status": "failed", "error": str(error)[:500]})
    else:
        final["status"] = "succeeded"
    return final


def _restart_instance_locked(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    ignore_alias_guard: bool = False,
) -> InstanceManifest:
    """``restart_instance`` 的已持锁实现（供 recover 等复用，避免文件锁重入）。"""
    from local_webpage_access.docker_runtime import DockerRuntime
    from local_webpage_access.hosting import (
        host_instance,
        start_container,
    )
    from local_webpage_access.reconcile_circuit import clear_circuit

    manifest = _load(workspace, instance_id)
    _refuse_pending_start(manifest)
    if _has_pending_host_build(manifest):
        raise LifecycleError(
            f"实例 {instance_id} 有待执行的宿主预构建，请先手动 start 或 rebuild；"
            "restart 不会执行用户宿主命令，也不会部署未完成的静态产物",
            instance_id=instance_id,
        )
    clear_circuit(manifest)
    with contextlib.suppress(Exception):
        manifest.save(workspace.app_manifest_path(instance_id))
    deployed_container = _is_deployed_container(manifest)
    action = "none"
    if deployed_container:
        # S2-04 / #48 #57-1：restart 与 start 使用同一套收敛与指纹决策。
        # extraVolumes 等运行时变化 → recreate；镜像相关变化 → full rebuild（build-first）。
        action, changed = _deployed_action(workspace, config, registry, instance_id, manifest)
        if action != "none":
            log.info("实例 %s restart 决策：%s（%s）", instance_id, action, ", ".join(changed))

    if deployed_container and action == "full_rebuild":
        manifest = host_instance(workspace, config, registry, instance_id)
    elif deployed_container and action == "runtime_recreate":
        from local_webpage_access.hosting import recreate_container_runtime

        manifest = recreate_container_runtime(workspace, config, registry, instance_id)
    elif deployed_container:
        # S2-01/N3：停机失败直接报错中止，不再吞异常后对仍在跑的容器
        # 误报「已重启」。「本来就没在跑」视为成功（stop_or_abort 内置）。
        from local_webpage_access.hosting import stop_or_abort

        stop_or_abort(
            DockerRuntime(workspace, registry),
            instance_id,
            purpose="重启",
            down=False,
        )
        manifest = start_container(workspace, config, registry, instance_id)
    else:
        # BUG-864：静态/前端实例 restart 与 rebuild 对齐为「先建后切」——
        # 构建成功前不拆除旧服务（不再先 stop_instance 禁用站点、删除路径
        # 别名）。此前「先停后建」在构建失败时旧服务已被拆除，且
        # build_and_host_frontend 的 BUG-833「旧版本仍在服务」保留语义因
        # 停机后 was_serving=False 而失效（status=failed，服务全灭）。
        # host_instance 复用已登记端口并覆盖站点配置/别名片段，成功即完成
        # 切换；失败则旧 public/ 与旧路由原样保留，继续服务。
        manifest = host_instance(workspace, config, registry, instance_id)
    # IMP-021：容器别名入口 reverse_proxy 到 hostPort，端口漂移时同步别名片段。
    _sync_alias_port(workspace, config, instance_id, manifest)
    from local_webpage_access.path_alias import maybe_verify_alias_after_start

    # BUG-679：restart/recover 不走 start_instance，须在此补跑守卫并记录三态。
    maybe_verify_alias_after_start(
        workspace,
        config,
        registry,
        instance_id,
        manifest,
        skip_compat_check=ignore_alias_guard,
        alias_fragment_preexisting=True,
    )
    return manifest


def recover_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    expected_revision: int | None = None,
) -> InstanceManifest:
    """DEV-043 配套：恢复处于 ``gateway_down`` / ``config_invalid`` / 掉线的实例。

    针对管理页"一键 recover"：对静态实例，若 Caddy master 离线，先
    :func:`~local_webpage_access.gateway_service.maybe_start_gateway` 拉起 master
    （失败不阻断，可降级 builtin），再 restart 重新托管——后者
    的 reload 会把站点/别名片段重新注入主配置。容器实例等价于 restart。
    最终 ``desiredState=running``。

    全程在 ``instance_lock`` 内执行，避免与并发 ``remove_instance`` 竞态。
    BUG-837：受理 ``expected_revision`` 并在锁内复验（原先仅锁外预检，
    与其他生命周期操作不一致，存在 TOCTOU 窗口）。
    """
    from local_webpage_access.gateway_service import maybe_start_gateway
    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        uses_visibility_model,
    )

    assert_workspace_startable(workspace, config)
    if uses_visibility_model(config):
        from local_webpage_access.visibility_service import verify_workspace_host

        verify_workspace_host(registry, workspace=workspace, config=config)

    with instance_lock(workspace, instance_id):
        _ensure_revision_locked(registry, instance_id, expected_revision)
        manifest = _load(workspace, instance_id)
        if manifest.runtime.value == "shared-static":
            try:
                from local_webpage_access.static_gateway import StaticGateway

                gw = StaticGateway(workspace, config)
                if gw.detect_backend() == "caddy" and not gw._admin_alive():
                    log.info(
                        "recover %s: Caddy master 离线，先 maybe_start_gateway",
                        instance_id,
                    )
                    maybe_start_gateway(workspace, config)
            except Exception as exc:  # noqa: BLE001 — 网关拉起失败不阻断 restart
                log.warning("recover %s: 拉起网关失败（继续 restart）：%s", instance_id, exc)
        return _restart_instance_locked(workspace, config, registry, instance_id)


# ---- issue #8：源码陈旧检测 --------------------------------------------------


def check_folder_source_staleness(manifest: InstanceManifest) -> str | None:
    """issue #8：folder 源的离线陈旧检测（不触网）。

    比对关联源码目录指纹与上次同步时记录的 ``sourceSyncHash``（缺失时退化
    比对 ``current/`` 内容指纹，尽力而为）。返回人话警告或 ``None``。
    """
    from local_webpage_access.folder_source import compute_source_hash

    source_dir_str = getattr(manifest, "sourceDirPath", None)
    if not source_dir_str:
        return None
    source_dir = Path(source_dir_str)
    if not source_dir.is_dir():
        return (
            f"关联源码目录已丢失：{source_dir_str}（rebuild 只能重建 current/ 中的旧产物；"
            "如需换源请重新 lwa import --from-dir <目录> --update）"
        )
    sync_hash = getattr(manifest, "sourceSyncHash", None)
    if sync_hash:
        stale = compute_source_hash(source_dir) != sync_hash
    else:
        # 旧 manifest 无 sourceSyncHash：退化为与 current/ 指纹比对（尽力而为）
        app_path: str | None = getattr(manifest, "appPath", None)
        stale = bool(app_path) and compute_source_hash(source_dir) != compute_source_hash(
            Path(str(app_path))
        )
    if stale:
        return (
            "源码目录与 current/ 不一致（上次同步后源码已变更），"
            "建议 lwa import --from-dir --update 或 lwa rebuild --sync"
        )
    return None


def _check_git_source_staleness(manifest: InstanceManifest) -> str | None:
    """issue #8：git 源的在线陈旧检测（短超时 ls-remote）。

    远端 OID 比 ``sourceGitCommit`` 前进 → 警告建议更新。网络 / git 失败
    一律返回 ``None``（记 debug）——绝不把网络问题变成 rebuild 阻断。
    """
    url = getattr(manifest, "sourceGitUrl", None)
    ref = getattr(manifest, "sourceGitRef", None)
    ref_kind = getattr(manifest, "sourceGitRefKind", None)
    stored_commit = getattr(manifest, "sourceGitCommit", None)
    if not (url and ref and ref_kind and stored_commit):
        return None  # 身份字段不全（旧 manifest / ref 未解析）→ 无法探测
    from local_webpage_access import git_source

    try:
        remote_oid = git_source.probe_remote_commit(url, ref=ref, ref_kind=ref_kind)
    except Exception as exc:  # noqa: BLE001 — 网络/git 问题不阻断 rebuild
        log.debug("git 源 %s 远端探测失败（忽略）：%s", url, exc)
        return None
    if remote_oid.lower() != stored_commit.lower():
        return (
            f"远端仓库有新提交（{stored_commit[:8]} -> {remote_oid[:8]}），"
            "建议 lwa import --from-git --update 或 lwa rebuild --sync"
        )
    return None


def check_source_staleness(
    workspace: Workspace,  # noqa: ARG001 — 统一签名；检测本身只依赖 manifest
    config: Config,  # noqa: ARG001 — 预留给将来按配置调整探测超时
    manifest: InstanceManifest,
) -> str | None:
    """issue #8：检测实例上游源码是否已比 current/ 更新（源码陈旧检测）。

    Returns:
        人话警告字符串；无陈旧 / 无法判定（zip 源、git 离线等）返回 ``None``。
        纯只读，不抛异常——任何探测失败都降级为 ``None``。
    """
    source_kind = getattr(manifest, "sourceKind", "zip")
    if source_kind == "folder":
        return check_folder_source_staleness(manifest)
    if source_kind == "git":
        return _check_git_source_staleness(manifest)
    return None  # zip / 无源实例没有上游，不参与


def rebuild_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    out: list[str] | None = None,
    expected_revision: int | None = None,
    expected_desired_state: str | None = None,
    ignore_alias_guard: bool = False,
    force_hooks: bool = False,
    host_build: bool | None = None,
) -> InstanceManifest:
    """重建实例（WBS-17.04）：强制重新构建。

    ``expected_desired_state`` 是运行状态前置条件（如管理页别名自动重建要求
    ``running``）：stop/start 等操作不递增 revision，须在取得实例锁后复核
    ``manifest.desiredState``，避免两次请求之间被停止的实例被重建重新拉起。

    ``host_build=True`` 强制执行已配置的宿主预构建；默认 ``None`` 时只消费
    ``hostBuildPending``，供手动 start/rebuild 或管理页重建继续已授权的任务。
    内部调用可传 ``False`` 显式禁用而保留待处理标记。预构建在
    ``host_container`` 停旧容器之前，于 ``apps/<id>/current/`` 执行；
    无待处理标记的普通 rebuild 不执行用户命令，daemon 自愈也不执行。

    * 容器：``compose down`` 旧容器 → 重新生成模板 → ``build`` → ``up``
      （由 :func:`host_container` 完成）；
    * 静态 / 前端：重新同步 / 重新构建产物（由 :func:`host_instance` 完成）。

    构建通过 :class:`~local_webpage_access.build_queue.BuildQueue` 限流，
    默认并发 1（WBS-20），避免小主机并发构建 OOM。

    队列取进程内单例（:func:`~local_webpage_access.build_queue.get_build_queue`，
    BUG-022），否则每次 rebuild 各建独立信号量，并发上限失效。

    issue #8：重建前调用 :func:`check_source_staleness` 做源码陈旧检测——
    只警告不阻断：log.warning + registry ``source_stale`` 事件；传入 ``out``
    列表时警告同时追加进去，供 CLI / 管理页透出。
    """
    from local_webpage_access.build_queue import get_build_queue
    from local_webpage_access.errors import RegistryError
    from local_webpage_access.hosting import host_container, host_instance
    from local_webpage_access.reconcile_circuit import clear_circuit
    from local_webpage_access.visibility_runtime import (
        assert_workspace_startable,
        uses_visibility_model,
    )

    assert_workspace_startable(workspace, config)
    if uses_visibility_model(config):
        from local_webpage_access.visibility_service import verify_workspace_host

        verify_workspace_host(registry, workspace=workspace, config=config)

    with instance_lock(workspace, instance_id):
        # M18：版本基准必须在实例锁内读取；等待锁期间的并发更新不得被旧请求
        # 用锁外快照覆盖。无预期版本时基于锁内最新状态执行，成功只递增一次。
        _ensure_revision_locked(registry, instance_id, expected_revision)
        locked_revision = registry.get_revision(instance_id)
        manifest = _load(workspace, instance_id)
        if str(manifest.id) != str(instance_id):
            raise LifecycleError(
                f"实例身份不一致（请求 {instance_id}，manifest.id={manifest.id}），已拒绝重建",
                code="instance_identity_mismatch",
                instance_id=instance_id,
            )
        if expected_desired_state is not None:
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
        _refuse_pending_start(manifest)
        # M18：CAS 必须先于任何破坏性副作用（manifest 落盘/构建/停机/切换）完成，
        # 冲突时不得先把新配置或构建产物写入现场；pending 等前置拒绝也不得
        # 提前递增 revision。
        if locked_revision is not None:
            try:
                registry.cas_increment_revision(instance_id, locked_revision)
            except RegistryError as exc:
                if exc.code == "revision_conflict":
                    raise LifecycleError(
                        f"实例 {instance_id} 已被其他通道更新（revision 冲突）",
                        code="revision_conflict",
                        instance_id=instance_id,
                    ) from exc
                raise
        clear_circuit(manifest)
        with contextlib.suppress(Exception):
            manifest.save(workspace.app_manifest_path(instance_id))
        # issue #8：源码陈旧警告不阻断重建
        warning = check_source_staleness(workspace, config, manifest)
        if warning:
            log.warning("rebuild %s：%s", instance_id, warning)
            with contextlib.suppress(Exception):
                registry.add_event(instance_id, "source_stale", warning)
            if out is not None:
                out.append(warning)
        is_container = manifest.runtime.value == "docker-compose"
        if is_container:
            from local_webpage_access.dockerfile_templates import (
                refuse_destructive_artifact_hooks,
            )

            refuse_destructive_artifact_hooks(
                manifest, workspace, force=force_hooks, registry=registry
            )

        # BUG-1003：宿主预构建一旦被触发就先落盘 pending——预构建或随后的镜像
        # 构建失败时标记保留，zip 同包 ``import --update`` 据此不再被
        # sourceZipHash 短路，可直接重试。只有本次实际执行了预构建且重建成功
        # 才清位；普通 rebuild（不跑预构建）成功也不清，产物缺口仍可见。
        from local_webpage_access.host_build import configured_host_build

        host_build_armed = bool(
            is_container
            and (host_build is True or (host_build is None and manifest.hostBuildPending))
            and configured_host_build(manifest)
        )
        if host_build_armed and not manifest.hostBuildPending:
            manifest.hostBuildPending = True
            # 重试标记是执行用户命令的前置条件，写盘失败不得静默继续；
            # 否则预构建失败后，同 ZIP 仍会被哈希短路，重新落入 BUG-1003。
            manifest.save(workspace.app_manifest_path(instance_id))

        def _builder(iid: str) -> InstanceManifest:
            from local_webpage_access.build_sources import (
                clear_build_owner,
                mark_build_owner,
            )

            mark_build_owner(
                workspace, iid, owner="manual", reason="lwa rebuild / 用户发起"
            )
            try:
                if is_container:
                    # DEV-170：宿主预构建必须在 host_container 之前完成——后者
                    # 内部会先 down 旧容器，失败就无法保旧。命令执行复用构建
                    # 队列上下文（取消/超时/日志/进程树）。
                    if host_build_armed:
                        from local_webpage_access.host_build import run_host_build

                        run_host_build(workspace, config, registry, manifest)
                    # host_container 内部会 down 旧容器再 build + up
                    return host_container(
                        workspace, config, registry, iid, force_hooks=force_hooks
                    )
                return host_instance(
                    workspace, config, registry, iid, force_hooks=force_hooks
                )
            finally:
                clear_build_owner(workspace, iid)

        queue = get_build_queue(config, registry)
        manifest = queue.run(instance_id, _builder)
        if host_build_armed:
            # 预构建与镜像构建均已成功，立即收口；后续别名同步即使失败也不该
            # 把实例留在「可重试预构建」状态。
            _finish_host_build(workspace, manifest)
        alias_conf_path = workspace.app_alias_config(instance_id)
        alias_fragment_preexisting = alias_conf_path.is_file()
        # IMP-021：重建后端口可能漂移，同步别名片段（容器别名 reverse_proxy hostPort）。
        _sync_alias_port(workspace, config, instance_id, manifest)
        from local_webpage_access.path_alias import maybe_verify_alias_after_start

        maybe_verify_alias_after_start(
            workspace,
            config,
            registry,
            instance_id,
            manifest,
            skip_compat_check=ignore_alias_guard,
            alias_fragment_preexisting=alias_fragment_preexisting,
        )
        clear_circuit(manifest)
        with contextlib.suppress(Exception):
            manifest.save(workspace.app_manifest_path(instance_id))

    from local_webpage_access.path_alias import maybe_restore_desired_alias_after_start

    if maybe_restore_desired_alias_after_start(
        workspace, config, registry, instance_id, manifest
    ):
        manifest = InstanceManifest.load(workspace.app_manifest_path(instance_id))
    return manifest


def cancel_build(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
) -> Any:
    """取消排队中或进行中的构建（IMP-039）。

    不持实例锁：构建线程可能正持有 ``instance_lock``；取消必须能并发介入。
    返回 :class:`~local_webpage_access.build_queue.CancelResult`。
    """
    from local_webpage_access.build_queue import get_build_queue

    _load(workspace, instance_id)  # 确认实例存在
    queue = get_build_queue(config, registry)
    return queue.cancel_build(instance_id)


@operation_locked
def remove_instance(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
    *,
    purge: bool = False,
    force: bool = False,
    redundant_only: bool = False,
    allow_config_loss: bool = False,
    redundant_witness: str | None = None,
) -> None:
    """移除实例（WBS-17.05 / WBS-17.10）。

    默认行为（``purge=False``）：
    1. 停止实例（容器 ``compose stop`` + ``down``；静态禁用网关 + 释放端口）；
    2. 删除 registry 中所有相关记录（级联 containers / static_sites / ports /
       events / builds / resources）；
    3. **保留** ``apps/<id>/`` 整个目录（含 data/），便于事后排查或重新导入。

    ``purge=True``：额外删除 ``apps/<id>/`` 整个目录。当 ``data/`` 非空时必须
    同时传 ``force=True``，避免误删数据库与上传文件（WBS-17.10）。

    ``redundant_only=True`` 时须仍为冗余候选才允许删除。``redundant_witness``
    为批量清理预览时同指纹组的保留者（BUG-639）：提供时锁内仅复核目标与
    保留者两个 ZIP 指纹，避免逐目标全库重算导致二次复杂度；预览后组结构
    变化（保留者被删 / 指纹漂移）时退回全库复查，守卫语义不变。

    IMP-041：各清理阶段写 INFO/WARNING 与 orphan ``remove_stage`` 事件，便于
    删除后对账；总览 orphan ``remove`` 事件（BUG-047）仍保留。
    """
    from local_webpage_access.docker_runtime import DockerRuntime
    from local_webpage_access.hosting import stop_instance

    with instance_lock(workspace, instance_id):
        manifest = _load_optional(workspace, instance_id)
        registry_row = registry.get_instance(instance_id) or {}
        if not registry_row:
            # 保数据移除后 apps/<id>/ 仍在：再次 remove 属于残留清理，如实留痕（BUG-1058）。
            log.info("实例 %s 不在 registry 中，按残留资源清理处理", instance_id)

        if redundant_only:
            reasons = _redundant_state_reasons(workspace, registry, instance_id)
            if not allow_config_loss:
                reasons += _redundant_config_loss_reasons(workspace, instance_id)
            # 在删除锁内再次确认候选与保护条件，避免预览后的配置/状态变化。
            # BUG-639：不再逐目标全库重算指纹，仅复核目标与保留者；预览后
            # 组结构变化时由 _still_redundant_under_lock 退回全库复查。
            if not _still_redundant_under_lock(
                workspace, registry, instance_id, redundant_witness
            ):
                reasons.append("实例已不再是冗余候选")
            if reasons:
                raise LifecycleError("；".join(reasons), instance_id=instance_id)

        # data/ 保护：purge 时若数据目录非空，必须显式 force
        data_dir = workspace.app_data(instance_id)
        data_nonempty = data_dir.is_dir() and any(data_dir.iterdir())
        if purge and data_nonempty and not force:
            _log_remove_stage(
                registry,
                instance_id,
                "data_guard",
                "fail",
                purge=purge,
                force=force,
                detail="data_nonempty",
            )
            raise DataNonemptyError(
                f"实例 {instance_id} 的 data/ 目录非空，删除前请确认（使用 --force 强制删除数据）",
                instance_id=instance_id,
            )

        # 1. 先记 remove 事件，且以 orphan event（instance_id=NULL）写入（BUG-047）。
        #    events.instance_id 带 ON DELETE CASCADE，若关联实例行则删除时会被
        #    级联清除、审计链断裂。列定义本就 nullable，写 NULL 后不受级联影响，
        #    同时在 message 中保留实例 ID 文本，便于追溯。
        with contextlib.suppress(Exception):
            registry.add_event(
                None,
                "remove",
                f"移除实例 {instance_id}（purge={purge}, force={force}）",
            )
        _log_remove_stage(registry, instance_id, "begin", "ok", purge=purge, force=force)

        # 2. 停止实例（容忍缺失 manifest 或已停止）
        if manifest is not None:
            try:
                stop_instance(workspace, config, registry, instance_id)
                _log_remove_stage(registry, instance_id, "stop", "ok", purge=purge, force=force)
            except LwaError as exc:
                # 停止失败不应阻塞移除；继续清理 registry / 别名 / 磁盘。
                _log_remove_stage(
                    registry,
                    instance_id,
                    "stop",
                    "warn",
                    purge=purge,
                    force=force,
                    detail=str(exc),
                )
            # 容器：彻底 down 释放容器（不删卷，data/ 是 bind mount 安全）
            if manifest.runtime.value == "docker-compose":
                try:
                    DockerRuntime(workspace, registry).down(instance_id)
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "compose_down",
                        "ok",
                        purge=purge,
                        force=force,
                    )
                except Exception as exc:  # noqa: BLE001
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "compose_down",
                        "warn",
                        purge=purge,
                        force=force,
                        detail=str(exc),
                    )
                if purge:
                    runtime = DockerRuntime(workspace, registry)
                    from local_webpage_access import versions as versions_mod

                    for ref in versions_mod.iter_instance_image_refs(
                        registry, instance_id, manifest
                    ):
                        with contextlib.suppress(Exception):
                            runtime.remove_image(ref)
                    if manifest is not None and manifest.container is not None:
                        image_ref = manifest.container.imageId or manifest.container.image
                        if image_ref:
                            with contextlib.suppress(Exception):
                                runtime.remove_image(image_ref)
            else:
                _log_remove_stage(
                    registry,
                    instance_id,
                    "compose_down",
                    "skip",
                    purge=purge,
                    force=force,
                    detail="not docker-compose",
                )
        else:
            # BUG-319：manifest 可能被误删，但 registry 仍保有 runtime。
            # 按 registry 降级清理，避免容器或 builtin 服务泄漏。
            runtime_value = registry_row.get("runtime")
            if runtime_value == "docker-compose":
                try:
                    DockerRuntime(workspace, registry).down(instance_id)
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "compose_down",
                        "ok",
                        purge=purge,
                        force=force,
                        detail="registry fallback",
                    )
                except Exception as exc:  # noqa: BLE001
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "compose_down",
                        "warn",
                        purge=purge,
                        force=force,
                        detail=f"registry fallback: {exc}",
                    )
                if purge:
                    from local_webpage_access import versions as versions_mod

                    runtime = DockerRuntime(workspace, registry)
                    for ref in versions_mod.iter_instance_image_refs(
                        registry, instance_id, None
                    ):
                        with contextlib.suppress(Exception):
                            runtime.remove_image(ref)
                _log_remove_stage(
                    registry,
                    instance_id,
                    "stop",
                    "skip",
                    purge=purge,
                    force=force,
                    detail="no manifest; compose down used",
                )
            elif runtime_value == "shared-static":
                try:
                    from local_webpage_access.static_gateway import StaticGateway

                    StaticGateway(workspace, config).disable(instance_id)
                    result, detail = "ok", "registry fallback"
                except Exception as exc:  # noqa: BLE001
                    result, detail = "warn", f"registry fallback: {exc}"
                _log_remove_stage(
                    registry,
                    instance_id,
                    "stop",
                    result,
                    purge=purge,
                    force=force,
                    detail=detail,
                )
                _log_remove_stage(
                    registry,
                    instance_id,
                    "compose_down",
                    "skip",
                    purge=purge,
                    force=force,
                    detail="shared-static",
                )
            else:
                _log_remove_stage(
                    registry,
                    instance_id,
                    "stop",
                    "skip",
                    purge=purge,
                    force=force,
                    detail="no manifest or runtime",
                )
                _log_remove_stage(
                    registry,
                    instance_id,
                    "compose_down",
                    "skip",
                    purge=purge,
                    force=force,
                    detail="no manifest or runtime",
                )

        # 2.5 BUG-268 / IMP-041：全 runtime 清理路径别名片段（容器 stop 不走 disable）。
        # 这里只删片段文件，不在授权仍有效时重载主配置；主配置与公网路由的
        # 重新编译/重载放到 registry 删除之后，确保同事务撤回结果已落库。
        had_alias = workspace.app_alias_config(instance_id).is_file()
        try:
            from local_webpage_access.static_gateway import StaticGateway

            StaticGateway(workspace, config).remove_alias_config(instance_id)
            _log_remove_stage(
                registry,
                instance_id,
                "alias_cleanup",
                "ok" if had_alias else "skip",
                purge=purge,
                force=force,
                detail="" if had_alias else "no alias",
            )
        except Exception as exc:  # noqa: BLE001 — 别名清理失败不阻断 remove
            _log_remove_stage(
                registry,
                instance_id,
                "alias_cleanup",
                "warn",
                purge=purge,
                force=force,
                detail=str(exc),
            )

        # 3. 删除 registry 记录（级联；与撤回记录同一事务）
        registry.delete_instance(instance_id)
        _log_remove_stage(
            registry,
            instance_id,
            "registry_delete",
            "ok",
            purge=purge,
            force=force,
        )

        # 3.1 W02.04：删除后按新状态重新编译并实际应用路由，成功核实后才收口。
        try:
            from local_webpage_access.static_gateway import StaticGateway
            from local_webpage_access.visibility_runtime import uses_visibility_model

            static = StaticGateway(workspace, config)
            if uses_visibility_model(config) and static.detect_backend() == "caddy":
                from local_webpage_access.visibility_gateway_adapter import StaticVisibilityGateway

                sync_result = StaticVisibilityGateway(workspace, config).sync_workspace_routes()
                if not sync_result.get("ok") or sync_result.get("status") != "verified":
                    raise LifecycleError(
                        f"删除后的网关路由未通过核实：{sync_result}",
                        instance_id=instance_id,
                    )
            else:
                static.cleanup_instance_routes(instance_id)
                if uses_visibility_model(config):
                    from local_webpage_access.visibility_routes import refresh_workspace_route_manifest

                    refresh_workspace_route_manifest(workspace, config, registry)
            from local_webpage_access.visibility_store import (
                get_instance_state,
                list_operations,
                update_operation,
            )

            deleted = get_instance_state(registry, instance_id)
            if deleted is not None:
                for operation in list_operations(registry, instance_id=instance_id):
                    if (
                        operation.get("kind") == "visibility.retract_on_delete"
                        and operation.get("instance_identity") == deleted.get("identity")
                        and operation.get("status") in {"pending", "running"}
                    ):
                        update_operation(
                            registry,
                            operation["operation_id"],
                            stage="retracted_verified",
                            status="succeeded",
                            result={"route_reload": "verified", "instance_id": instance_id},
                        )
            _log_remove_stage(
                registry,
                instance_id,
                "route_reload",
                "ok",
                purge=purge,
                force=force,
            )
        except Exception as exc:  # noqa: BLE001 — 实例已删但路由状态未知，保留证据并显式报错
            if getattr(config, "visibility", None) is not None:
                with contextlib.suppress(Exception):
                    from local_webpage_access.visibility_apply import _write_state, read_apply_state

                    state = read_apply_state(workspace) or {}
                    state.update(
                        {
                            "status": "unknown",
                            "stage": "remove_route_failed",
                            "error": str(exc),
                            "block_reuse": True,
                            "updated_at": now_iso(),
                        }
                    )
                    _write_state(workspace, state)
            _log_remove_stage(
                registry,
                instance_id,
                "route_reload",
                "fail",
                purge=purge,
                force=force,
                detail=str(exc),
            )
            raise LifecycleError(
                f"实例 {instance_id} 已删除，但网关路由撤回未能核实：{exc}",
                instance_id=instance_id,
            ) from exc

        # 3.5 清理浏览量统计（BUG-090）
        try:
            from local_webpage_access.pageviews import clear_instance_pageviews

            clear_instance_pageviews(workspace, instance_id)
            _log_remove_stage(
                registry,
                instance_id,
                "pageviews_clear",
                "ok",
                purge=purge,
                force=force,
            )
        except Exception as exc:  # noqa: BLE001
            _log_remove_stage(
                registry,
                instance_id,
                "pageviews_clear",
                "warn",
                purge=purge,
                force=force,
                detail=str(exc),
            )

        # 4. 可选：删除磁盘文件
        if purge:
            app_dir = workspace.app_dir(instance_id)
            # 防御纵深（BUG-025）：即便 instance_id 绕过入口校验，resolve 后
            # 必须仍落在 apps/ 之内，才允许 rmtree，杜绝越界删除。
            apps_root = workspace.apps.resolve()
            if app_dir.is_dir():
                resolved = app_dir.resolve()
                if not resolved.is_relative_to(apps_root):
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "purge_tree",
                        "fail",
                        purge=purge,
                        force=force,
                        detail="path outside apps/",
                    )
                    raise LifecycleError(
                        f"实例 {instance_id} 的目录解析到 apps/ 之外，拒绝删除",
                        instance_id=instance_id,
                    )
                try:
                    # BUG-279：禁止 ignore_errors 假绿；失败须可观测并可重试
                    shutil.rmtree(resolved)
                except OSError as exc:
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "purge_tree",
                        "fail",
                        purge=purge,
                        force=force,
                        detail=str(exc),
                    )
                    raise LifecycleError(
                        f"实例 {instance_id} 磁盘删除失败：{exc}",
                        instance_id=instance_id,
                    ) from exc
                if resolved.exists():
                    _log_remove_stage(
                        registry,
                        instance_id,
                        "purge_tree",
                        "fail",
                        purge=purge,
                        force=force,
                        detail="directory still exists after rmtree",
                    )
                    raise LifecycleError(
                        f"实例 {instance_id} 磁盘删除失败：未能删除 apps/{instance_id}",
                        instance_id=instance_id,
                    )
            _log_remove_stage(
                registry,
                instance_id,
                "purge_tree",
                "ok",
                purge=purge,
                force=force,
            )
        else:
            _log_remove_stage(
                registry,
                instance_id,
                "purge_tree",
                "skip",
                purge=purge,
                force=force,
                detail="purge=false",
            )

        _log_remove_stage(
            registry,
            instance_id,
            "done",
            "ok",
            purge=purge,
            force=force,
            detail="with_disk" if purge else "registry_only",
        )
        if purge:
            log.info("实例 %s 已移除（含磁盘文件）", instance_id)
        else:
            log.info("实例 %s 已从 registry 移除（保留 apps/ 目录）", instance_id)


def _log_remove_stage(
    registry: Registry,
    instance_id: str,
    stage: str,
    result: str,
    *,
    purge: bool,
    force: bool,
    detail: str = "",
) -> None:
    """IMP-041：删除阶段 INFO/WARNING + orphan ``remove_stage`` 事件。"""
    msg = (
        f"remove stage={stage} instance={instance_id} "
        f"purge={str(purge).lower()} force={str(force).lower()} "
        f"result={result}"
    )
    if detail:
        msg = f"{msg} detail={detail}"
    if result in ("warn", "fail"):
        log.warning("%s", msg)
    else:
        log.info("%s", msg)
    with contextlib.suppress(Exception):
        registry.add_event(None, "remove_stage", msg)


# ---- IMP-012：冗余实例批量清理 --------------------------------------------


def _instance_zip_fingerprint(workspace: Workspace, instance_id: str) -> str | None:
    """IMP-012：计算实例原始 zip 的 sha256 作为去重指纹；无 zip/读取失败返回 None。

    由同一 zip 导入的实例得到相同指纹，等价于 ``sourceZipHash``，但运行时从
    已落盘的原始 zip（``apps/<id>/original.zip``）重算，无需 registry 新增列。
    """
    zip_path = workspace.app_original_zip(instance_id)
    if not zip_path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with zip_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _redundant_state_reasons(workspace: Workspace, registry: Registry, instance_id: str) -> list[str]:
    """只自动移除明确静止的实例；期望运行、过渡态及未知态均保护。"""
    manifest = _load_optional(workspace, instance_id)
    row = registry.get_instance(instance_id) or {}
    safe = {"stopped", "pending", "failed", "cancelled"}
    states = {str(row.get("status") or "unknown")}
    if manifest is None:
        return ["实例配置缺失或不可读，请单独核实后删除"]
    from local_webpage_access.models import DesiredState

    states.add(manifest.status.value)
    if manifest.desiredState == DesiredState.RUNNING or not states <= safe:
        return ["实例正在运行、等待恢复或处于过渡状态；请先停止再清理"]
    if manifest.redundancyAcknowledged:
        return ["已标记为有意保留的重复实例"]
    return []


def _redundant_config_loss_reasons(workspace: Workspace, instance_id: str) -> list[str]:
    """issue #31 / BUG-644：检查冗余目标是否携带「删除即丢失」的独立 curated 配置。

    返回人可读的跳过理由列表（空列表 = 可安全删除）。命中任一条即视为携带
    独立配置：路径别名（routeMode=NAME 且 routeHost 非空）、buildEnv 非空、
    buildHooks 非空、preStart 非空（BUG-644：独立构建/启动钩子与 buildEnv 同属
    重扫保留清单，删除即永久丢失，purge 也不例外）。
    manifest 缺失/损坏时不阻拦（返回空理由，按无配置处理，由 registry 降级清理）。
    预览（``list_redundant_instances``）与删除锁内复核共用本函数，保证两处
    判定一致。
    """
    from local_webpage_access.path_alias import _current_alias

    manifest = _load_optional(workspace, instance_id)
    if manifest is None:
        return []
    reasons: list[str] = []
    alias = _current_alias(manifest)
    if alias:
        reasons.append(f"配置了路径别名 /{alias}/")
    if getattr(manifest, "buildEnv", None) or manifest.buildBaseFromAlias:
        reasons.append("配置了构建环境变量 buildEnv")
    if getattr(manifest, "buildHooks", None):
        reasons.append("配置了构建钩子 buildHooks")
    if getattr(manifest, "systemDeps", None):
        reasons.append("配置了系统依赖 systemDeps")
    if manifest.preStart:
        reasons.append("配置了启动前命令 preStart")
    return reasons


def _still_redundant_under_lock(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    witness_id: str | None,
) -> bool:
    """BUG-639：删除锁内复核实例是否仍为冗余候选，且不退化为全库重算。

    ``witness_id`` 为批量清理预览时同指纹组的保留者（createdAt 最早者）。
    正常路径仅重算目标与保留者两个 ZIP 指纹（替代逐目标全库扫描的二次
    复杂度）；仅当预览后组结构变化（保留者被删、任一指纹漂移）才退回
    :func:`list_redundant_instances` 全库复查，保证守卫语义不变。
    无见证者信息（直接调用 ``remove_instance``）时维持全库复查。
    """
    if witness_id is None:
        return instance_id in {d["id"] for d in list_redundant_instances(workspace, registry)}
    if witness_id == instance_id:
        return False
    fp = _instance_zip_fingerprint(workspace, instance_id)
    if not fp:
        return False
    witness_fp = _instance_zip_fingerprint(workspace, witness_id)
    if witness_fp == fp and registry.get_instance(witness_id):
        return True
    # 保留者已消失或指纹漂移：退回全库复查（罕见路径）。
    return instance_id in {d["id"] for d in list_redundant_instances(workspace, registry)}


def list_redundant_instances(workspace: Workspace, registry: Registry) -> list[dict[str, Any]]:
    """IMP-012：列出冗余实例（按原始 zip 指纹分组，保留 createdAt 最早者）。

    返回每个冗余实例的描述字典（``id`` / ``name`` / ``sourceZipHash`` /
    ``createdAt`` / ``configLossReasons``），按 createdAt 升序。空指纹（无原始
    zip 或读取失败）的实例不参与分组，避免误删无法证明同源的实例。每组保留
    最早者，其余视为冗余。``configLossReasons`` 来自
    :func:`_redundant_config_loss_reasons`，非空表示删除该实例会丢失独立配置。
    ``keeperId`` 为同组保留者 id，供批量清理在锁内仅复核目标与保留者
    （BUG-639）。
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in registry.list_instances():  # 已按 created_at ASC
        fp = _instance_zip_fingerprint(workspace, row["id"])
        if not fp:
            continue  # 空 hash 不参与
        groups.setdefault(fp, []).append(row)
    redundant: list[dict[str, Any]] = []
    for fp, members in groups.items():
        if len(members) < 2:
            continue
        # members 已按 created_at ASC：首个为最早者保留，其余冗余
        for row in members[1:]:
            manifest = _load_optional(workspace, row["id"])
            if manifest is not None and manifest.redundancyAcknowledged:
                continue
            from local_webpage_access.path_alias import _current_alias
            redundant.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "sourceZipHash": fp,
                    "keeperId": members[0]["id"],
                    "createdAt": row["created_at"],
                    "updatedAt": manifest.updatedAt if manifest else row.get("updated_at"),
                    "pathAlias": _current_alias(manifest) if manifest else None,
                    "skipReasons": _redundant_state_reasons(workspace, registry, row["id"]),
                    "configLossReasons": _redundant_config_loss_reasons(workspace, row["id"]),
                }
            )
    redundant.sort(key=lambda r: r["createdAt"] or "")
    return redundant


def remove_redundant(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    *,
    purge: bool = False,
    force: bool = False,
    allow_config_loss: bool = False,
) -> dict[str, Any]:
    """IMP-012：批量移除冗余实例，返回 ``{"removed": [...], "skipped": [...]}``。

    先 :func:`list_redundant_instances` 取目标，逐个调 :func:`remove_instance`
    （共享 stop + registry 清理 + 可选 purge 流程）。单实例移除失败不中断整体，
    仅记 warning。

    issue #31 护栏：目标实例携带独立配置（路径别名 / buildEnv）时默认跳过，
    防止「保留最早」启发式静默删掉携带最新配置的实例；仅当 ``allow_config_loss``
    为真（CLI ``--allow-config-loss`` / API ``allowConfigLoss=1``）才允许删除。
    ``skipped`` 元素为 ``{"id", "reasons"}``，``removed`` 为实际成功移除的 id。

    BUG-639：锁内候选复核复用本次预览的分组信息（``keeperId`` 保留者），
    每个目标仅重读目标与保留者两个 ZIP，不再逐目标全库重算指纹。
    """
    targets = list_redundant_instances(workspace, registry)
    removed: list[str] = []
    skipped: list[dict[str, Any]] = []
    for desc in targets:
        iid = desc["id"]
        reasons = desc.get("skipReasons") or []
        if not allow_config_loss:
            reasons = reasons + (desc.get("configLossReasons") or [])
        if reasons:
            log.warning(
                "跳过冗余实例 %s（运行态保护不可覆盖；仅独立配置可用 --allow-config-loss）：%s",
                iid,
                "；".join(reasons),
            )
            skipped.append({"id": iid, "reasons": reasons})
            continue
        try:
            remove_instance(workspace, config, registry, iid, purge=purge, force=force,
                            redundant_only=True, allow_config_loss=allow_config_loss,
                            redundant_witness=desc.get("keeperId"))
            removed.append(iid)
        except LwaError as exc:
            skipped.append({"id": iid, "reasons": [str(exc)]})
            log.warning("移除冗余实例 %s 失败（跳过）：%s", iid, exc)
    log.info("冗余清理完成：移除 %d / 跳过 %d / 目标 %d", len(removed), len(skipped), len(targets))
    return {"removed": removed, "skipped": skipped}


# ---- IMP-021：端口漂移时同步别名片段 ----------------------------------------


def _sync_alias_port(
    workspace: Workspace,
    config: Config,
    instance_id: str,
    manifest: InstanceManifest,
) -> bool:
    """IMP-021（WBS-20260708 阶段3.4）：容器/静态实例重启后若 hostPort 漂移，
    重写路径别名片段并 reload，避免别名入口 reverse_proxy 到已失效的旧端口。

    仅在 Caddy 后端、实例已配置别名、且别名片段记录的端口与当前 hostPort 不一致
    （或片段缺失）时触发；端口未变化为空操作（避免无谓 reload）。reload 失败仅记
    WARN——别名片段已按正确端口落盘，下次 ``caddy start``/reload 会加载它。
    """
    from local_webpage_access.path_alias import _current_alias, _resolve_host_port
    from local_webpage_access.static_gateway import StaticGateway

    gateway = StaticGateway(workspace, config)
    if gateway.detect_backend() != "caddy":
        return False
    alias = _current_alias(manifest)
    host_port, _ = _resolve_host_port(manifest)
    if host_port is None:
        return False

    from local_webpage_access.visibility_runtime import uses_visibility_model

    if uses_visibility_model(config):
        # BUG-1667/1668/1680/1681：以 apply state 已实际加载的路由清单为准（不信任
        # 可能仅被 refresh 改写但未应用的 visibility-routes.json）；同时核对本机
        # 静态路由的端口、根目录与 local_alias_prefixes，以及代理路由的别名/端口；
        # 状态/清单读取异常同样纳入降级，尝试从权威状态重新编译应用；reload_all
        # 失败仅记 WARN，不向上抛出污染已成功的 restart/start/rebuild 操作态。
        try:
            plan = gateway.applied_route_plan()
            proxies = [
                r for r in plan.routes if r.instance_id == instance_id and r.serve == "proxy"
            ] if plan is not None else []
            if manifest.runtime.value == "shared-static":
                expected_prefixes: tuple[str, ...] = ()
                if alias:
                    clean_alias = str(alias).strip().strip("/")
                    if clean_alias:
                        from local_webpage_access.visibility_routes import _normalize_alias

                        try:
                            expected_prefixes = (_normalize_alias(clean_alias),)
                        except Exception:  # noqa: BLE001
                            expected_prefixes = (clean_alias,)
                has_local = gateway.has_static_route(instance_id, host_port)
                if plan is not None:
                    expected_root = str(workspace.app_public(instance_id))
                    local_statics = [
                        r
                        for r in plan.routes
                        if r.instance_id == instance_id
                        and r.scope == "local"
                        and r.serve == "static"
                        and r.listen_host == "127.0.0.1"
                        and r.listen_port == host_port
                        and r.root == expected_root
                    ]
                    local_prefix_synced = bool(local_statics) and all(
                        tuple(r.local_alias_prefixes) == expected_prefixes
                        for r in local_statics
                    )
                else:
                    local_prefix_synced = not expected_prefixes
                proxy_synced = not alias or (
                    plan is not None
                    and (
                        not proxies
                        or (
                            any(alias in r.aliases for r in proxies)
                            and all(r.upstream_port == host_port for r in proxies)
                        )
                    )
                )
                if has_local and local_prefix_synced and proxy_synced:
                    return False
            else:
                if not alias:
                    return False
                if (
                    plan is not None
                    and proxies
                    and any(alias in r.aliases for r in proxies)
                    and all(r.upstream_port == host_port for r in proxies)
                ):
                    return False
        except Exception as exc:  # noqa: BLE001 — 状态/清单读取或校验异常降级为重新编译
            log.warning(
                "读取实例 %s 已应用统一路由状态失败，尝试从权威状态重新编译：%s",
                instance_id,
                exc,
            )
        try:
            gateway.reload_all()
            return True
        except Exception as exc:  # noqa: BLE001 — 别名/路由同步失败不阻断主流程
            log.warning("同步实例 %s 统一路由失败：%s", instance_id, exc)
            return False

    if not alias:
        return False

    conf_path = workspace.app_alias_config(instance_id)
    if conf_path.is_file():
        try:
            text = conf_path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        # 评审-组2：原取首个 127.0.0.1:PORT 匹配比较，多代理合片时首项可能
        # 不是本实例端口而误判漂移；改为直接判定本实例端口是否存在。
        if f"127.0.0.1:{host_port}" in text:
            return False  # 端口未漂移，别名片段仍有效
    try:
        gateway.generate_alias_config(instance_id, alias, host_port, runtime=manifest.runtime.value)
        gateway.reload_all()
        with contextlib.suppress(Exception):
            from local_webpage_access.registry import Registry as _Registry
            from local_webpage_access.visibility_routes import (
                refresh_workspace_route_manifest,
            )

            _reg = _Registry(workspace.db_path)
            _reg.open()
            try:
                refresh_workspace_route_manifest(workspace, config, _reg)
            finally:
                _reg.close()
        log.info(
            "实例 %s 别名片段已按新端口 %d 重写并 reload（IMP-021）",
            instance_id,
            host_port,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — 别名同步失败不阻断主流程
        log.warning("同步实例 %s 别名端口失败：%s", instance_id, exc)
        return False


# ---- status 观测与回写（WBS-17.07）-----------------------------------------


def observe_status(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
) -> Status:
    """观测实例真实状态并回写 registry（WBS-17.07）。

    * 容器：``docker compose ps`` 判定 running / exited；
    * 静态：检查网关是否启用 + PID 是否存活。

    返回观测到的 :class:`Status`。仅做观测与回写，不改变 ``desiredState``。
    """
    with instance_lock(workspace, instance_id):
        return _observe_status_locked(workspace, config, registry, instance_id)


_OBSERVATION_TRANSITION_STATUSES = frozenset(
    {"pending", "queued", "building", "cancelling", "verifying"}
)


def _observation_guard_snapshot(registry: Registry, instance_id: str) -> dict[str, Any] | None:
    """M22：记录观测开始前的操作代次与 revision，写回前复核防过期覆盖。"""
    row = registry.get_instance(instance_id)
    if not row:
        return None
    return {
        "last_operation_json": row.get("last_operation_json"),
        "revision": row.get("revision"),
    }


def _observation_guard_current(
    registry: Registry,
    instance_id: str,
    guard: dict[str, Any] | None,
) -> bool:
    """仅当操作代次/revision 未变且当前不处于过渡态时允许观测写回。"""
    if guard is None:
        return True
    latest = registry.get_instance(instance_id)
    if not latest:
        return False
    if latest.get("last_operation_json") != guard.get("last_operation_json"):
        return False
    if latest.get("revision") != guard.get("revision"):
        return False
    if str(latest.get("status") or "") in _OBSERVATION_TRANSITION_STATUSES:
        return False
    return True


def _observe_status_locked(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    instance_id: str,
) -> Status:
    """在实例生命周期锁内执行真实状态观测及 manifest 回写（BUG-320）。"""
    manifest = _load(workspace, instance_id)
    runtime_value = manifest.runtime.value

    # BUG-520：变化判定基准必须与 sync_status 一致——都用观测前的 registry status，
    # 而非 manifest。cancel / _recover_stale_building 只写 registry 时 registry≠manifest
    # 分叉，若比对 manifest 会“永远报告变化、永不落库”。且必须在观测**前**取值：
    # 容器路径 _observe_container_status 内部会先写 registry，观测后再取恒等于 observed。
    before_row = registry.get_instance(instance_id)
    current = before_row["status"] if before_row else None
    guard = _observation_guard_snapshot(registry, instance_id)

    if runtime_value == "docker-compose":
        observed = _observe_container_status(
            workspace, registry, instance_id, observation_guard=guard
        )
    elif runtime_value == "shared-static":
        observed = _observe_static_status(workspace, config, registry, instance_id)
    else:
        return Status(
            manifest.status.value if isinstance(manifest.status, Status) else manifest.status
        )

    if observed.value != current and _observation_guard_current(registry, instance_id, guard):
        registry.update_status(instance_id, observed.value)
        # BUG-320：只更新 status 相关字段，避免全量 save 覆盖并发生命周期写入。
        path = workspace.app_manifest_path(instance_id)
        try:
            fresh = InstanceManifest.load(path)
            fresh.status = observed
            fresh.touch()
            fresh.save(path)
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                manifest.status = observed
                manifest.touch()
                manifest.save(path)
        registry.add_event(
            instance_id,
            "status_change",
            f"状态变更：{current} → {observed.value}",
        )
        log.info("实例 %s 状态观测变更：%s → %s", instance_id, current, observed.value)
    return observed


def _observe_container_status(
    workspace: Workspace,
    registry: Registry,
    instance_id: str,
    *,
    observation_guard: dict[str, Any] | None = None,
) -> Status:
    """观测容器真实状态（WBS-17.07；IMP-033 正式观测模型）。

    * ``docker compose ps`` 成功且 running → ``RUNNING``；
    * 成功且非 running / 无容器 → ``STOPPED``；
    * 权限不足 / daemon 不可达 / 超时 / 解析失败 → ``observed_state=unknown``，
      **不覆盖** ``status`` / ``last_trusted_state``（BUG-230 止血升级）。
    * 权限不足时优先 hostPort HTTP 探活；可达则按 running 并记降级原因。
    """
    from local_webpage_access.capability import classify_docker_observation_error
    from local_webpage_access.docker_runtime import (
        DOCKER_PERMISSION_HINT,
        DockerRuntime,
        is_docker_permission_error,
    )
    from local_webpage_access.errors import DockerError
    from local_webpage_access.health import http_ok
    from local_webpage_access.logging import now_iso

    row = registry.get_instance(instance_id) or {}
    current_raw = row.get("status") or Status.STOPPED.value
    try:
        current = Status(current_raw)
    except ValueError:
        current = Status.STOPPED
    trusted = row.get("last_trusted_state") or current.value

    host_port: int | None = None
    crow = registry.get_container(instance_id)
    if crow and crow.get("host_port") is not None:
        try:
            host_port = int(crow["host_port"])
        except (TypeError, ValueError):
            host_port = None

    def _record_ok(status: Status) -> Status:
        if not _observation_guard_current(registry, instance_id, observation_guard):
            return current
        # M22：观测成功只清观测错误（observation_error/message），不得清空
        # 最近一次操作/部署的 last_error；操作真正成功时才清操作错误。
        registry.update_status(
            instance_id,
            status.value,
            observed_state=status.value,
            observation_error=None,
            observation_message=None,
            clear_observation_error=True,
            clear_observation_message=True,
            last_trusted_state=status.value,
            last_observed_at=now_iso(),
            runtime_access="ready",
        )
        return status

    def _record_unknown(
        *,
        error: str,
        msg: str,
        keep: Status,
        via_http: bool = False,
    ) -> Status:
        # M22：过期观测（操作代次/revision 已变或进入过渡态）直接丢弃。
        if not _observation_guard_current(registry, instance_id, observation_guard):
            latest_now = registry.get_instance(instance_id) or {}
            with contextlib.suppress(ValueError):
                return Status(latest_now.get("status") or keep.value)
            return keep
        # BUG-369：写回前重读，避免入口快照覆盖并发更新的可信状态。
        latest = registry.get_instance(instance_id) or {}
        latest_trusted = latest.get("last_trusted_state") or latest.get("status") or trusted
        latest_status_raw = latest.get("status")
        if latest_status_raw:
            with contextlib.suppress(ValueError):
                keep = Status(latest_status_raw)
        suffix = "（观测已降级为 HTTP 探活）" if via_http else ""
        full_msg = f"{msg}{suffix}"
        observed_label = keep.value if via_http else "unknown"
        registry.update_status(
            instance_id,
            keep.value,  # 兼容字段：不把 unknown 写入旧 status
            observation_message=full_msg[:500],
            observed_state=observed_label,
            observation_error=error,
            last_trusted_state=latest_trusted,
            last_observed_at=now_iso(),
            runtime_access=error,
        )
        with contextlib.suppress(Exception):
            registry.add_event(
                instance_id,
                "observe_degraded",
                f"observationError={error} observedState={observed_label} "
                f"lastTrustedState={latest_trusted} role=observer {full_msg[:200]}",
            )
        log.warning(
            "实例 %s：观测降级 observationError=%s，保留 status=%s",
            instance_id,
            error,
            keep.value,
        )
        return keep

    try:
        runtime = DockerRuntime(workspace, registry)
        if runtime.is_running(instance_id):
            return _record_ok(Status.RUNNING)
        return _record_ok(Status.STOPPED)
    except DockerError as exc:
        err_text = str(exc)
        kind = classify_docker_observation_error(err_text) or "unknown"
        if kind == "permission_denied" or is_docker_permission_error(err_text):
            kind = "permission_denied"
            if host_port is not None:
                ok, _code = http_ok(host_port)
                if ok and _observation_guard_current(
                    registry, instance_id, observation_guard
                ):
                    log.warning(
                        "实例 %s：Docker 权限不足，但 HTTP :%s 可达，按 running 处理",
                        instance_id,
                        host_port,
                    )
                    registry.update_status(
                        instance_id,
                        Status.RUNNING.value,
                        observation_message=(
                            f"Docker 权限不足，无法用 compose ps 观测"
                            f"（观测已降级为 HTTP 探活）；{DOCKER_PERMISSION_HINT}"
                        )[:500],
                        observed_state=Status.RUNNING.value,
                        observation_error="permission_denied",
                        last_trusted_state=Status.RUNNING.value,
                        last_observed_at=now_iso(),
                        runtime_access="permission_denied",
                    )
                    with contextlib.suppress(Exception):
                        registry.add_event(
                            instance_id,
                            "observe_degraded",
                            "observationError=permission_denied via=http "
                            f"observedState=running {DOCKER_PERMISSION_HINT[:120]}",
                        )
                    return Status.RUNNING
            return _record_unknown(
                error="permission_denied",
                msg=f"Docker 权限不足，无法用 compose ps 观测；{DOCKER_PERMISSION_HINT}",
                keep=current,
            )
        if kind in ("daemon_unavailable", "timeout", "parse_error", "unknown"):
            return _record_unknown(
                error=kind,
                msg=f"Docker 观测失败（{kind}）：{err_text}",
                keep=current,
            )
        return _record_unknown(
            error="unknown",
            msg=f"Docker 观测失败（unknown）：{err_text}",
            keep=current,
        )
    except Exception as exc:  # noqa: BLE001 — 观测失败不抛
        kind = classify_docker_observation_error(str(exc)) or "unknown"
        return _record_unknown(
            error=kind,
            msg=f"Docker 观测异常：{exc}",
            keep=current,
        )


def _observe_static_status(
    workspace: Workspace, config: Config, registry: Registry, instance_id: str
) -> Status:
    """观测静态实例真实状态（WBS-17.07；BUG-071 / DEV-043 修复）。

    判定优先级（**健康优先**，保证向后兼容）：

    1. 未启用 → ``STOPPED``；
    2. pid 存活 或 hostPort HTTP 可达 → ``RUNNING``（BUG-052 防御：pid 抖动/缺失但
       服务在跑时按 HTTP 兜底）；
    3. 既未 pid 存活也不可达，且用户期望非 running（BUG-858：如 ``lwa import``
       后未启动的实例，static_sites 行 enabled=1 但 host_port 为 NULL）→
       ``STOPPED``（站点本就不该在服务，不看网关健康，避免误报
       ``CONFIG_INVALID`` 惊扰用户）；
    4. 既未 pid 存活也不可达且期望 running 时，按后端细化（DEV-043）：

       * Caddy 后端 + admin :2019 不可达 → ``GATEWAY_DOWN``（master 挂了，
         enabled 站点实际不可达——BUG-071：不再误标普通 stopped）；
       * Caddy 后端 + master 在线但站点端口不通 → ``CONFIG_INVALID``
         （路由/配置问题，BUG-069 类悬空 import 征兆）；
       * builtin 后端 → ``STOPPED``（进程已死，由 daemon reconcile 自愈）。
    """
    from local_webpage_access.models import DesiredState
    from local_webpage_access.static_gateway import StaticGateway

    row = registry.get_static_site(instance_id)
    if not row or not row.get("enabled"):
        return Status.STOPPED
    gateway = StaticGateway(workspace, config)
    host_port = row.get("host_port")

    # 1) pid 存活 → running
    pid_alive = False
    pid_path = workspace.run / f"static-{instance_id}.pid"
    if pid_path.is_file():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            pid = None
        if pid is not None:
            pid_alive = gateway._pid_alive(pid)
    if pid_alive:
        return Status.RUNNING
    # 2) hostPort HTTP 可达 → running（BUG-052：pid 缺失/抖动时 HTTP 兜底）
    if host_port is not None and gateway.health_check(int(host_port)):
        return Status.RUNNING

    # 3) BUG-858：enabled 但 desiredState≠running（import 后未启动等）——站点
    # 本就不该在服务，直接按 STOPPED 观测，不看网关健康（否则 Caddy master
    # 在线时未启动实例会被误标 CONFIG_INVALID）。
    inst_row = registry.get_instance(instance_id)
    desired = str((inst_row or {}).get("desired_state") or "")
    if desired and desired != DesiredState.RUNNING.value:
        return Status.STOPPED

    # 4) 既无 pid 也不可达：Caddy 模式下区分"网关不可达"与"配置无效"（DEV-043）
    if gateway.detect_backend() == "caddy":
        if not gateway._admin_alive():
            return Status.GATEWAY_DOWN
        return Status.CONFIG_INVALID
    return Status.STOPPED


__all__ = [
    "instance_lock",
    "start_instance",
    "stop_instance_op",
    "restart_instance",
    "recover_instance",
    "rebuild_instance",
    "cancel_build",
    "remove_instance",
    "observe_status",
]
