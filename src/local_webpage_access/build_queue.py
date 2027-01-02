"""构建队列与并发限制（WBS-20 / DEV-047 / IMP-039）。

默认构建并发为 1（设计 §16.2），保护 4G/8G 小主机免受并发构建 OOM。
并发数可通过 ``local-web.yml`` 的 ``buildConcurrency`` 配置（1~8）。

**跨进程互斥（DEV-047）**：``rebuild`` 可由 CLI / 管理页 / daemon 三个独立
进程触发，进程内 :class:`~threading.BoundedSemaphore` 只在单进程内生效，
跨进程并发上限形同虚设。改用 :class:`CrossProcessBuildGate`——基于 SQLite
（``run/build-locks.db``，WAL）的计数信号量，所有进程连同一 DB 文件，
``BEGIN IMMEDIATE`` + ``busy_timeout`` 串行化槽位分配。同实例并发仍由
:class:`~local_webpage_access.lifecycle.instance_lock` 在实例级兜底。

**构建取消（IMP-039）**：
* ``queued → cancelled``：获槽后跳过 builder；
* ``building → cancelling → cancelled|cancel_failed``：杀进程树，不假报成功；
* 持久化 build token / owner PID+identity / worker pid+pgid，防 PID 复用误杀。
"""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from local_webpage_access.build_process import (
    ProcessKillVerdict,
    enter_build_context,
    exit_build_context,
    get_build_process_hub,
    kill_pid_tree_verified,
    owner_process_identity,
    verify_pid_ownership,
)
from local_webpage_access.config import Config
from local_webpage_access.errors import BuildCancelled, LifecycleError
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.registry import Registry

log = get_logger("build_queue")

# 排队等待槽位的默认超时（秒）；None 表示无限等待。
_DEFAULT_WAIT_TIMEOUT: float | None = 1800.0

# 跨进程闸门轮询间隔（秒）：拿不到槽位时多久重试一次。
_GATE_POLL_INTERVAL = 0.1

# 取消进行中构建的默认等待超时（秒）。
_DEFAULT_CANCEL_WAIT = 60.0

_BUILD_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"queued", "building", "cancelled", "failed"}),
    "building": frozenset({"building", "cancelling", "cancelled", "success", "failed"}),
    "cancelling": frozenset({"cancelling", "cancelled", "cancel_failed", "failed"}),
    "success": frozenset({"success"}),
    "failed": frozenset({"failed"}),
    "cancelled": frozenset({"cancelled"}),
    "cancel_failed": frozenset({"cancel_failed"}),
}

# 进程内单例（BUG-022）
_global_queue: "BuildQueue | None" = None
_global_queue_guard = threading.Lock()
# BUG-361：闸门按 (db_path, concurrency) 缓存；切换 concurrency 时须淘汰旧项。
_gates: dict[tuple[str, int], "CrossProcessBuildGate"] = {}
_gates_guard = threading.Lock()


def get_build_queue(config: Config, registry: Registry) -> "BuildQueue":
    """返回进程内共享的 :class:`BuildQueue` 单例（BUG-022）。"""
    global _global_queue
    with _global_queue_guard:
        if (
            _global_queue is None
            or _global_queue.concurrency != max(1, config.buildConcurrency)
            or _global_queue._gate.db_path != _gate_db_path(registry)  # noqa: SLF001
        ):
            _close_global_queue()
            _global_queue = BuildQueue(config, registry)
        else:
            _global_queue.registry = registry
        return _global_queue


def _close_global_queue() -> None:
    global _global_queue
    if _global_queue is not None:
        # B01：并发度/路径切换只能退役旧 gate，由在途 run 释放最后引用后再关闭，
        # 不得直接 close 打断其槽位释放与终态落盘。
        _global_queue._gate._retire()  # noqa: SLF001
        _global_queue = None


def _reset_global_queue() -> None:
    """丢弃进程内单例（测试隔离用）。"""
    with _global_queue_guard:
        _close_global_queue()
    # 同步清空闸门缓存，避免测试间泄漏 closed gate / SQLite 句柄。
    with _gates_guard:
        for gate in list(_gates.values()):
            try:
                gate.close()
            except Exception:  # noqa: BLE001
                pass
        _gates.clear()


def _gate_db_path(registry: Registry) -> Path:
    """闸门 DB 紧邻 registry DB（同目录），保证测试按工作区隔离。"""
    return registry.db_path.parent / "build-locks.db"


@dataclass
class BuildTask:
    """构建任务描述（WBS-20.01 / IMP-039）。"""

    instance_id: str
    status: str = "queued"  # queued/building/cancelling/success/failed/cancelled/cancel_failed
    queued_at: float | None = None
    started_at: float | None = None
    finished_at: float | None = None
    error: str | None = None
    build_token: str = field(default_factory=lambda: uuid.uuid4().hex)
    cancel_requested_at: float | None = None


@dataclass
class CancelResult:
    """``cancel`` / ``cancel_build`` 的结构化结果（不假报成功）。"""

    instance_id: str
    outcome: str  # cancelled | cancelling | cancel_failed | noop | already_done
    previous_status: str | None = None
    message: str = ""

    def __bool__(self) -> bool:
        return self.outcome in ("cancelled", "cancelling")


# ---- 跨进程闸门（DEV-047）----------------------------------------------------


def _pid_alive(pid: int) -> bool:
    """跨平台检查进程是否存活（用于回收崩溃残留的槽位）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
            handle = kernel32.OpenProcess(0x1000, False, pid)  # SYNCHRONIZE
            if handle:
                kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, OverflowError):
        return False
    return True


@dataclass
class _PendingWorkerKill:
    """延迟到写事务外执行的 worker 核实终止与槽位回收（W13.3 / M32）。"""

    instance_id: str
    build_token: str
    worker_pid: int
    expected_pgid: int | None
    expected_identity: str
    expected_start_identity: str
    slot: int | None = None
    slot_pid: int | None = None


class CrossProcessBuildGate:
    """基于 SQLite 的跨进程计数信号量 + 构建任务持久化（DEV-047 / IMP-039）。"""

    def __init__(
        self,
        db_path: Path,
        concurrency: int,
        *,
        poll_interval: float = _GATE_POLL_INTERVAL,
    ) -> None:
        self.db_path = Path(db_path)
        self.concurrency = max(1, concurrency)
        self.poll_interval = poll_interval
        self._lock = threading.RLock()
        self._pending_kills: list[_PendingWorkerKill] = []  # 评审-组3 / M32
        self._conn: sqlite3.Connection | None = None
        self._closed = False
        self._retired = False
        self._local_users = 0
        self._init_schema()

    def _conn_or_open(self) -> sqlite3.Connection:
        # BUG-362：close 后禁止重开，避免 _closed=True 时残留连接永不关闭。
        if self._closed:
            raise RuntimeError("CrossProcessBuildGate 已关闭，不能再打开连接")
        if self._conn is None:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=30,
                isolation_level=None,
                check_same_thread=False,
            )
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.execute("PRAGMA synchronous=NORMAL")
            self._conn = conn
        return self._conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._conn_or_open()
            conn.execute(
                "CREATE TABLE IF NOT EXISTS build_slots ("
                "slot INTEGER PRIMARY KEY, "
                "instance_id TEXT NOT NULL, "
                "pid INTEGER NOT NULL, "
                "acquired_at REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS build_tasks ("
                "instance_id TEXT PRIMARY KEY, "
                "build_token TEXT NOT NULL, "
                "status TEXT NOT NULL, "
                "owner_pid INTEGER NOT NULL, "
                "owner_identity TEXT, "
                "worker_pid INTEGER, "
                "worker_pgid INTEGER, "
                "worker_identity TEXT, "
                "worker_start_identity TEXT, "
                "cancel_requested_at REAL, "
                "updated_at REAL NOT NULL)"
            )
            # 旧 build-locks.db 平滑补列（启动标识，防 PID 复用）
            columns = {
                row[1] for row in conn.execute("PRAGMA table_info(build_tasks)").fetchall()
            }
            if "worker_start_identity" not in columns:
                conn.execute(
                    "ALTER TABLE build_tasks ADD COLUMN worker_start_identity TEXT"
                )

    def _try_acquire(self, instance_id: str, *, _allow_retry: bool = True) -> int | None:
        """尝试立即获取一个槽位；无空闲返回 ``None``。"""
        with self._lock:
            conn = self._conn_or_open()
            conn.execute("BEGIN IMMEDIATE")
            try:
                self._reclaim_dead(conn)
                taken = {row[0] for row in conn.execute("SELECT slot FROM build_slots")}
                slot = next((s for s in range(self.concurrency) if s not in taken), None)
                if slot is None:
                    if self._pending_kills and _allow_retry:
                        # 回收 worker 需在写事务外终止；提交回收结果后最多重试一次，
                        # 成功才释放槽位，未核实（kill 失败）则保留占用不提前放行，
                        # 也不再次回收重入，避免无界递归。
                        conn.execute("COMMIT")
                        self._drain_pending_kills()
                        return self._try_acquire(instance_id, _allow_retry=False)
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    "INSERT INTO build_slots(slot, instance_id, pid, acquired_at) VALUES(?,?,?,?)",
                    (slot, instance_id, os.getpid(), time.time()),
                )
                conn.execute("COMMIT")
                self._drain_pending_kills()
                return slot
            except sqlite3.OperationalError:
                # 评审-组3：database is locked 等瞬态冲突不直接上抛（否则 run()
                # 把任务误标 failed）；回滚后交 acquire 轮询重试
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                self._drain_pending_kills()
                return None
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                self._drain_pending_kills()
                raise

    def _queue_pending_worker_kill(
        self,
        *,
        instance_id: str,
        build_token: str,
        worker_pid: int,
        worker_pgid: int | None,
        worker_identity: str,
        worker_start_identity: str,
        slot: int | None = None,
        slot_pid: int | None = None,
    ) -> None:
        for item in self._pending_kills:
            if (
                item.instance_id == instance_id
                and item.build_token == build_token
                and item.worker_pid == worker_pid
            ):
                if item.slot is None and slot is not None:
                    item.slot = slot
                    item.slot_pid = slot_pid
                return
        self._pending_kills.append(
            _PendingWorkerKill(
                instance_id=instance_id,
                build_token=build_token,
                worker_pid=int(worker_pid),
                expected_pgid=int(worker_pgid) if worker_pgid is not None else None,
                expected_identity=str(worker_identity or ""),
                expected_start_identity=str(worker_start_identity or ""),
                slot=slot,
                slot_pid=slot_pid,
            )
        )

    def _reclaim_dead(self, conn: sqlite3.Connection) -> None:
        """回收持有者进程已死的槽位/任务（崩溃残留）。

        评审-组3：进程终止（TERM 5s + KILL 5s）**移出** BEGIN IMMEDIATE 写事务
        ——此前在事务内 kill，build-locks.db 写锁可被长期持有，其它进程
        busy_timeout 30s 后抛 OperationalError 并把任务误标 failed。现改为：
        事务内只收集/改库，进程杀放到事务外（下次 acquire 前统一执行）。

        M32：先核实 worker 身份/启动标识/进程组。未核实（信息缺失或读取失败）
        时保留槽位与任务，不向归属不明的进程发信号；核实匹配时延迟到事务外
        终止，确认成功后才释放槽位和收尾任务。
        """
        slot_rows = conn.execute(
            "SELECT slot, instance_id, pid FROM build_slots"
        ).fetchall()
        task_rows = conn.execute(
            "SELECT instance_id, build_token, owner_pid, status, worker_pid, "
            "worker_pgid, worker_identity, worker_start_identity FROM build_tasks "
            "WHERE status IN ('queued','building','cancelling') "
            "OR (status='cancel_failed' AND worker_pid IS NOT NULL)"
        ).fetchall()
        active_tasks: dict[str, sqlite3.Row] = {}
        now = time.time()
        for row in task_rows:
            if not _pid_alive(int(row["owner_pid"])):
                active_tasks[str(row["instance_id"])] = row

        def _worker_verdict(row: sqlite3.Row) -> ProcessKillVerdict | None:
            worker_pid = row["worker_pid"]
            if worker_pid is None:
                return None
            return verify_pid_ownership(
                int(worker_pid),
                expected_pgid=int(row["worker_pgid"])
                if row["worker_pgid"] is not None
                else None,
                expected_identity=str(row["worker_identity"] or ""),
                expected_start_identity=str(row["worker_start_identity"] or ""),
            )

        # 1) 持有者已死的槽位：有归属未核实的 worker 时保留占用
        for slot, iid, pid in slot_rows:
            if _pid_alive(int(pid)):
                continue
            task = active_tasks.get(str(iid))
            verdict = _worker_verdict(task) if task is not None else None
            if verdict is not None:
                if verdict.status == "unverified":
                    log.warning(
                        "回收槽位 %s 推迟：worker %s 归属未核实（%s），保留占用",
                        slot,
                        task["worker_pid"] if task is not None else "?",
                        verdict.reason,
                    )
                    continue
                if verdict.status == "match":
                    assert task is not None
                    self._queue_pending_worker_kill(
                        instance_id=str(task["instance_id"]),
                        build_token=str(task["build_token"]),
                        worker_pid=int(task["worker_pid"]),
                        worker_pgid=task["worker_pgid"],
                        worker_identity=str(task["worker_identity"] or ""),
                        worker_start_identity=str(task["worker_start_identity"] or ""),
                        slot=int(slot),
                        slot_pid=int(pid),
                    )
                    continue
            conn.execute(
                "DELETE FROM build_slots WHERE slot=? AND pid=?", (int(slot), int(pid))
            )

        # 2) 持有者已死的任务行：核实/延迟终止 worker 后再收尾
        for iid, row in active_tasks.items():
            if any(
                p.instance_id == iid and p.build_token == str(row["build_token"])
                for p in self._pending_kills
            ):
                continue
            verdict = _worker_verdict(row)
            if verdict is not None:
                if verdict.status == "unverified":
                    log.warning(
                        "任务 %s 回收推迟：worker %s 归属未核实（%s），保留槽位",
                        iid,
                        row["worker_pid"],
                        verdict.reason,
                    )
                    continue
                if verdict.status == "match":
                    # 可能存在任务行但槽位已不可见（崩溃边界）；同样延迟终止
                    self._queue_pending_worker_kill(
                        instance_id=iid,
                        build_token=str(row["build_token"]),
                        worker_pid=int(row["worker_pid"]),
                        worker_pgid=row["worker_pgid"],
                        worker_identity=str(row["worker_identity"] or ""),
                        worker_start_identity=str(row["worker_start_identity"] or ""),
                    )
                    continue
            conn.execute(
                "UPDATE build_tasks SET status=?, "
                "cancel_requested_at=COALESCE(cancel_requested_at, ?), "
                "worker_pid=NULL, worker_pgid=NULL, worker_identity=NULL, "
                "worker_start_identity=NULL, updated_at=? "
                "WHERE instance_id=? AND build_token=?",
                ("cancelled", now, now, iid, str(row["build_token"])),
            )

    def _finish_pending_worker_kill(self, item: _PendingWorkerKill) -> None:
        """终止已核实匹配的 worker 后，释放其槽位并收尾对应代次任务。"""
        conn = self._conn_or_open()
        now = time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if item.slot is not None and item.slot_pid is not None:
                conn.execute(
                    "DELETE FROM build_slots WHERE slot=? AND pid=? AND instance_id=?",
                    (item.slot, item.slot_pid, item.instance_id),
                )
            conn.execute(
                "UPDATE build_tasks SET status=?, "
                "cancel_requested_at=COALESCE(cancel_requested_at, ?), "
                "worker_pid=NULL, worker_pgid=NULL, worker_identity=NULL, "
                "worker_start_identity=NULL, updated_at=? "
                "WHERE instance_id=? AND build_token=? AND status IN "
                "('queued','building','cancelling','cancel_failed')",
                ("cancelled", now, now, item.instance_id, item.build_token),
            )
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
            raise

    def _drain_pending_kills(self) -> None:
        """执行 _reclaim_dead 收集的进程终止（在写事务外调用）。

        仅当终止成功或已核实原 worker 不在（含 PID 被无关进程复用）时才
        释放槽位；未核实/终止失败保留占用并记录，等待下次重试或人工处理。
        """
        while self._pending_kills:
            item = self._pending_kills.pop(0)
            try:
                verdict = kill_pid_tree_verified(
                    item.worker_pid,
                    expected_pgid=item.expected_pgid,
                    expected_identity=item.expected_identity,
                    expected_start_identity=item.expected_start_identity,
                )
            except Exception as exc:  # noqa: BLE001 — best-effort
                log.warning("worker %s 终止异常，保留槽位：%s", item.worker_pid, exc)
                continue
            if not verdict.safe_to_release:
                log.warning(
                    "worker %s 未核实或终止失败（%s：%s），保留槽位与任务 %s",
                    item.worker_pid,
                    verdict.status,
                    verdict.reason,
                    item.instance_id,
                )
                continue
            with contextlib.suppress(Exception):  # noqa: BLE001 — best-effort
                self._finish_pending_worker_kill(item)

    def acquire(
        self,
        instance_id: str,
        timeout: float | None,
        *,
        build_token: str | None = None,
    ) -> int | None:
        """阻塞获取槽位，超时返回 ``None``；``timeout=None`` 无限等待。"""
        slot = self._try_acquire(instance_id)
        if slot is not None:
            return slot
        if timeout is not None and timeout <= 0:
            return None
        deadline = time.monotonic() + timeout if timeout is not None else None
        while True:
            if build_token is not None and self.is_cancel_requested(
                instance_id, build_token=build_token
            ):
                return None
            slot = self._try_acquire(instance_id)
            if slot is not None:
                return slot
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(self.poll_interval)

    def release(self, slot: int | None) -> None:
        if slot is None:
            return
        with self._lock:
            conn = self._conn_or_open()
            conn.execute(
                "DELETE FROM build_slots WHERE slot=? AND pid=?",
                (slot, os.getpid()),
            )

    def release_instance_slots(self, instance_id: str) -> None:
        """取消收尾：释放本进程为该实例持有的槽位（防泄漏）。"""
        with self._lock:
            conn = self._conn_or_open()
            conn.execute(
                "DELETE FROM build_slots WHERE instance_id=? AND pid=?",
                (instance_id, os.getpid()),
            )

    def active_slots(self) -> int:
        with self._lock:
            conn = self._conn_or_open()
            row = conn.execute("SELECT COUNT(*) FROM build_slots").fetchone()
            return int(row[0]) if row else 0

    def has_active_slot(self, instance_id: str) -> bool:
        """检查该实例当前是否仍持有构建槽位（用于区分仍在 run 收尾与已退出）。"""
        with self._lock:
            conn = self._conn_or_open()
            row = conn.execute(
                "SELECT 1 FROM build_slots WHERE instance_id=? LIMIT 1",
                (instance_id,),
            ).fetchone()
            return row is not None

    # ---- build_tasks 持久化（IMP-039）--------------------------------------

    def upsert_build_task(
        self,
        *,
        instance_id: str,
        build_token: str,
        status: str,
        owner_pid: int,
        owner_identity: str,
        worker_pid: int | None = None,
        worker_pgid: int | None = None,
        worker_identity: str | None = None,
        worker_start_identity: str | None = None,
        cancel_requested_at: float | None = None,
        replace_generation: bool = False,
        reject_active_other: bool = False,
    ) -> bool:
        with self._lock:
            conn = self._conn_or_open()
            now = time.time()
            conn.execute("BEGIN IMMEDIATE")
            try:
                if reject_active_other:
                    # B02：上一次进程崩溃遗留的 queued/building/cancelling 行或槽位
                    # 必须先在同一写事务内自愈，否则新任务会在 acquire 前被永久拒绝。
                    self._reclaim_dead(conn)
                row = conn.execute(
                    "SELECT * FROM build_tasks WHERE instance_id=?",
                    (instance_id,),
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO build_tasks("
                        "instance_id, build_token, status, owner_pid, owner_identity, "
                        "worker_pid, worker_pgid, worker_identity, worker_start_identity, "
                        "cancel_requested_at, updated_at"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            instance_id,
                            build_token,
                            status,
                            owner_pid,
                            owner_identity,
                            worker_pid,
                            worker_pgid,
                            worker_identity,
                            worker_start_identity,
                            cancel_requested_at,
                            now,
                        ),
                    )
                elif row["build_token"] != build_token:
                    if not replace_generation:
                        conn.execute("ROLLBACK")
                        self._drain_pending_kills()
                        return False
                    if reject_active_other and (
                        str(row["status"]) in ("queued", "building", "cancelling")
                        or conn.execute(
                            "SELECT 1 FROM build_slots WHERE instance_id=? LIMIT 1",
                            (instance_id,),
                        ).fetchone()
                        is not None
                    ):
                        # M29：同实例已有活动代次/持有槽位时，新任务不得覆盖其行。
                        conn.execute("ROLLBACK")
                        self._drain_pending_kills()
                        return False
                    conn.execute(
                        "UPDATE build_tasks SET build_token=?, status=?, owner_pid=?, "
                        "owner_identity=?, worker_pid=?, worker_pgid=?, "
                        "worker_identity=?, worker_start_identity=?, "
                        "cancel_requested_at=?, updated_at=? "
                        "WHERE instance_id=?",
                        (
                            build_token,
                            status,
                            owner_pid,
                            owner_identity,
                            worker_pid,
                            worker_pgid,
                            worker_identity,
                            worker_start_identity,
                            cancel_requested_at,
                            now,
                            instance_id,
                        ),
                    )
                else:
                    allowed = _BUILD_TASK_TRANSITIONS.get(
                        str(row["status"]), frozenset({str(row["status"])})
                    )
                    if status not in allowed:
                        conn.execute("ROLLBACK")
                        return False
                    conn.execute(
                        "UPDATE build_tasks SET status=?, owner_pid=?, "
                        "owner_identity=?, worker_pid=COALESCE(?, worker_pid), "
                        "worker_pgid=COALESCE(?, worker_pgid), "
                        "worker_identity=COALESCE(?, worker_identity), "
                        "worker_start_identity=COALESCE(?, worker_start_identity), "
                        "cancel_requested_at=COALESCE(?, cancel_requested_at), "
                        "updated_at=? WHERE instance_id=? AND build_token=?",
                        (
                            status,
                            owner_pid,
                            owner_identity,
                            worker_pid,
                            worker_pgid,
                            worker_identity,
                            worker_start_identity,
                            cancel_requested_at,
                            now,
                            instance_id,
                            build_token,
                        ),
                    )
                conn.execute("COMMIT")
                self._drain_pending_kills()
                return True
            except Exception:
                if conn.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                self._drain_pending_kills()
                raise

    def update_build_task(
        self,
        instance_id: str,
        *,
        build_token: str,
        status: str | None = None,
        worker_pid: int | None = None,
        worker_pgid: int | None = None,
        worker_identity: str | None = None,
        worker_start_identity: str | None = None,
        cancel_requested_at: float | None = None,
        clear_worker: bool = False,
    ) -> bool:
        with self._lock:
            conn = self._conn_or_open()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT * FROM build_tasks WHERE instance_id=? AND build_token=?",
                    (instance_id, build_token),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False
                data = dict(row)
                if status is not None:
                    allowed = _BUILD_TASK_TRANSITIONS.get(
                        str(data["status"]), frozenset({str(data["status"])})
                    )
                    if status not in allowed:
                        conn.execute("ROLLBACK")
                        return False
                    data["status"] = status
                if clear_worker:
                    data["worker_pid"] = None
                    data["worker_pgid"] = None
                    data["worker_identity"] = None
                    data["worker_start_identity"] = None
                else:
                    if worker_pid is not None:
                        data["worker_pid"] = worker_pid
                    if worker_pgid is not None:
                        data["worker_pgid"] = worker_pgid
                    if worker_identity is not None:
                        data["worker_identity"] = worker_identity
                    if worker_start_identity is not None:
                        data["worker_start_identity"] = worker_start_identity
                if cancel_requested_at is not None:
                    data["cancel_requested_at"] = cancel_requested_at
                data["updated_at"] = time.time()
                conn.execute(
                    "UPDATE build_tasks SET status=?, worker_pid=?, worker_pgid=?, "
                    "worker_identity=?, worker_start_identity=?, "
                    "cancel_requested_at=?, updated_at=? "
                    "WHERE instance_id=? AND build_token=?",
                    (
                        data["status"],
                        data["worker_pid"],
                        data["worker_pgid"],
                        data["worker_identity"],
                        data.get("worker_start_identity"),
                        data["cancel_requested_at"],
                        data["updated_at"],
                        instance_id,
                        build_token,
                    ),
                )
                conn.execute("COMMIT")
                return True
            except Exception:
                if conn.in_transaction:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")
                raise

    def get_build_task(self, instance_id: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._conn_or_open()
            row = conn.execute(
                "SELECT * FROM build_tasks WHERE instance_id=?", (instance_id,)
            ).fetchone()
            return dict(row) if row is not None else None

    def clear_build_task(self, instance_id: str) -> None:
        with self._lock:
            conn = self._conn_or_open()
            conn.execute("DELETE FROM build_tasks WHERE instance_id=?", (instance_id,))

    def is_cancel_requested(self, instance_id: str, *, build_token: str) -> bool:
        row = self.get_build_task(instance_id)
        if row is None or row["build_token"] != build_token:
            return False
        # BUG-278：跨进程取消写 status=cancelled + cancel_requested_at，owner 必须认
        return row["status"] in ("cancelling", "cancelled") or (
            row.get("cancel_requested_at") is not None
        )

    def _try_retain_local(self) -> bool:
        """M29：未关闭的 gate 才可持有；退役 gate 在最后一个持有者释放后关闭。"""
        with self._lock:
            if self._closed or self._retired:
                return False
            self._local_users += 1
            return True

    def _release_local(self) -> None:
        should_close = False
        with self._lock:
            if self._local_users > 0:
                self._local_users -= 1
            if self._retired and self._local_users == 0 and not self._closed:
                should_close = True
        if should_close:
            self.close()

    def _retire(self) -> None:
        with self._lock:
            self._retired = True
            local_users = self._local_users
            closed = self._closed
        if local_users == 0 and not closed:
            self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None


def _operation_record(
    task: BuildTask,
    *,
    status: str,
    error: str | None = None,
    kind: str = "build",
    source: str = "build_queue",
) -> dict[str, Any]:
    """把构建任务记录为一条 ``lastOperation`` 操作态记录（S2-02 / D4 / BUG-1670）。"""
    record: dict[str, Any] = {
        "kind": kind,
        "status": status,
        "buildId": task.build_token,
        "source": source,
    }
    started = task.started_at or task.queued_at
    if started:
        from datetime import datetime

        record["startedAt"] = datetime.fromtimestamp(started).astimezone().isoformat(timespec="seconds")
    if status in ("queued", "building", "running"):
        record["pid"] = os.getpid()
    else:
        record["finishedAt"] = now_iso()
    if error:
        record["error"] = error[:500]
    return record


class BuildQueue:
    """构建并发限流器（WBS-20.02~07 / DEV-047 / IMP-039）。"""

    def __init__(
        self,
        config: Config,
        registry: Registry,
        *,
        concurrency: int | None = None,
        wait_timeout: float | None = _DEFAULT_WAIT_TIMEOUT,
    ) -> None:
        self.registry = registry
        self.concurrency = concurrency if concurrency is not None else config.buildConcurrency
        if self.concurrency < 1:
            self.concurrency = 1
        self.wait_timeout = wait_timeout
        self._gate = _shared_gate(registry, self.concurrency)
        self._tasks: dict[str, BuildTask] = {}
        self._active_instances: dict[str, str] = {}
        self._guard = threading.Lock()
        self._finish_events: dict[str, threading.Event] = {}

    # ---- 核心 API ----------------------------------------------------------

    def run(
        self,
        instance_id: str,
        builder: Callable[[str], Any],
        *,
        wait_timeout: float | None = None,
    ) -> Any:
        """排队执行一次构建；支持排队取消与进行中取消（IMP-039）。"""
        # 并发度调整可能已退役旧 gate；新任务改用当前共享 gate，且持有期间不得关闭。
        while True:
            gate = self._gate
            if gate._try_retain_local():  # noqa: SLF001
                break
            fresh = _shared_gate(self.registry, self.concurrency)
            with self._guard:
                if self._gate is gate:
                    self._gate = fresh
        retained = True
        timeout = wait_timeout if wait_timeout is not None else self.wait_timeout
        finish_ev = threading.Event()
        # M29：内存登记与 initial_persist 必须在同一把 _guard 内完成，否则
        # cancel() 可能在两步之间看到内存 queued 任务并写 cancelled，随后
        # initial_persist 又用 queued 覆盖持久化行，造成取消误判/丢失。
        try:
            with self._guard:
                task = self._register_task_locked(instance_id)
                self._finish_events[instance_id] = finish_ev
                initial_persist = self._persist_task(
                    task,
                    status="queued",
                    replace_generation=True,
                    reject_active_other=True,
                    gate=gate,
                )
                if initial_persist is not True:
                    if self._active_instances.get(instance_id) == task.build_token:
                        self._active_instances.pop(instance_id, None)
                    if self._tasks.get(instance_id) is task:
                        self._tasks.pop(instance_id, None)
                    if self._finish_events.get(instance_id) is finish_ev:
                        self._finish_events.pop(instance_id, None)
        except Exception:
            # 同实例并发被拒时不得遗留 gate 持有计数，否则旧 gate 永不关闭。
            if retained:
                gate._release_local()  # noqa: SLF001
            raise
        if initial_persist is not True:
            finish_ev.set()
            if retained:
                gate._release_local()  # noqa: SLF001
                retained = False
            if initial_persist is False:
                raise LifecycleError(
                    f"实例 {instance_id} 已有进行中的构建任务，拒绝覆盖当前代次",
                    code="build_in_progress",
                    instance_id=instance_id,
                )
            raise LifecycleError(
                f"实例 {instance_id} 构建任务登记失败，未执行构建",
                code="build_queue_unavailable",
                instance_id=instance_id,
            )
        self._clear_terminal_sidecar(instance_id)

        slot: int | None = None
        try:
            slot = gate.acquire(instance_id, 0.0)
            if slot is None:
                with self._guard:
                    if self._cancel_pending(task, instance_id, gate=gate):
                        self._finish_task_local(task, "cancelled", gate=gate)
                        finish_ev.set()
                        raise LifecycleError(
                            f"实例 {instance_id} 构建已取消",
                            instance_id=instance_id,
                        )
                self._mark_queued(instance_id, task, gate=gate)
                slot = gate.acquire(instance_id, timeout, build_token=task.build_token)
                if slot is None:
                    with self._guard:
                        if self._cancel_pending(task, instance_id, gate=gate):
                            self._finish_task_local(task, "cancelled", gate=gate)
                            finish_ev.set()
                            raise LifecycleError(
                                f"实例 {instance_id} 构建已取消",
                                instance_id=instance_id,
                            )
                    self._mark_timeout(instance_id, task, timeout, gate=gate)
                    finish_ev.set()
                    raise LifecycleError(
                        f"实例 {instance_id} 构建排队超时（{timeout}s）",
                        instance_id=instance_id,
                    )

            with self._guard:
                # BUG-278：跨进程 cancel 只改持久化行，须合并 DB 与内存状态
                if self._cancel_pending(task, instance_id, gate=gate):
                    self.registry.add_event(instance_id, "build_cancel", "排队任务已取消，跳过构建")
                    log.info("实例 %s 构建已取消，跳过 builder", instance_id)
                    self._finish_task_local(task, "cancelled", gate=gate)
                    raise LifecycleError(
                        f"实例 {instance_id} 构建已取消",
                        instance_id=instance_id,
                    )
                task.status = "building"
            task.started_at = time.time()
            if self._persist_task(task, status="building", gate=gate) is not True:  # 评审-组3：持久化异常返回 None 也不得放行
                with self._guard:
                    self._cancel_pending(task, instance_id, gate=gate)
                    self._finish_task_local(task, "cancelled", gate=gate)
                raise LifecycleError(
                    f"实例 {instance_id} 构建已取消",
                    instance_id=instance_id,
                )
            self.registry.add_event(instance_id, "build_start", "获得构建槽位，开始构建")
            self._mark_operation_building(task)
            enter_build_context(instance_id, build_token=task.build_token)
            try:
                result = builder(instance_id)
            finally:
                exit_build_context(instance_id)
            with self._guard:
                if self._cancel_pending(task, instance_id, gate=gate) or task.status in (
                    "cancelling",
                    "cancelled",
                ):
                    # 竞态：取消已发起但 builder 仍跑完 → 保留 cancelled，不改 success
                    self._finish_task_local(task, "cancelled", gate=gate)
                    raise LifecycleError(
                        f"实例 {instance_id} 构建已取消",
                        instance_id=instance_id,
                    )
            # BUG-1708/1717：成功终态必须在持久化接受 building->success 之后才发布到
            # 内存 task.status 与操作记录；在此之前本地 cancel 看到的仍是 building，
            # 绝不提前返回 already_done/success。同时 run 全程持有 build_slots，
            # status.py 在槽位释放前绝不抢占回收（兼顾 BUG-1686）。
            if self._persist_terminal_with_retry(task, "success", gate=gate) is not True:  # 评审-组3：持久化异常返回 None 也不得放行
                with self._guard:
                    self._cancel_pending(task, instance_id, gate=gate)
                    self._finish_task_local(task, "cancelled", gate=gate)
                raise LifecycleError(
                    f"实例 {instance_id} 构建已取消",
                    instance_id=instance_id,
                )
            with self._guard:
                task.status = "success"
                task.finished_at = time.time()
            self._settle_operation_record(task, "succeeded", gate=gate)
            return result
        except BuildCancelled as exc:
            with self._guard:
                task.status = "cancelled"
                task.error = str(exc)
                task.finished_at = time.time()
            self._update_instance_cancelled(instance_id, str(exc), build_token=task.build_token, gate=gate)
            self._persist_terminal_with_retry(task, "cancelled", gate=gate)
            raise LifecycleError(
                f"实例 {instance_id} 构建已取消",
                instance_id=instance_id,
            ) from exc
        except Exception as exc:
            with self._guard:
                if task.status in ("cancelled", "cancelling"):
                    task.status = "cancelled"
                    task.error = str(exc)
                    task.finished_at = time.time()
                    self._update_instance_cancelled(
                        instance_id, str(exc), build_token=task.build_token
                    )
                    self._persist_terminal_with_retry(task, "cancelled", gate=gate)
                    raise LifecycleError(
                        f"实例 {instance_id} 构建已取消",
                        instance_id=instance_id,
                    ) from exc
                task.status = "failed"
                task.error = str(exc)
                task.finished_at = time.time()
            self._settle_operation_record(task, "failed", error=str(exc), gate=gate)
            self._persist_failed_terminal(task, gate=gate)
            raise
        finally:
            gate.release(slot)
            finish_ev.set()
            with self._guard:
                if self._active_instances.get(instance_id) == task.build_token:
                    self._active_instances.pop(instance_id, None)
                if self._finish_events.get(instance_id) is finish_ev:
                    self._finish_events.pop(instance_id, None)
            if retained:
                gate._release_local()  # noqa: SLF001

    def cancel(
        self,
        instance_id: str,
        *,
        wait_timeout: float = _DEFAULT_CANCEL_WAIT,
    ) -> CancelResult:
        """幂等取消构建（IMP-039）。

        * queued → 立即 cancelled（builder 永不调用）；
        * building → cancelling，杀进程树，等待 cancelled|cancel_failed；
        * 已终态 → already_done（不篡改）；
        * 无任务 → noop（不假报成功）。
        """
        hub = get_build_process_hub()

        with self._guard:
            task = self._tasks.get(instance_id)
            if task is not None:
                prev = task.status
                if prev in ("success", "failed", "cancelled", "cancel_failed"):
                    # 缓存只代表本进程的上一代。任务行仍在途时，先尝试修复
                    # 已释放槽位但未能提交的同代终态，不要永远只返回缓存。
                    persisted_row = self._gate.get_build_task(instance_id)
                    if persisted_row and persisted_row["build_token"] != task.build_token:
                        self._tasks.pop(instance_id, None)
                        task = None
                    elif persisted_row:
                        result = self._persisted_cancel_result(
                            persisted_row, instance_id=instance_id,
                            build_token=task.build_token, previous_status=prev,
                        )
                        if result is None:
                            result = self._reconcile_terminal_from_operation(
                                instance_id, build_token=task.build_token, previous_status=prev,
                            )
                        if result is not None:
                            return result
                    if task is not None:
                        outcome = "cancelled" if prev == "cancelled" else "already_done"
                        if prev == "cancel_failed":
                            outcome = "cancel_failed"
                        return CancelResult(
                            instance_id=instance_id,
                            outcome=outcome,
                            previous_status=prev,
                            message=f"任务已处于终态 {prev}",
                        )
            if task is not None:
                if prev == "cancelling":
                    # 重复请求：等待同一最终态
                    pass
                elif prev == "queued":
                    task.status = "cancelled"
                    task.cancel_requested_at = time.time()
                    task.finished_at = time.time()
                    self._persist_task(task, status="cancelled")
                    self.registry.add_event(instance_id, "build_cancel", "排队任务已取消")
                    log.info("实例 %s 排队构建已取消", instance_id)
                    self._settle_operation_record(task, "cancelled", error="构建已取消")
                    return CancelResult(
                        instance_id=instance_id,
                        outcome="cancelled",
                        previous_status="queued",
                        message="排队任务已取消",
                    )
                elif prev == "building":
                    requested_at = time.time()
                    accepted = self._persist_task(
                        task, status="cancelling", cancel_requested_at=requested_at,
                    )
                    if accepted is not True:
                        # 持久化 success 到发布内存终态之间，取消可能已输掉竞争。
                        # 必须在发信号、写超时结果之前核对实际任务及代次。
                        result = self._persisted_cancel_result(
                            self._gate.get_build_task(instance_id),
                            instance_id=instance_id,
                            build_token=task.build_token,
                            previous_status=prev,
                        )
                        if result is not None:
                            return result
                    task.status = "cancelling"
                    task.cancel_requested_at = requested_at
                    # S2-02 / D4：cancelling 是任务行中间态，不落实例 status
                    # （实例状态只由观测决定）；终态 cancelled 由收尾路径写操作态。
                    self.registry.add_event(instance_id, "build_cancel", "正在取消进行中的构建")
                finish_ev = self._finish_events.get(instance_id)
            else:
                finish_ev = None

        # 无内存任务：尝试跨进程持久化行
        if task is None:
            row = self._gate.get_build_task(instance_id)
            if row is None or row["status"] in (
                "success",
                "failed",
                "cancelled",
                "cancel_failed",
            ):
                if row and row["status"] == "cancelled":
                    return CancelResult(
                        instance_id=instance_id,
                        outcome="cancelled",
                        previous_status="cancelled",
                        message="任务已取消",
                    )
                if row and row["status"] in ("success", "failed", "cancel_failed"):
                    return CancelResult(
                        instance_id=instance_id,
                        outcome="already_done"
                        if row["status"] != "cancel_failed"
                        else "cancel_failed",
                        previous_status=row["status"],
                        message=f"无活动构建（{row['status']}）",
                    )
                self.registry.add_event(instance_id, "build_cancel", "无活动构建，忽略取消请求")
                return CancelResult(
                    instance_id=instance_id,
                    outcome="noop",
                    previous_status=None,
                    message="无活动构建",
                )
            prev = row["status"]
            expected_token = str(row["build_token"])
            if prev == "queued":
                updated = self._gate.update_build_task(
                    instance_id,
                    build_token=expected_token,
                    status="cancelled",
                    cancel_requested_at=time.time(),
                )
                if not updated:
                    current_row = self._gate.get_build_task(instance_id)
                    result = self._persisted_cancel_result(
                        current_row,
                        instance_id=instance_id,
                        build_token=expected_token,
                        previous_status=prev,
                    )
                    if result is not None:
                        return result
                self.registry.add_event(instance_id, "build_cancel", "排队任务已取消（跨进程）")
                return CancelResult(
                    instance_id=instance_id,
                    outcome="cancelled",
                    previous_status="queued",
                    message="排队任务已取消",
                )
            # building / cancelling：先核对操作记录是否已按同 token 收口（兜底
            # 终态持久化全部重试耗尽导致 build_tasks 滞留 building 的情况）。
            reconciled = self._reconcile_terminal_from_operation(
                instance_id,
                build_token=expected_token,
                previous_status=prev,
            )
            if reconciled is not None:
                return reconciled
            updated = self._gate.update_build_task(
                instance_id,
                build_token=expected_token,
                status="cancelling",
                cancel_requested_at=time.time(),
            )
            if not updated:
                current_row = self._gate.get_build_task(instance_id)
                result = self._persisted_cancel_result(
                    current_row,
                    instance_id=instance_id,
                    build_token=expected_token,
                    previous_status=prev,
                )
                if result is not None:
                    return result
            verdict = self._signal_persisted_worker(row)
            worker_unverified = verdict is not None and not verdict.safe_to_release
            if worker_unverified and not _pid_alive(int(row["owner_pid"])):
                # M32：worker 身份/终止未核实，保留槽位与任务证据，不提前报成功。
                updated_unverified = self._gate.update_build_task(
                    instance_id,
                    build_token=expected_token,
                    status="cancel_failed",
                )
                if not updated_unverified:
                    current_row = self._gate.get_build_task(instance_id)
                    result = self._persisted_cancel_result(
                        current_row,
                        instance_id=instance_id,
                        build_token=expected_token,
                        previous_status=prev,
                    )
                    if result is not None:
                        return result
                self.registry.add_event(
                    instance_id,
                    "build_cancel",
                    f"取消失败：worker 进程未核实或终止失败（{verdict.status if verdict else '?'}），保留槽位",
                )
                return CancelResult(
                    instance_id=instance_id,
                    outcome="cancel_failed",
                    previous_status=prev,
                    message=f"worker 进程未核实或终止失败（{verdict.reason if verdict else '未知'}），保留槽位",
                )
            if (verdict is None or verdict.safe_to_release) and not _pid_alive(
                int(row["owner_pid"])
            ):
                # BUG-1707：必须检查同 token 条件更新是否真正生效，否则说明任务已被
                # 新一代构建替换或已终态，绝不得覆写新一代的 lastOperation/last_error/builds。
                updated_dead = self._gate.update_build_task(
                    instance_id,
                    build_token=expected_token,
                    status="cancelled",
                    clear_worker=True,
                )
                if not updated_dead:
                    current_row = self._gate.get_build_task(instance_id)
                    result = self._persisted_cancel_result(
                        current_row,
                        instance_id=instance_id,
                        build_token=expected_token,
                        previous_status=prev,
                    )
                    if result is not None:
                        return result
                self._update_instance_cancelled(
                    instance_id,
                    "owner 已退出，任务已回收",
                    build_token=expected_token,
                )
                return CancelResult(
                    instance_id=instance_id,
                    outcome="cancelled",
                    previous_status=prev,
                    message="owner 已退出，已回收任务",
                )
            # 等待 owner 收尾（轮询 DB），全程绑定原 build token。
            return self._wait_persisted_cancel(
                instance_id,
                build_token=expected_token,
                previous_status=prev,
                wait_timeout=wait_timeout,
            )

        requested_token = task.build_token
        row = self._gate.get_build_task(instance_id)
        if row is not None:
            result = self._persisted_cancel_result(
                row, instance_id=instance_id, build_token=requested_token, previous_status=prev,
            )
            if result is not None:
                return result
        # 本进程的进程树按实例登记，在发出取消请求前确认仍是原任务。
        with self._guard:
            if self._tasks.get(instance_id) is task and task.status == "cancelling":
                hub.request_cancel(instance_id, expected_token=task.build_token)
        if row is not None:
            self._signal_persisted_worker(row)

        if finish_ev is not None:
            finish_ev.wait(timeout=wait_timeout)

        with self._guard:
            # 始终读取本次请求绑定的任务对象，实例可能已进入新一代。
            status_now = task.status

        if status_now == "cancelled":
            return CancelResult(
                instance_id=instance_id,
                outcome="cancelled",
                previous_status=prev,
                message="构建已取消",
            )
        if status_now in ("success", "failed"):
            return CancelResult(
                instance_id=instance_id,
                outcome="already_done",
                previous_status=status_now,
                message=f"构建在取消前已结束为 {status_now}",
            )
        # 超时也要用同代条件更新，不得把新任务或已提交的结果改成失败。
        with self._guard:
            updated = self._gate.update_build_task(
                instance_id, build_token=requested_token, status="cancel_failed",
            )
            if not updated:
                result = self._persisted_cancel_result(
                    self._gate.get_build_task(instance_id),
                    instance_id=instance_id, build_token=requested_token, previous_status=prev,
                )
                if result is not None:
                    return result
            elif task.status == "cancelling":
                task.status = "cancel_failed"
                task.finished_at = time.time()
                task.error = "取消超时，进程可能仍在运行"
        if updated:
            self.registry.add_event(instance_id, "build_cancel", "取消失败：等待构建退出超时")
            self._settle_operation_record(task, "failed", error="构建取消失败（超时）")
        return CancelResult(
            instance_id=instance_id,
            outcome="cancel_failed",
            previous_status=prev,
            message="取消超时",
        )

    def cancel_build(
        self,
        instance_id: str,
        *,
        wait_timeout: float = _DEFAULT_CANCEL_WAIT,
    ) -> CancelResult:
        """``cancel`` 的别名（WBS 039.04 命名）。"""
        return self.cancel(instance_id, wait_timeout=wait_timeout)

    def in_flight(self) -> int:
        with self._guard:
            return sum(1 for t in self._tasks.values() if t.status in ("building", "cancelling"))

    def global_in_flight(self) -> int:
        return self._gate.active_slots()

    def pending(self) -> list[str]:
        with self._guard:
            return [iid for iid, t in self._tasks.items() if t.status == "queued"]

    def current_build_token(self, instance_id: str) -> str | None:
        """本地任务收尾后以共享任务行识别其他进程启动的新代次。"""
        with self._guard:
            task = self._tasks.get(instance_id)
            if task and task.status in ("queued", "building", "cancelling"):
                return task.build_token
        row = self._gate.get_build_task(instance_id)
        if row:
            return str(row["build_token"])
        return task.build_token if task else None

    # ---- 内部 ---------------------------------------------------------------

    def _cancel_pending(
        self,
        task: BuildTask,
        instance_id: str,
        *,
        gate: CrossProcessBuildGate | None = None,
    ) -> bool:
        """内存或跨进程持久化是否已请求/完成取消（BUG-278）。

        调用方须已持有 ``self._guard``（或可接受短暂读竞态）；会把 DB 取消态
        回写到内存 ``task``，避免后续仍按 queued/building 收尾。
        """
        if task.status in ("cancelled", "cancelling"):
            return True
        g = gate or self._gate
        if not g.is_cancel_requested(instance_id, build_token=task.build_token):
            return False
        row = g.get_build_task(instance_id)
        status = (row or {}).get("status")
        if status == "cancelling":
            task.status = "cancelling"
            task.cancel_requested_at = (row or {}).get("cancel_requested_at") or time.time()
        else:
            task.status = "cancelled"
            task.cancel_requested_at = (row or {}).get("cancel_requested_at") or time.time()
            task.finished_at = task.finished_at or time.time()
        return True

    def _register_task_locked(self, instance_id: str) -> BuildTask:
        """已持有 ``_guard`` 时登记新代次；同实例仍有活动任务时拒绝覆盖。"""
        task = BuildTask(instance_id=instance_id, queued_at=time.time())
        active_token = self._active_instances.get(instance_id)
        if active_token:
            raise LifecycleError(
                f"实例 {instance_id} 已有进行中的构建任务（{active_token[:8]}），"
                "拒绝并发覆盖当前代次",
                code="build_in_progress",
                instance_id=instance_id,
            )
        self._tasks[instance_id] = task
        self._active_instances[instance_id] = task.build_token
        return task

    def _register_task(self, instance_id: str) -> BuildTask:
        """按实例原子登记新代次；同实例仍有活动/未释放任务时拒绝覆盖。"""
        with self._guard:
            return self._register_task_locked(instance_id)

    def _persist_task(
        self,
        task: BuildTask,
        *,
        status: str,
        cancel_requested_at: float | None = None,
        replace_generation: bool = False,
        reject_active_other: bool = False,
        gate: CrossProcessBuildGate | None = None,
    ) -> bool | None:
        try:
            return (gate or self._gate).upsert_build_task(
                instance_id=task.instance_id,
                build_token=task.build_token,
                status=status,
                owner_pid=os.getpid(),
                owner_identity=owner_process_identity(),
                cancel_requested_at=cancel_requested_at
                if cancel_requested_at is not None
                else task.cancel_requested_at,
                replace_generation=replace_generation,
                reject_active_other=reject_active_other,
            )
        except Exception:  # noqa: BLE001
            log.exception("持久化 build_task 失败")
            return None

    def _finish_task_local(
        self,
        task: BuildTask,
        status: str,
        *,
        gate: CrossProcessBuildGate | None = None,
    ) -> None:
        task.status = status
        task.finished_at = time.time()
        self._persist_task(task, status=status, gate=gate)

    def _update_instance_cancelled(
        self,
        instance_id: str,
        message: str,
        *,
        build_token: str,
        gate: CrossProcessBuildGate | None = None,
    ) -> None:
        """取消和失败共用同代 CAS 与重试，内层托管自行收尾其数字 buildId。"""
        self._settle_operation_record(
            BuildTask(instance_id=instance_id, build_token=build_token),
            "cancelled", error=message, gate=gate,
        )

    def _signal_persisted_worker(self, row: dict[str, Any]) -> ProcessKillVerdict | None:
        """向持久化登记的 worker 发信号；无 worker 返回 None。仅在身份/启动标识/组核实后发信号。"""
        worker_pid = row.get("worker_pid")
        if worker_pid is None:
            return None
        instance_id = row.get("instance_id")
        if instance_id:
            current = self._gate.get_build_task(str(instance_id))
            if current is not None and str(current.get("build_token") or "") != str(
                row.get("build_token") or ""
            ):
                return ProcessKillVerdict("unverified", reason="任务代次已变更，拒绝终止")
        return kill_pid_tree_verified(
            int(worker_pid),
            expected_pgid=int(row["worker_pgid"])
            if row.get("worker_pgid") is not None
            else None,
            expected_identity=str(row.get("worker_identity") or ""),
            expected_start_identity=str(row.get("worker_start_identity") or ""),
        )
    @staticmethod
    def _persisted_cancel_result(
        row: dict[str, Any] | None,
        *,
        instance_id: str,
        build_token: str,
        previous_status: str | None,
    ) -> CancelResult | None:
        """把持久化任务行映射为取消结果；token 不一致时绝不改写新任务。"""
        if row is None:
            return CancelResult(
                instance_id=instance_id,
                outcome="cancelled",
                previous_status=previous_status,
                message="任务已清理",
            )
        row_token = str(row.get("build_token") or "")
        if row_token != build_token:
            return CancelResult(
                instance_id=instance_id,
                outcome="already_done",
                previous_status=previous_status,
                message="原构建任务已结束并被新一代任务替换",
            )
        status_now = str(row.get("status") or "")
        if status_now == "cancelled":
            return CancelResult(
                instance_id=instance_id,
                outcome="cancelled",
                previous_status=previous_status,
                message="构建已取消",
            )
        if status_now in ("success", "failed"):
            return CancelResult(
                instance_id=instance_id,
                outcome="already_done",
                previous_status=status_now,
                message=f"构建已结束为 {status_now}",
            )
        if status_now == "cancel_failed":
            return CancelResult(
                instance_id=instance_id,
                outcome="cancel_failed",
                previous_status=previous_status,
                message="取消失败",
            )
        return None

    def _wait_persisted_cancel(
        self,
        instance_id: str,
        *,
        build_token: str,
        previous_status: str | None,
        wait_timeout: float,
    ) -> CancelResult:
        def _map(row: dict[str, Any] | None) -> CancelResult | None:
            return self._persisted_cancel_result(
                row,
                instance_id=instance_id,
                build_token=build_token,
                previous_status=previous_status,
            )

        deadline = time.monotonic() + wait_timeout
        while time.monotonic() < deadline:
            result = _map(self._gate.get_build_task(instance_id))
            if result is not None:
                return result
            reconciled = self._reconcile_terminal_from_operation(
                instance_id,
                build_token=build_token,
                previous_status=previous_status,
            )
            if reconciled is not None:
                return reconciled
            time.sleep(0.1)
        # 超时前最后复核一次实际终态/代次，避免末次轮询与截止时间之间已失败
        # 的任务被误写为 cancel_failed（BUG-1697）。
        result = _map(self._gate.get_build_task(instance_id))
        if result is not None:
            return result
        reconciled = self._reconcile_terminal_from_operation(
            instance_id,
            build_token=build_token,
            previous_status=previous_status,
        )
        if reconciled is not None:
            return reconciled
        updated = self._gate.update_build_task(
            instance_id,
            build_token=build_token,
            status="cancel_failed",
        )
        if not updated:
            result = _map(self._gate.get_build_task(instance_id))
            if result is not None:
                return result
        return CancelResult(
            instance_id=instance_id,
            outcome="cancel_failed",
            previous_status=previous_status,
            message="跨进程取消等待超时",
        )

    def _terminal_sidecar_path(self, instance_id: str) -> Path:
        safe_id = "".join(
            ch if (ch.isalnum() or ch in ("-", "_", ".")) else "_"
            for ch in str(instance_id)
        )
        return self._gate.db_path.parent / f".build-terminal-{safe_id}.json"

    def _write_terminal_sidecar(self, task: BuildTask, status: str) -> None:
        """独立于 SQLite 锁保存队列代次终态，供内层托管接管后耗尽重试时跨进程自愈（BUG-1719）。"""
        path = self._terminal_sidecar_path(task.instance_id)
        payload = {
            "instance_id": task.instance_id,
            "build_token": task.build_token,
            "status": status,
            "finished_at": time.time(),
        }
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            log.warning("写入实例 %s 队列终态侧写账本失败（忽略）", task.instance_id)

    def _read_terminal_sidecar(
        self, instance_id: str, *, build_token: str
    ) -> str | None:
        path = self._terminal_sidecar_path(instance_id)
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("instance_id") != instance_id or data.get("build_token") != build_token:
            return None
        status_val = str(data.get("status") or "")
        if status_val in ("failed", "success", "cancelled"):
            return status_val
        return None

    def _clear_terminal_sidecar(
        self, instance_id: str, *, build_token: str | None = None
    ) -> None:
        path = self._terminal_sidecar_path(instance_id)
        if not path.is_file():
            return
        if build_token is not None:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                data = None
            if isinstance(data, dict) and str(data.get("build_token") or "") != build_token:
                return
        with contextlib.suppress(OSError):
            path.unlink()

    def _reconcile_terminal_from_operation(
        self,
        instance_id: str,
        *,
        build_token: str,
        previous_status: str | None,
    ) -> CancelResult | None:
        """若构建槽已释放且同 token 终态已确证，核实任务行更新后再收敛（BUG-1698/1708/1709/1719）。"""
        # BUG-1708：构建槽仍被持有说明 owner 尚在 run() 内收尾（可能随即进入取消路径），
        # 绝不提前按预写操作记录截胡收敛。
        try:
            if self._gate.has_active_slot(instance_id):
                return None
        except Exception:  # noqa: BLE001
            return None
        # BUG-1719：优先读取独立于 SQLite 锁且不受内层托管覆写影响的同 token 终态侧写账本。
        mapped: str | None = self._read_terminal_sidecar(
            instance_id, build_token=build_token
        )
        from_sidecar = mapped is not None
        if mapped is None:
            try:
                row = self.registry.get_instance(instance_id)
                raw = row.get("last_operation_json") if row else None
                if not raw:
                    return None
                op = json.loads(raw) if isinstance(raw, str) else raw
            except Exception:  # noqa: BLE001
                return None
            if not isinstance(op, dict):
                return None
            if (
                op.get("source") != "build_queue"
                or op.get("buildId") != build_token
                or not op.get("finishedAt")
            ):
                return None
            op_status = str(op.get("status") or "")
            status_map = {
                "failed": "failed",
                "succeeded": "success",
                "cancelled": "cancelled",
            }
            mapped = status_map.get(op_status)
            if mapped is None:
                return None
        # BUG-1708：必须检查条件更新是否被状态机接受（例如 cancelling -> success 会被拒），
        # 未生效时必须按最新任务行状态复核，绝不伪报 already_done/success。
        updated = False
        try:
            updated = self._gate.update_build_task(
                instance_id,
                build_token=build_token,
                status=mapped,
            )
        except Exception:  # noqa: BLE001
            updated = False
        if not updated:
            latest_row = self._gate.get_build_task(instance_id)
            return self._persisted_cancel_result(
                latest_row,
                instance_id=instance_id,
                build_token=build_token,
                previous_status=previous_status,
            )
        if from_sidecar:
            self._clear_terminal_sidecar(instance_id, build_token=build_token)
        if mapped == "cancelled":
            return CancelResult(
                instance_id=instance_id,
                outcome="cancelled",
                previous_status=previous_status,
                message="构建已取消",
            )
        return CancelResult(
            instance_id=instance_id,
            outcome="already_done",
            previous_status=mapped,
            message=f"构建已结束为 {mapped}",
        )

    def _persist_terminal_with_retry(
        self,
        task: BuildTask,
        target_status: str,
        *,
        max_attempts: int = 5,
        gate: CrossProcessBuildGate | None = None,
    ) -> bool:
        """统一终态持久化有界重试（failed / cancelled / success，BUG-1691/1698/1709/1719）。"""
        g = gate or self._gate
        for attempt in range(max_attempts):
            persisted = self._persist_task(task, status=target_status, gate=g)
            if persisted is True:
                self._clear_terminal_sidecar(
                    task.instance_id, build_token=task.build_token
                )
                return True
            if target_status == "success" and persisted is False:
                # 明确返回 False 表示跨进程取消已推进状态机，立即交由取消路径处理。
                return False
            log.warning(
                "实例 %s %s 终态落盘未生效（返回 %r，第 %d 次），按 build token 复核任务行",
                task.instance_id,
                target_status,
                persisted,
                attempt + 1,
            )
            read_failed = False
            try:
                row = g.get_build_task(task.instance_id)
            except Exception:  # noqa: BLE001
                log.exception("实例 %s 复核构建任务行失败", task.instance_id)
                row = None
                read_failed = True
            # BUG-1709：SQLite 瞬态锁可能导致写与紧接读取同时失败，读取异常时须继续
            # 退避重试而非误判“任务行不存在”提前中止。
            if read_failed:
                if attempt + 1 < max_attempts:
                    time.sleep(min(0.05 * (attempt + 1), 0.2))
                    continue
                break
            if row is None:
                return False
            if str(row.get("build_token") or "") != task.build_token:
                return False
            status_now = str(row.get("status") or "")
            if status_now == target_status:
                self._clear_terminal_sidecar(
                    task.instance_id, build_token=task.build_token
                )
                return True
            if target_status == "failed" and status_now in ("cancelled", "cancel_failed"):
                with self._guard:
                    task.status = "cancelled"
                return False
            if target_status == "success" and status_now in (
                "cancelling",
                "cancelled",
                "cancel_failed",
            ):
                return False
            if status_now not in ("queued", "building", "cancelling"):
                return False
            if attempt + 1 < max_attempts:
                time.sleep(min(0.05 * (attempt + 1), 0.2))
        log.error(
            "实例 %s %s 终态持久化多次重试仍未生效（build_token=%s）",
            task.instance_id,
            target_status,
            task.build_token,
        )
        # BUG-1719：SQLite 重试耗尽时落盘独立同代终态侧写账本，确保即便内层托管已
        # 接管 lastOperation，槽位释放后的跨进程 cancel 仍可按同 token 精准收敛。
        if target_status in ("failed", "cancelled"):
            self._write_terminal_sidecar(task, target_status)
        return False

    def _persist_failed_terminal(
        self, task: BuildTask, *, gate: CrossProcessBuildGate | None = None
    ) -> bool:
        """落盘失败终态；与跨进程取消竞态或瞬态写失败时按原 token 复核协调。"""
        return self._persist_terminal_with_retry(task, "failed", gate=gate)

    def _mark_queued(
        self, instance_id: str, task: BuildTask, *, gate: CrossProcessBuildGate | None = None
    ) -> None:
        with self._guard:
            if task.status == "cancelled":
                return
            task.status = "queued"
            # 本地取消与写入排队记录串行，避免 cancelled 被晚到的 queued 覆盖。
            if self._persist_task(task, status="queued", gate=gate) is False:
                return
            try:
                self.registry.update_last_operation(
                    instance_id,
                    _operation_record(task, status="queued"),
                )
                self.registry.add_event(instance_id, "build_queue", "构建排队等待槽位")
            except Exception:  # noqa: BLE001
                log.exception("标记 queued 失败")

    def _owned_in_flight_operation_with_raw(
        self, task: BuildTask
    ) -> tuple[str | None, dict[str, Any]] | None:
        """读取仍由本构建任务（build token）持有的在途 lastOperation 及原始 JSON。

        轮询/状态页在操作进行中可能读到本队列写入的 queued/building 记录；只有
        buildId 与本任务 token 一致且尚未收尾时，本队列才允许推进或收尾它。
        内层托管流程（host_static / host_container）会写入自己的操作记录
        （buildId 为数字），不得覆盖。
        """
        try:
            row = self.registry.get_instance(task.instance_id)
            raw = row.get("last_operation_json") if row else None
            if not raw:
                return None
            current = json.loads(raw) if isinstance(raw, str) else raw
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(current, dict):
            return None
        if (
            current.get("source") != "build_queue"
            or current.get("buildId") != task.build_token
        ):
            return None
        if current.get("finishedAt") or current.get("status") not in (
            "queued",
            "building",
            "running",
        ):
            return None
        return (raw if isinstance(raw, str) else None, current)

    def _update_owned_operation(
        self,
        instance_id: str,
        expected_raw: str | None,
        record: dict[str, Any],
        *,
        last_error: str | None = None,
        update_last_error: bool = False,
    ) -> bool:
        return self.registry.cas_update_last_operation(
            instance_id, expected_raw, record,
            last_error=last_error, update_last_error=update_last_error,
        )

    def _mark_operation_building(self, task: BuildTask) -> None:
        """获槽进入构建时写入或推进本任务的同 token ``building`` 操作记录（BUG-1675/1709）。

        无论是否经历排队，所有经 ``BuildQueue.run`` 获槽执行的构建都持有带
        ``buildId=task.build_token`` 的操作记录，确保进入内层托管前失败或任务表
        终态持久化耗尽时仍可按同 token 精确收口与跨进程自愈。
        """
        try:
            found = self._owned_in_flight_operation_with_raw(task)
            if found is not None:
                raw, current = found
                if current.get("status") != "queued":
                    return
                self._update_owned_operation(
                    task.instance_id, raw, _operation_record(task, status="building")
                )
                return
            self.registry.update_last_operation(
                task.instance_id, _operation_record(task, status="building")
            )
        except Exception:  # noqa: BLE001
            log.exception("同步构建 building 操作记录失败")

    def _settle_operation_record(
        self,
        task: BuildTask,
        status: str,
        *,
        error: str | None = None,
        gate: CrossProcessBuildGate | None = None,
    ) -> None:
        """构建出队后异常/成功收尾时同步收口本队列写入的在途操作记录（BUG-1718 有界重试）。"""
        max_attempts = 5
        err_text = error[:500] if error else None
        sync_error = bool(err_text and status in ("failed", "cancelled"))
        for attempt in range(max_attempts):
            try:
                if status == "cancelled":
                    task_row = (gate or self._gate).get_build_task(task.instance_id)
                    if not task_row or task_row["build_token"] != task.build_token:
                        return
                row = self.registry.get_instance(task.instance_id)
                raw = row.get("last_operation_json") if row else None
                if not raw:
                    return
                current = json.loads(raw) if isinstance(raw, str) else raw
                if not isinstance(current, dict):
                    return
                if (
                    current.get("source") != "build_queue"
                    or current.get("buildId") != task.build_token
                ):
                    return
                if current.get("finishedAt") or current.get("status") not in (
                    "queued",
                    "building",
                    "running",
                ):
                    return
                record = dict(current)
                record["status"] = status
                record.pop("pid", None)
                record["finishedAt"] = now_iso()
                if err_text:
                    record["error"] = err_text
                if self._update_owned_operation(
                    task.instance_id,
                    raw if isinstance(raw, str) else None,
                    record,
                    last_error=err_text,
                    update_last_error=sync_error,
                ):
                    return
                # CAS 返回 False 说明期间发生并发写，下一轮重读校验是否仍由本 token 持有
            except Exception:  # noqa: BLE001 — 瞬态 SQLite 锁失败退避重试，避免丢失真实终态/错误
                if attempt + 1 >= max_attempts:
                    log.exception("同步构建终态操作记录失败（已重试 %d 次）", max_attempts)
                    return
                log.warning(
                    "实例 %s 同步构建终态操作记录遇到瞬态异常（第 %d 次），准备重试",
                    task.instance_id,
                    attempt + 1,
                )
            if attempt + 1 < max_attempts:
                time.sleep(min(0.05 * (attempt + 1), 0.2))

    def _mark_timeout(
        self,
        instance_id: str,
        task: BuildTask,
        timeout: float | None,
        *,
        gate: CrossProcessBuildGate | None = None,
    ) -> None:
        task.status = "failed"
        task.error = f"构建排队超时（{timeout}s）"
        task.finished_at = time.time()
        self._persist_task(task, status="failed", gate=gate)
        try:
            # 任务行写入后可能已有新一代接管，只收尾本任务的 queued 记录。
            self._settle_operation_record(task, "failed", error=task.error, gate=gate)
            self.registry.add_event(instance_id, "build_queue", task.error)
        except Exception:  # noqa: BLE001
            log.exception("记录排队超时事件失败")


# ---- 闸门单例 ---------------------------------------------------------------


def _shared_gate(registry: Registry, concurrency: int) -> CrossProcessBuildGate:
    db_path = str(_gate_db_path(registry).resolve())
    key = (db_path, concurrency)
    with _gates_guard:
        # BUG-361：同 db_path 不同 concurrency 的旧 gate 永不淘汰 → SQLite 连接泄漏。
        stale_keys = [k for k in _gates if k[0] == db_path and k != key]
        for sk in stale_keys:
            old = _gates.pop(sk, None)
            if old is not None:
                try:
                    # M29：仍有在途使用者时仅标记退役，等其释放后再关闭连接。
                    old._retire()  # noqa: SLF001
                except Exception:  # noqa: BLE001
                    pass
        gate = _gates.get(key)
        if gate is None or gate._closed:  # noqa: SLF001
            gate = CrossProcessBuildGate(_gate_db_path(registry), concurrency)
            _gates[key] = gate
        return gate


__all__ = [
    "BuildTask",
    "BuildQueue",
    "CancelResult",
    "CrossProcessBuildGate",
    "get_build_queue",
    "_reset_global_queue",
]
