"""Registry 数据访问对象。

封装七张表的增删改查，以及对 ``InstanceManifest`` 的同步。
所有写操作都在事务中执行。
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from collections.abc import Collection
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from local_webpage_access.errors import RegistryError
from local_webpage_access.logging import current_op_source, get_logger, now_iso
from local_webpage_access.models import InstanceManifest
from local_webpage_access.registry.connection import (
    CURRENT_SCHEMA_VERSION,
    LEGACY_SCHEMA_VERSION,
    VISIBILITY_SCHEMA_VERSION,
    init_db,
    locked_connection,
    release_connection_lock,
    transaction,
)

_SAVEPOINT_COUNTER = 0
_SAVEPOINT_GUARD = threading.Lock()
log = get_logger("registry.dao")


def _canonical_json(payload: Any) -> str:
    """规范化 JSON（与 agent.contracts.canonical_json 同规则；registry 不反向依赖 agent 包）。"""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


#: 操作终态（与 agent.contracts.OperationStatus 同步；registry 不反向依赖 agent 包）。
#: needs_input 是终态：继续须新计划/新 operation，只能再被取消。
TERMINAL_OPERATION_STATUSES: tuple[str, ...] = (
    "succeeded",
    "failed",
    "cancelled",
    "cancel_failed",
    "needs_input",
    "interrupted",
)

# BUG-473：instance 子表（列 instance_id 引用 instances.id）。
# delete_instance 显式清理这些表，不再依赖外键级联；find/purge_orphan_rows
# 也按此清单扫描存量孤儿。
_CHILD_TABLES: tuple[str, ...] = (
    "containers",
    "static_sites",
    "ports",
    "events",
    "builds",
    "resources",
)


class Registry:
    """SQLite registry 的高层访问接口。

    用法::

        reg = Registry(db_path)
        reg.open()
        try:
            reg.upsert_instance(...)
        finally:
            reg.close()
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None

    # ---- 生命周期 ----------------------------------------------------------

    @staticmethod
    def _is_legacy_workspace_db(db_path: Path) -> bool:
        """工作区配置文件明确为旧模型（无 visibility 段）时不得自动升级库。

        ``<workspace>/registry/local-web.db`` 在配置文件缺失时同样按旧库处理，
        即使旧目录只剩 registry/ 也不能静默升到 v9；其他路径的独立 SQLite
        文件（独立 schema 迁移测试/工具库）保持原行为，可显式 ``migrate_schema``。
        """
        config_path = db_path.parent.parent / "local-web.yml"
        if not config_path.is_file():
            if not db_path.is_file():
                return False
            if db_path.name != "local-web.db" or db_path.parent.name != "registry":
                return False
            try:
                conn = sqlite3.connect(
                    f"{db_path.resolve().as_uri()}?mode=ro", uri=True
                )
                try:
                    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
                    version = int(row[0]) if row and row[0] is not None else 0
                finally:
                    conn.close()
            except sqlite3.Error:
                return True
            return version < CURRENT_SCHEMA_VERSION
        try:
            import yaml

            raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            return True
        if not isinstance(raw, dict) or raw.get("visibility") is None:
            return True
        # W09-C11：配置已声明 visibility，但既有库仍停在旧模型 schema（1~8），
        # 属于未完成迁移/人工冲突态；open() 不得擅自升到 v9 或切换 WAL。
        # 若库已是新模型（>= v9），则允许按最新 schema 正常迁移（如 v9→v10）。
        if not db_path.is_file():
            return False
        try:
            wal = db_path.with_name(db_path.name + "-wal")
            journal = db_path.with_name(db_path.name + "-journal")
            # 与 W09 分类一致：只要 WAL 或 journal 旁路非空（即使缺 -shm），就必须用
            # mode=ro 读取最新提交，避免 immutable 读到旧页漏判恢复/旧库状态；
            # 探测异常时保守取消 immutable。
            try:
                has_pending = (
                    wal.is_file() and wal.stat().st_size > 0
                ) or (
                    journal.is_file() and journal.stat().st_size > 0
                )
            except OSError:
                has_pending = True
            if has_pending:
                uri = f"{db_path.resolve().as_uri()}?mode=ro"
            else:
                uri = f"{db_path.resolve().as_uri()}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True, timeout=2.0)
            try:
                row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
                version = int(row[0]) if row and row[0] is not None else 0
            finally:
                conn.close()
        except (OSError, sqlite3.Error, TypeError, ValueError):
            # fail-closed：无法核实库版本时不得自动迁移/切换 WAL。
            return True
        return 1 <= version < VISIBILITY_SCHEMA_VERSION

    def open(self, *, migrate_schema: bool | None = None) -> Registry:
        """打开并升级到最新 schema；旧模型工作区默认只打开不升级也不启 WAL。"""
        if self._conn is None:
            if migrate_schema is None:
                migrate_schema = not self._is_legacy_workspace_db(self.db_path)
            if migrate_schema:
                self._conn = init_db(self.db_path)
            else:
                # 旧模型：保留基础 schema（≤ v8）且不启用 WAL；不静默升级到 v9。
                self._conn = init_db(
                    self.db_path, wal=False, target_version=LEGACY_SCHEMA_VERSION
                )
        return self

    def open_readonly(self, *, immutable: bool = False) -> Registry:
        """只读打开既有 registry，不创建文件、不迁移 schema（BUG-331）。

        ``immutable=True`` 时使用 SQLite ``immutable=1``，避免只读打开 WAL 库时
        物化 ``-wal``/``-shm`` 旁路文件（dry-run 零副作用，BUG-394）。
        """
        if self._conn is None:
            if not self.db_path.is_file():
                raise RegistryError(f"Registry 数据库不存在：{self.db_path}")
            q = "mode=ro"
            if immutable:
                q += "&immutable=1"
            uri = f"{self.db_path.resolve().as_uri()}?{q}"
            try:
                conn = sqlite3.connect(
                    uri,
                    uri=True,
                    check_same_thread=False,
                    isolation_level=None,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA busy_timeout=5000")
                self._conn = conn
            except (OSError, sqlite3.Error) as exc:
                raise RegistryError(f"只读打开 Registry 失败（{self.db_path}）：{exc}") from exc
        return self

    def close(self) -> None:
        """关闭连接。必须先拿到连接锁，避免并发查询时 SQLite C 层段错误。"""
        conn = self._conn
        if conn is None:
            return
        self._conn = None
        try:
            with locked_connection(conn):
                conn.close()
        except sqlite3.ProgrammingError:
            pass
        finally:
            release_connection_lock(conn)

    def __enter__(self) -> Registry:
        return self.open()

    def __exit__(self, *exc: object) -> None:
        self.close()

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RegistryError("Registry 未打开，请先调用 open() 或使用 with 语句")
        return self._conn

    @contextmanager
    def txn(self) -> Iterator[sqlite3.Connection]:
        """事务上下文；嵌套调用使用 SAVEPOINT，内层异常不会随外层提交。

        最外层使用 ``BEGIN IMMEDIATE``（写事务串行化）。内层调用仅回滚到
        自身保存点并释放，外层已写内容不受影响，内层写入也不会在异常被调用方
        捕获后泄漏进外层提交（M23）。
        """
        global _SAVEPOINT_COUNTER
        try:
            conn = self.conn
            with locked_connection(conn):
                if conn.in_transaction:
                    with _SAVEPOINT_GUARD:
                        _SAVEPOINT_COUNTER += 1
                        savepoint = f"lwa_sp_{_SAVEPOINT_COUNTER}"
                    conn.execute(f"SAVEPOINT {savepoint}")
                    try:
                        yield conn
                    except BaseException:
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute(f"ROLLBACK TO {savepoint}")
                        with contextlib.suppress(sqlite3.Error):
                            conn.execute(f"RELEASE {savepoint}")
                        raise
                    else:
                        conn.execute(f"RELEASE {savepoint}")
                else:
                    with transaction(conn) as tx:
                        yield tx
        except sqlite3.IntegrityError as exc:
            raise RegistryError(f"数据库完整性约束失败：{exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise RegistryError(f"数据库操作失败：{exc}") from exc

    def _fetchone(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> sqlite3.Row | None:
        """线程安全的单行查询（BUG-052）。"""
        with locked_connection(self.conn) as conn:
            return conn.execute(sql, params).fetchone()

    def _fetchall(self, sql: str, params: tuple[Any, ...] | list[Any] = ()) -> list[sqlite3.Row]:
        """线程安全的多行查询（BUG-052）。"""
        with locked_connection(self.conn) as conn:
            return conn.execute(sql, params).fetchall()

    # ---- 实例 ---------------------------------------------------------------

    def upsert_instance(self, row: dict[str, Any]) -> None:
        """插入或更新实例主表行。

        ``row`` 应包含 instances 表的所有列（id 必填）。
        """
        # 评审-组7：空 dict 会拼出 `INSERT INTO instances () VALUES ()` 非法 SQL
        if not row:
            raise RegistryError("upsert_instance 收到空行，拒绝生成非法 SQL")
        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        updates = ", ".join(f"{c}=excluded.{c}" for c in row if c != "id")
        sql = (
            f"INSERT INTO instances ({cols}) VALUES ({placeholders})"
            f"{' ON CONFLICT(id) DO UPDATE SET ' + updates if updates else ''}"
        )
        with self.txn() as tx:
            tx.execute(sql, tuple(row.values()))

    def upsert_from_manifest(
        self,
        manifest: InstanceManifest,
        *,
        app_path: str | None = None,
        source_zip_path: str | None = None,
    ) -> None:
        """把 :class:`InstanceManifest` 同步到 registry（WBS-05.16）。"""
        data = manifest.to_dict()
        row: dict[str, Any] = {
            "id": data["id"],
            "name": data["name"],
            "version": data["version"],
            "kind": data["kind"],
            "runtime": data["runtime"],
            "serving_mode": data["servingMode"],
            "resource_profile": data["resourceProfile"],
            "stack_json": json.dumps(data.get("stack", []), ensure_ascii=False),
            "has_database": 1 if data.get("hasDatabase") else 0,
            "database_type": data.get("database", {}).get("type") if data.get("database") else None,
            "database_json": (
                json.dumps(data["database"], ensure_ascii=False) if data.get("database") else None
            ),
            "desired_state": data["desiredState"],
            "status": data["status"],
            "app_path": app_path or data.get("appPath"),
            "source_zip_path": source_zip_path or data.get("sourceZipPath"),
            "created_at": data["createdAt"],
            "updated_at": data["updatedAt"],
            "last_started_at": data.get("lastStartedAt"),
            "last_health_check_at": data.get("lastHealthCheckAt"),
            "last_error": data.get("lastError"),
            # S2-02 / D4：操作态与 manifest 同步（权威读取走 registry 列）
            "last_operation_json": (
                json.dumps(data["lastOperation"], ensure_ascii=False)
                if data.get("lastOperation")
                else None
            ),
        }
        # BUG-333：主表、当前 runtime 子表及另一侧清理必须同一事务提交。
        with self.txn() as tx:
            self._upsert_mapping(tx, "instances", row, "id")
            if data.get("container"):
                container = self._container_row(data["id"], data["container"])
                self._upsert_mapping(tx, "containers", container, "instance_id")
                tx.execute("DELETE FROM static_sites WHERE instance_id = ?", (data["id"],))
            elif data.get("static"):
                static = self._static_row(data["id"], data["static"])
                self._upsert_mapping(tx, "static_sites", static, "instance_id")
                tx.execute("DELETE FROM containers WHERE instance_id = ?", (data["id"],))

    @staticmethod
    def _upsert_mapping(tx: sqlite3.Connection, table: str, row: dict[str, Any], key: str) -> None:
        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        updates = ", ".join(f"{c}=excluded.{c}" for c in row if c != key)
        tx.execute(
            f"INSERT INTO {table} ({cols}) VALUES ({placeholders}) "
            f"ON CONFLICT({key}) DO UPDATE SET {updates}",
            tuple(row.values()),
        )

    def get_instance(self, instance_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM instances WHERE id = ?", (instance_id,))
        return dict(row) if row else None

    def list_instances(self) -> list[dict[str, Any]]:
        rows = self._fetchall("SELECT * FROM instances ORDER BY created_at ASC")
        return [dict(r) for r in rows]

    def instance_exists(self, instance_id: str) -> bool:
        row = self._fetchone("SELECT 1 FROM instances WHERE id = ?", (instance_id,))
        return row is not None

    def get_revision(self, instance_id: str) -> int | None:
        """读取实例 revision；实例不存在返回 None。缺列时按 1。"""
        row = self.get_instance(instance_id)
        if row is None:
            return None
        raw = row.get("revision")
        return 1 if raw is None else int(raw)

    def cas_increment_revision(self, instance_id: str, expected: int) -> int:
        """锁内 CAS：仅当当前 revision 等于 ``expected`` 时 +1。

        冲突抛 ``RegistryError(code="revision_conflict")``；实例不存在抛
        ``code="not_found"``。观测刷新不得调用本方法。
        """
        with self.txn() as tx:
            cur = tx.execute(
                "UPDATE instances SET revision = revision + 1, updated_at = ? "
                "WHERE id = ? AND revision = ?",
                (now_iso(), instance_id, expected),
            )
            if cur.rowcount == 1:
                row = tx.execute(
                    "SELECT revision FROM instances WHERE id = ?", (instance_id,)
                ).fetchone()
                assert row is not None
                return int(row["revision"])
            existing = tx.execute(
                "SELECT revision FROM instances WHERE id = ?", (instance_id,)
            ).fetchone()
        if existing is None:
            raise RegistryError(
                "实例不存在，无法更新 revision", code="not_found", instance_id=instance_id
            )
        raise RegistryError(
            "实例 revision 与期望不符",
            code="revision_conflict",
            instance_id=instance_id,
            expected=expected,
            actual=int(existing["revision"]),
        )

    def update_status(
        self,
        instance_id: str,
        status: str,
        *,
        last_error: str | None = None,
        desired_state: str | None = None,
        observed_state: str | None = None,
        observation_error: str | None = ...,  # type: ignore[assignment]
        observation_message: str | None = ...,  # type: ignore[assignment]
        last_trusted_state: str | None = None,
        last_observed_at: str | None = None,
        runtime_access: str | None = None,
        clear_observation_error: bool = False,
        clear_observation_message: bool = False,
        clear_last_error: bool = False,
    ) -> None:
        """更新实例状态（WBS-05.11；IMP-033 扩展观测字段）。

        ``observation_error`` 默认哨兵 ``...`` 表示不改该列；传 ``None`` 且
        ``clear_observation_error=True`` 时清空。
        ``last_error=None`` 同样表示不改该列（BUG-525）；要清空须
        ``clear_last_error=True``。
        """
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, now_iso()]
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error)
        elif clear_last_error:
            sets.append("last_error = ?")
            params.append(None)
        if desired_state is not None:
            sets.append("desired_state = ?")
            params.append(desired_state)
        if observed_state is not None:
            sets.append("observed_state = ?")
            params.append(observed_state)
        if observation_error is not ...:
            sets.append("observation_error = ?")
            params.append(observation_error)
        elif clear_observation_error:
            sets.append("observation_error = ?")
            params.append(None)
        obs_msg_param_index: int | None = None
        if observation_message is not ...:
            sets.append("observation_message = ?")
            obs_msg_param_index = len(params)
            params.append(observation_message)
        elif clear_observation_message:
            sets.append("observation_message = ?")
            obs_msg_param_index = len(params)
            params.append(None)
        if last_trusted_state is not None:
            sets.append("last_trusted_state = ?")
            params.append(last_trusted_state)
        if last_observed_at is not None:
            sets.append("last_observed_at = ?")
            params.append(last_observed_at)
        if runtime_access is not None:
            sets.append("runtime_access = ?")
            params.append(runtime_access)
        params.append(instance_id)
        with self.txn() as tx:
            if obs_msg_param_index is not None and not self._instance_has_column(
                tx, "observation_message"
            ):
                # 旧模型工作区固定在 v8（或冲突态停在 v9）不自动升级，缺少
                # v10 观测说明列；忽略该列写入，其余观测/操作字段照常更新。
                sets.remove("observation_message = ?")
                del params[obs_msg_param_index]
            tx.execute(f"UPDATE instances SET {', '.join(sets)} WHERE id = ?", tuple(params))

    @staticmethod
    def _instance_has_column(conn: sqlite3.Connection, column: str) -> bool:
        """当前库 instances 表是否已有某列（兼容不自动升级的旧模型库）。"""
        try:
            rows = conn.execute("PRAGMA table_info(instances)").fetchall()
        except sqlite3.Error:
            return False
        return any(str(row[1]) == column for row in rows)

    def cas_update_status(
        self,
        instance_id: str,
        *,
        expected_status: str,
        status: str,
        last_error: str | None = None,
    ) -> bool:
        """按当前 status 条件迁移（M21/W11）：仅当仍为 expected_status 时写入。"""
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [status, now_iso()]
        if last_error is not None:
            sets.append("last_error = ?")
            params.append(last_error)
        params.extend([instance_id, expected_status])
        with self.txn() as tx:
            cur = tx.execute(
                f"UPDATE instances SET {', '.join(sets)} WHERE id = ? AND status = ?",
                tuple(params),
            )
            return cur.rowcount > 0

    def touch_instance(self, instance_id: str) -> None:
        """仅更新 updated_at。"""
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET updated_at = ? WHERE id = ?",
                (now_iso(), instance_id),
            )

    def update_last_operation(
        self,
        instance_id: str,
        operation: dict[str, Any] | None,
    ) -> None:
        """写操作态 ``lastOperation``（S2-02 / D4）；不动实例 ``status``。

        ``operation`` 形状：``{kind, status, buildId, startedAt, finishedAt,
        error, source}``；传 None 清空。操作结果（排队超时、构建失败等）只写
        这里与 ``last_error``，实例状态由观测链回写。
        """
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET last_operation_json = ?, updated_at = ? WHERE id = ?",
                (
                    json.dumps(operation, ensure_ascii=False) if operation else None,
                    now_iso(),
                    instance_id,
                ),
            )

    def cas_update_last_operation(
        self,
        instance_id: str,
        expected_raw: str | None,
        operation: dict[str, Any] | None,
        *,
        last_error: str | None = None,
        update_last_error: bool = False,
    ) -> bool:
        """条件更新 ``lastOperation``：仅当当前原始 JSON 与 ``expected_raw`` 一致时写入。

        供孤儿操作回收、构建队列取消/终态收口等并发写路径使用，避免读到旧记录后
        无条件覆盖刚完成的新结果；``update_last_error=True`` 时在同一条 SQL 内原子
        同步 ``last_error``，杜绝操作 CAS 与错误写入之间的代次竞态（BUG-1715）。
        返回是否实际更新。
        """
        payload = json.dumps(operation, ensure_ascii=False) if operation else None
        now = now_iso()
        with self.txn() as tx:
            if update_last_error:
                cur = tx.execute(
                    "UPDATE instances SET last_operation_json = ?, last_error = ?, updated_at = ? "
                    "WHERE id = ? AND last_operation_json IS ?",
                    (payload, last_error, now, instance_id, expected_raw),
                )
            else:
                cur = tx.execute(
                    "UPDATE instances SET last_operation_json = ?, updated_at = ? "
                    "WHERE id = ? AND last_operation_json IS ?",
                    (payload, now, instance_id, expected_raw),
                )
            return cur.rowcount == 1

    def update_last_error(self, instance_id: str, error: str | None) -> None:
        """仅更新 ``last_error``（S2-02：操作失败不改实例 status 时的错误落点）。"""
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET last_error = ?, updated_at = ? WHERE id = ?",
                (error, now_iso(), instance_id),
            )

    def update_observation_fields(
        self,
        instance_id: str,
        *,
        observation_error: str | None = ...,  # type: ignore[assignment]
        observation_message: str | None = ...,  # type: ignore[assignment]
        clear_observation_error: bool = False,
        clear_observation_message: bool = False,
    ) -> None:
        """M22：仅更新/清空观测错误与观测说明，不改 status/last_error/updated_at。

        健康检查等观测动作不得覆盖最近一次操作的 ``last_error``，也不得刷新
        ``updated_at``（避免重置 stale-building 兜底计时器）。
        """
        sets: list[str] = []
        params: list[Any] = []
        if observation_error is not ...:
            sets.append("observation_error = ?")
            params.append(observation_error)
        elif clear_observation_error:
            sets.append("observation_error = ?")
            params.append(None)
        msg_index: int | None = None
        if observation_message is not ...:
            sets.append("observation_message = ?")
            msg_index = len(params)
            params.append(observation_message)
        elif clear_observation_message:
            sets.append("observation_message = ?")
            msg_index = len(params)
            params.append(None)
        if not sets:
            return
        params.append(instance_id)
        with self.txn() as tx:
            if msg_index is not None and not self._instance_has_column(
                tx, "observation_message"
            ):
                sets.remove("observation_message = ?")
                del params[msg_index]
                if not sets:
                    return
            tx.execute(
                f"UPDATE instances SET {', '.join(sets)} WHERE id = ?", tuple(params)
            )

    def update_name(self, instance_id: str, name: str) -> None:
        """仅更新显示名（BUG-410：勿走 upsert_from_manifest，以免清空端口子表）。"""
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET name = ?, updated_at = ? WHERE id = ?",
                (name, now_iso(), instance_id),
            )

    def record_started(self, instance_id: str) -> None:
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET last_started_at = ?, updated_at = ? WHERE id = ?",
                (now_iso(), now_iso(), instance_id),
            )

    def record_health_check(self, instance_id: str) -> None:
        with self.txn() as tx:
            tx.execute(
                "UPDATE instances SET last_health_check_at = ?, updated_at = ? WHERE id = ?",
                (now_iso(), now_iso(), instance_id),
            )

    def set_last_error(self, instance_id: str, error: str | None) -> None:
        """仅写/清 ``last_error``，不改 ``status``（BUG-521）。

        健康检查只应记录探测结果，状态由 :func:`lifecycle.observe_status`
        基于进程态判定，避免健康抖动把实例状态打回旧值。
        """
        with self.txn() as tx:
            # 不刷新 updated_at：避免健康检查把 stale-building 兜底计时器重置。
            tx.execute(
                "UPDATE instances SET last_error = ? WHERE id = ?",
                (error, instance_id),
            )

    def delete_instance(self, instance_id: str) -> None:
        """删除实例（显式清理全部子表，WBS-05.10 / BUG-473）。

        不依赖外键 ``ON DELETE CASCADE``：级联只在执行删除的连接开了
        ``PRAGMA foreign_keys=ON`` 时生效，历史上子表行因连接绕过 ``connect()``
        而静默残留成孤儿（BUG-473）。此处同事务内逐表 DELETE 兜底，行为不再
        依赖 FK 开关。
        """
        from local_webpage_access.visibility_store import record_instance_delete_retraction

        with self.txn() as tx:
            # 撤回记录（保留资源/操作日志/撤销授权）与实例行删除同一事务提交。
            record_instance_delete_retraction(self, instance_id)
            for table in _CHILD_TABLES:
                tx.execute(f"DELETE FROM {table} WHERE instance_id = ?", (instance_id,))
            tx.execute("DELETE FROM instances WHERE id = ?", (instance_id,))

    # ---- 孤儿数据（BUG-473）-------------------------------------------------

    def find_orphan_rows(self) -> list[dict[str, Any]]:
        """扫描子表，返回引用了不存在 ``instances.id`` 的孤儿行（BUG-473）。

        孤儿 = 子表行的 ``instance_id`` 不在 ``instances`` 主表中（多为历史版本
        删除未级联残留，或备份/迁移拷入的脏数据）。返回
        ``[{"table": <表名>, "instance_id": <孤儿 id>}, ...]``。
        """
        orphans: list[dict[str, Any]] = []
        for table in _CHILD_TABLES:
            rows = self._fetchall(
                f"SELECT instance_id AS iid FROM {table} "
                "WHERE instance_id IS NOT NULL "
                "AND instance_id NOT IN (SELECT id FROM instances)"
            )
            for row in rows:
                orphans.append({"table": table, "instance_id": row["iid"]})
        return orphans

    def purge_orphan_rows(self) -> int:
        """删除全部孤儿子表行（无对应主表行），返回删除条数（BUG-473）。

        单事务内逐表 DELETE，不依赖外键级联。**破坏性操作**，调用方须先取得
        用户确认（见 ``lwa registry repair``）。
        """
        total = 0
        with self.txn() as tx:
            for table in _CHILD_TABLES:
                cur = tx.execute(
                    f"DELETE FROM {table} "
                    "WHERE instance_id IS NOT NULL "
                    "AND instance_id NOT IN (SELECT id FROM instances)"
                )
                if cur.rowcount > 0:
                    total += cur.rowcount
        return total

    # ---- 容器 ---------------------------------------------------------------

    def upsert_container(self, instance_id: str, container: dict[str, Any]) -> None:
        row = self._container_row(instance_id, container)
        with self.txn() as tx:
            self._upsert_mapping(tx, "containers", row, "instance_id")

    @staticmethod
    def _container_row(instance_id: str, container: dict[str, Any]) -> dict[str, Any]:
        rl = container.get("resourceLimits") or {}
        return {
            "instance_id": instance_id,
            "compose_project": container["projectName"],
            "service_name": container.get("serviceName", "app"),
            "image": container.get("image"),
            "image_id": container.get("imageId"),
            "container_id": container.get("containerId"),
            "internal_port": container.get("internalPort"),
            "host_port": container.get("hostPort"),
            "route_mode": container.get("routeMode", "port"),
            "route_host": container.get("routeHost"),
            "compose_path": container.get("composePath"),
            "dockerfile_path": container.get("dockerfilePath"),
            "memory_limit": rl.get("memory"),
            "cpu_limit": rl.get("cpus"),
        }

    def get_container(self, instance_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM containers WHERE instance_id = ?", (instance_id,))
        return dict(row) if row else None

    def delete_container(self, instance_id: str) -> None:
        """删除容器子表行（runtime 切换清理用，BUG-005）。不存在时为空操作。"""
        with self.txn() as tx:
            tx.execute("DELETE FROM containers WHERE instance_id = ?", (instance_id,))

    # ---- 静态站点 -----------------------------------------------------------

    def upsert_static_site(self, instance_id: str, static: dict[str, Any]) -> None:
        row = self._static_row(instance_id, static)
        with self.txn() as tx:
            self._upsert_mapping(tx, "static_sites", row, "instance_id")

    @staticmethod
    def _static_row(instance_id: str, static: dict[str, Any]) -> dict[str, Any]:
        return {
            "instance_id": instance_id,
            "root_path": static.get("root", "public"),
            "gateway": static.get("gateway", "caddy"),
            "route_mode": static.get("routeMode", "port"),
            "host_port": static.get("hostPort"),
            "route_host": static.get("routeHost"),
            "gateway_config_path": static.get("gatewayConfigPath"),
            "enabled": 1 if static.get("enabled", True) else 0,
        }

    def get_static_site(self, instance_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM static_sites WHERE instance_id = ?", (instance_id,))
        return dict(row) if row else None

    def list_route_hosts(self, *, exclude_instance: str | None = None) -> dict[str, str]:
        """IMP-006 / IMP-014：返回 ``{route_host: instance_id}`` 映射（仅 route_mode='name'）。

        用于路径别名全局唯一性校验，**跨静态站点与容器实例**（IMP-014 放开容器别名后，
        两类实例共用同一别名命名空间，避免重名）。``exclude_instance`` 指定的实例被跳过，
        便于实例更新自身别名时不与自身冲突。

        BUG-473：过滤孤儿子表行（``instance_id`` 不在 ``instances`` 主表），避免
        历史残留孤儿占用别名却 ``lwa list`` 查不到、挡住重新导入。
        """
        result: dict[str, str] = {}
        for table in ("static_sites", "containers"):
            rows = self._fetchall(
                f"SELECT instance_id, route_host FROM {table} "
                "WHERE route_mode = 'name' AND route_host IS NOT NULL "
                "AND instance_id IN (SELECT id FROM instances)"
            )
            for row in rows:
                iid = row["instance_id"]
                if exclude_instance is not None and iid == exclude_instance:
                    continue
                result[row["route_host"]] = iid
        return result

    def set_static_enabled(self, instance_id: str, enabled: bool) -> None:
        with self.txn() as tx:
            tx.execute(
                "UPDATE static_sites SET enabled = ? WHERE instance_id = ?",
                (1 if enabled else 0, instance_id),
            )

    def delete_static_site(self, instance_id: str) -> None:
        """删除静态站点子表行（runtime 切换清理用，BUG-005）。不存在时为空操作。"""
        with self.txn() as tx:
            tx.execute("DELETE FROM static_sites WHERE instance_id = ?", (instance_id,))

    # ---- 端口（WBS-05.12）--------------------------------------------------

    def allocate_port(self, instance_id: str, port: int) -> bool:
        """登记端口占用（并发安全，BUG-017）。

        返回 ``True`` 表示端口可由 ``instance_id`` 占用（首次登记或已由本实例
        占用）；返回 ``False`` 表示端口已被**其他实例**占用，调用方应跳过该
        端口。此前用 ``INSERT OR REPLACE``，两个并发分配会同时选中同一空闲
        端口，后写者覆盖前者的归属记录。改用 ``INSERT OR IGNORE`` 配合
        ``rowcount`` + 归属校验，让竞争中的输家得知并重试下一个端口。
        """
        with self.txn() as tx:
            cur = tx.execute(
                "INSERT OR IGNORE INTO ports(port, instance_id, status, created_at) "
                "VALUES (?, ?, 'allocated', ?)",
                (port, instance_id, now_iso()),
            )
            if cur.rowcount > 0:
                return True
            # 该端口已有记录但不是本次插入：判断归属
            row = tx.execute("SELECT instance_id FROM ports WHERE port = ?", (port,)).fetchone()
            return row is not None and row["instance_id"] == instance_id

    def release_port(self, port: int) -> None:
        with self.txn() as tx:
            tx.execute("DELETE FROM ports WHERE port = ?", (port,))

    def release_instance_ports(self, instance_id: str) -> None:
        with self.txn() as tx:
            tx.execute("DELETE FROM ports WHERE instance_id = ?", (instance_id,))

    def instance_ports(self, instance_id: str) -> list[int]:
        """返回实例当前登记的所有端口（BUG-510：回滚仅释放本轮新分配端口）。"""
        rows = self._fetchall(
            "SELECT port FROM ports WHERE instance_id = ? ORDER BY port",
            (instance_id,),
        )
        return [int(r["port"]) for r in rows]

    def allocated_ports(self) -> list[int]:
        rows = self._fetchall("SELECT port FROM ports ORDER BY port")
        return [int(r["port"]) for r in rows]

    def port_owner(self, port: int) -> str | None:
        row = self._fetchone("SELECT instance_id FROM ports WHERE port = ?", (port,))
        return row["instance_id"] if row else None

    # ---- 事件（WBS-05.13）-------------------------------------------------

    def add_event(
        self,
        instance_id: str | None,
        event_type: str,
        message: str,
        *,
        source: str | None = None,
    ) -> int:
        """写一条事件；返回事件行 id。

        ``instance_id`` 指向已不存在的实例行时（如保数据移除后再次 ``lwa remove``，
        清理阶段仍会为该实例记 stop / down 事件），外键约束会让写入失败——
        改为 orphan 事件（``instance_id=NULL``，与 BUG-047 的 remove 事件同形，
        BUG-1058）：实例 ID 保留在 message 里，审计记录不丢，也不再以 ERROR 堆栈刷日志。
        """
        # S3-04：来源缺省取当前操作来源（cli/manager/daemon/agent），调用方无需逐处传参
        event_source = source or current_op_source()
        try:
            with self.txn() as tx:
                return self._insert_event(tx, instance_id, event_type, message, event_source)
        except RegistryError as exc:
            if instance_id is None or "FOREIGN KEY" not in str(exc.message).upper():
                raise
        log.info("实例 %s 已不在 registry，事件 %s 改记为 orphan 事件", instance_id, event_type)
        with self.txn() as tx:
            return self._insert_event(
                tx, None, event_type, f"[instance={instance_id}] {message}", event_source
            )

    @staticmethod
    def _insert_event(
        tx: sqlite3.Connection,
        instance_id: str | None,
        event_type: str,
        message: str,
        event_source: str | None,
    ) -> int:
        cur = tx.execute(
            "INSERT INTO events(instance_id, event_type, message, created_at, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (instance_id, event_type, message, now_iso(), event_source),
        )
        row_id = cur.lastrowid
        if row_id is None:
            raise RuntimeError("INSERT events 未返回 lastrowid")
        return int(row_id)

    def list_events(
        self, instance_id: str | None = None, *, limit: int = 100
    ) -> list[dict[str, Any]]:
        if instance_id is None:
            rows = self._fetchall("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,))
        else:
            rows = self._fetchall(
                "SELECT * FROM events WHERE instance_id = ? ORDER BY id DESC LIMIT ?",
                (instance_id, limit),
            )
        return [dict(r) for r in rows]

    # ---- 构建记录（WBS-05.14）---------------------------------------------

    def add_build(
        self,
        instance_id: str,
        *,
        status: str = "running",
        started_at: str | None = None,
        log_path: str | None = None,
    ) -> int:
        with self.txn() as tx:
            cur = tx.execute(
                "INSERT INTO builds(instance_id, status, started_at, log_path) VALUES (?, ?, ?, ?)",
                (instance_id, status, started_at or now_iso(), log_path),
            )
            row_id = cur.lastrowid
            if row_id is None:
                raise RuntimeError("INSERT builds 未返回 lastrowid")
            new_id = int(row_id)
            # BUG-119：新构建启动时立刻关闭同实例其它 running 行，避免被后续
            # 成功记录遮蔽后永久残留。
            if status == "running":
                tx.execute(
                    "UPDATE builds SET status = ?, finished_at = ?, error_summary = ? "
                    "WHERE instance_id = ? AND status = 'running' AND id != ?",
                    (
                        "failed",
                        now_iso(),
                        "被后续构建取代",
                        instance_id,
                        new_id,
                    ),
                )
            return new_id

    def finish_build(
        self,
        build_id: int,
        *,
        status: str,
        error_summary: str | None = None,
    ) -> None:
        with self.txn() as tx:
            tx.execute(
                "UPDATE builds SET status = ?, finished_at = ?, error_summary = ? WHERE id = ?",
                (status, now_iso(), error_summary, build_id),
            )

    def finish_build_if_running(
        self,
        build_id: int,
        *,
        status: str,
        error_summary: str | None = None,
    ) -> bool:
        """仅把仍为 running 的构建行收尾一次（M21：孤儿只收口一次）。"""
        with self.txn() as tx:
            cur = tx.execute(
                "UPDATE builds SET status = ?, finished_at = ?, error_summary = ? "
                "WHERE id = ? AND status = 'running'",
                (status, now_iso(), error_summary, build_id),
            )
            return cur.rowcount > 0

    def record_build_artifacts(
        self,
        build_id: int,
        *,
        image_ref: str | None = None,
        image_id: str | None = None,
        source_hash: str | None = None,
        config_snapshot: str | None = None,
    ) -> None:
        """S3-01：成功构建留档——镜像标签引用、镜像 ID、源码哈希、生成物快照路径。"""
        fields = {
            "image_ref": image_ref,
            "image_id": image_id,
            "source_hash": source_hash,
            "config_snapshot": config_snapshot,
        }
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.txn() as tx:
            tx.execute(
                f"UPDATE builds SET {sets} WHERE id = ?",
                (*fields.values(), build_id),
            )

    def clear_build_artifacts(self, build_id: int) -> None:
        """S3-01 GC（BUG-802）：镜像与快照已清理后置空产物列。

        置空后的行不再参与 GC 重试、版本列表与占用统计（构建史本身仍保留在
        builds 行，供构建记录与时间线展示）。
        """
        with self.txn() as tx:
            tx.execute(
                "UPDATE builds SET image_ref = NULL, image_id = NULL, config_snapshot = NULL "
                "WHERE id = ?",
                (build_id,),
            )

    def list_builds(
        self, instance_id: str | None = None, *, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        # W17.2：支持分页（offset），避免调用方只好把硬上限越抬越大。
        limit = max(0, int(limit))
        offset = max(0, int(offset))
        if instance_id is None:
            rows = self._fetchall(
                "SELECT * FROM builds ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)
            )
        else:
            rows = self._fetchall(
                "SELECT * FROM builds WHERE instance_id = ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (instance_id, limit, offset),
            )
        return [dict(r) for r in rows]

    def iter_builds(
        self, instance_id: str | None = None, *, page_size: int = 500
    ) -> list[dict[str, Any]]:
        """W17.2：按页取全部构建记录（id 降序）；GC/镜像引用不再被 500 行截断。"""
        page_size = max(1, int(page_size))
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.list_builds(instance_id, limit=page_size, offset=offset)
            out.extend(page)
            if len(page) < page_size:
                return out
            offset += page_size

    # ---- 资源快照（WBS-05.15）--------------------------------------------

    def upsert_resources(
        self,
        instance_id: str,
        *,
        source_size_bytes: int | None = None,
        public_size_bytes: int | None = None,
        data_size_bytes: int | None = None,
        image_size_bytes: int | None = None,
        last_memory_bytes: int | None = None,
        last_cpu_percent: float | None = None,
    ) -> None:
        """写入资源统计。``None`` 表示「本次不更新该列」，冲突时保留旧值。

        importer / update_zip 通常只传 source/data 体积；daemon 采集的
        ``image_size_bytes`` / ``last_memory_bytes`` / ``last_cpu_percent``
        不得被全量覆盖清成 NULL。
        """
        row = {
            "instance_id": instance_id,
            "source_size_bytes": source_size_bytes,
            "public_size_bytes": public_size_bytes,
            "data_size_bytes": data_size_bytes,
            "image_size_bytes": image_size_bytes,
            "last_memory_bytes": last_memory_bytes,
            "last_cpu_percent": last_cpu_percent,
            "updated_at": now_iso(),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        # updated_at 始终刷新；其余列 COALESCE 保留已有非空值
        updates = ", ".join(
            (
                f"{c}=excluded.{c}"
                if c == "updated_at"
                else f"{c}=COALESCE(excluded.{c}, resources.{c})"
            )
            for c in row
            if c != "instance_id"
        )
        sql = (
            f"INSERT INTO resources ({cols}) VALUES ({placeholders})"
            f" ON CONFLICT(instance_id) DO UPDATE SET {updates}"
        )
        with self.txn() as tx:
            tx.execute(sql, tuple(row.values()))

    def get_resources(self, instance_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM resources WHERE instance_id = ?", (instance_id,))
        return dict(row) if row else None

    # ---- 统计（供管理页，WBS-05 观测）------------------------------------

    def status_counts(self) -> dict[str, int]:
        rows = self._fetchall("SELECT status, COUNT(*) AS n FROM instances GROUP BY status")
        return {r["status"]: int(r["n"]) for r in rows}

    def total_count(self) -> int:
        row = self._fetchone("SELECT COUNT(*) AS n FROM instances")
        if row is None:
            return 0
        return int(row["n"])

    # ---- Agent 协作（AGC-W05 schema v3；W09 revision 见 schema v4）--------

    _AGENT_OP_COLS = (
        "operation_id, principal_id, workspace_id, action, target_instance_id, "
        "request_hash, idempotency_key, plan_id, status, phase, created_at, "
        "updated_at, worker_identity, lease_until, build_token, payload_json, "
        "result_json, error_json"
    )

    def get_workspace_id(self) -> str | None:
        """只读返回工作区 UUID；尚未生成时返回 ``None``（不写入，供只读连接）。"""
        row = self._fetchone("SELECT value FROM workspace_meta WHERE key = 'workspace_id'")
        return str(row["value"]) if row else None

    def get_or_create_workspace_id(self) -> str:
        """返回本工作区稳定 UUID（R01：两工作区不误连的判据）。

        首次调用生成并写入 ``workspace_meta``；``INSERT OR IGNORE`` 保证
        多进程并发时只有一个 UUID 胜出，随后统一读回。
        """
        import uuid

        candidate = uuid.uuid4().hex
        with self.txn() as tx:
            tx.execute(
                "INSERT OR IGNORE INTO workspace_meta(key, value) VALUES ('workspace_id', ?)",
                (candidate,),
            )
        row = self._fetchone("SELECT value FROM workspace_meta WHERE key = 'workspace_id'")
        assert row is not None  # INSERT OR IGNORE 后必有值
        return str(row["value"])

    @staticmethod
    def _agent_op_row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
        data = dict(row)
        data["result"] = json.loads(data.pop("result_json")) if data.get("result_json") else None
        data["error"] = json.loads(data.pop("error_json")) if data.get("error_json") else None
        payload_raw = data.pop("payload_json", None)
        data["payload"] = json.loads(payload_raw) if payload_raw else None
        return data

    def create_agent_operation(self, record: dict[str, Any]) -> dict[str, Any]:
        """幂等创建操作记录（§6.3）。

        - 相同 ``request_hash`` 复用键：返回既有记录（调用方生成的 operationId 被丢弃）；
        - 不同 ``request_hash`` 复用键：抛 ``RegistryError(code="idempotency_conflict")``；
        - 并发安全依赖 UNIQUE(principal_id, workspace_id, idempotency_key)——
          落败方进入事务重读路径，两连接同键并发只产生一行。
        """
        row = {
            "operation_id": record["operation_id"],
            "principal_id": record["principal_id"],
            "workspace_id": record["workspace_id"],
            "action": record["action"],
            "target_instance_id": record.get("target_instance_id"),
            "request_hash": record["request_hash"],
            "idempotency_key": record["idempotency_key"],
            "plan_id": record.get("plan_id"),
            "status": record["status"],
            "phase": record.get("phase"),
            "created_at": record["created_at"],
            "updated_at": record["updated_at"],
            "worker_identity": record.get("worker_identity"),
            "lease_until": record.get("lease_until"),
            "build_token": record.get("build_token"),
            "payload_json": (
                None if record.get("payload") is None else _canonical_json(record["payload"])
            ),
            "result_json": (
                None if record.get("result") is None else _canonical_json(record["result"])
            ),
            "error_json": (
                None if record.get("error") is None else _canonical_json(record["error"])
            ),
        }
        cols = ", ".join(row.keys())
        placeholders = ", ".join(["?"] * len(row))
        try:
            with self.txn() as tx:
                tx.execute(
                    f"INSERT INTO agent_operations ({cols}) VALUES ({placeholders})",
                    tuple(row.values()),
                )
        except RegistryError:
            # txn() 会把 UNIQUE 冲突包成通用 RegistryError；以"同键行是否存在"
            # 判定语义（不匹配异常文本）。不存在则属其他完整性问题，原样上抛。
            existing = self.get_agent_operation_by_idempotency(
                row["principal_id"], row["workspace_id"], row["idempotency_key"]
            )
            if existing is None:
                raise
            if existing["request_hash"] != row["request_hash"]:
                raise RegistryError(
                    "幂等键已绑定不同请求内容",
                    code="idempotency_conflict",
                    idempotency_key=row["idempotency_key"],
                ) from None
            return existing
        inserted = self._fetchone(
            "SELECT * FROM agent_operations WHERE operation_id = ?", (row["operation_id"],)
        )
        assert inserted is not None  # 刚插入必存在
        return self._agent_op_row_to_dict(inserted)

    def get_agent_operation(self, operation_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            f"SELECT {self._AGENT_OP_COLS} FROM agent_operations WHERE operation_id = ?",
            (operation_id,),
        )
        return self._agent_op_row_to_dict(row) if row else None

    def get_agent_operation_by_idempotency(
        self, principal_id: str, workspace_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        row = self._fetchone(
            f"SELECT {self._AGENT_OP_COLS} FROM agent_operations"
            " WHERE principal_id = ? AND workspace_id = ? AND idempotency_key = ?",
            (principal_id, workspace_id, idempotency_key),
        )
        return self._agent_op_row_to_dict(row) if row else None

    def update_agent_operation(self, operation_id: str, *, updated_at: str, **fields: Any) -> bool:
        """更新操作的可变列；``updated_at`` 必传以维持 §6.3 的更新时间语义。

        返回是否命中（operation 不存在返回 False）。
        """
        allowed = {
            "status",
            "phase",
            "worker_identity",
            "lease_until",
            "build_token",
            "result",
            "error",
            "target_instance_id",
        }
        illegal = set(fields) - allowed
        if illegal:
            raise RegistryError(f"不允许更新的列: {sorted(illegal)}", code="AGENT_OP_FIELD")
        sets = ["updated_at = ?"]
        params: list[Any] = [updated_at]
        for key, value in fields.items():
            if key in ("result", "error"):
                sets.append(f"{key}_json = ?")
                params.append(_canonical_json(value) if value is not None else None)
            else:
                sets.append(f"{key} = ?")
                params.append(value)
        params.append(operation_id)
        with self.txn() as tx:
            cur = tx.execute(
                f"UPDATE agent_operations SET {', '.join(sets)} WHERE operation_id = ?",
                tuple(params),
            )
            return cur.rowcount > 0

    def insert_agent_plan(self, record: dict[str, Any]) -> None:
        cols = ", ".join(record.keys())
        placeholders = ", ".join(["?"] * len(record))
        with self.txn() as tx:
            tx.execute(
                f"INSERT INTO agent_plans ({cols}) VALUES ({placeholders})",
                tuple(record.values()),
            )

    def get_agent_plan(self, plan_id: str) -> dict[str, Any] | None:
        row = self._fetchone("SELECT * FROM agent_plans WHERE plan_id = ?", (plan_id,))
        return dict(row) if row else None

    def get_latest_agent_operation_for_instance(self, instance_id: str) -> dict[str, Any] | None:
        row = self._fetchone(
            f"SELECT {self._AGENT_OP_COLS} FROM agent_operations"
            " WHERE target_instance_id = ? ORDER BY updated_at DESC, operation_id DESC LIMIT 1",
            (instance_id,),
        )
        return self._agent_op_row_to_dict(row) if row else None

    # ---- AGC-W10/W11：worker 租约、恢复与清理 --------------------------------

    def list_agent_operations(
        self, *, statuses: Collection[str] | None = None, limit: int = 200
    ) -> list[dict[str, Any]]:
        """按状态列出操作（默认全部，按受理时间升序）。"""
        sql = f"SELECT {self._AGENT_OP_COLS} FROM agent_operations"
        params: list[Any] = []
        if statuses:
            sql += " WHERE status IN (" + ", ".join("?" for _ in statuses) + ")"
            params.extend(statuses)
        sql += " ORDER BY created_at, operation_id LIMIT ?"
        params.append(limit)
        rows = self._fetchall(sql, params)
        return [self._agent_op_row_to_dict(row) for row in rows]

    def count_agent_operations(self, *, statuses: Collection[str]) -> int:
        """统计指定状态的操作数（受理队列上限判定）。"""
        marks = ", ".join("?" for _ in statuses)
        row = self._fetchone(
            f"SELECT COUNT(*) AS n FROM agent_operations WHERE status IN ({marks})",
            tuple(statuses),
        )
        assert row is not None
        return int(row["n"])

    def claim_next_agent_operation(
        self, *, worker_identity: str, now: str, lease_until: str
    ) -> dict[str, Any] | None:
        """认领最早的 queued 操作：事务内置 running + 身份 + 租约（BEGIN IMMEDIATE 串行化）。

        多进程误启 manager 时只有一个能领到同一任务；无任务返回 None。
        """
        with self.txn() as tx:
            row = tx.execute(
                "SELECT operation_id FROM agent_operations WHERE status = 'queued'"
                " ORDER BY created_at, operation_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            cur = tx.execute(
                "UPDATE agent_operations SET status = 'running', phase = 'validate',"
                " worker_identity = ?, lease_until = ?, updated_at = ?"
                " WHERE operation_id = ? AND status = 'queued'",
                (worker_identity, lease_until, now, row["operation_id"]),
            )
            if cur.rowcount != 1:
                return None
        return self.get_agent_operation(str(row["operation_id"]))

    def renew_agent_operation_lease(
        self, operation_id: str, *, worker_identity: str, now: str, lease_until: str
    ) -> bool:
        """续约租约；操作仍处 running/cancelling 且身份匹配时成功。

        身份不符 = 已被接管/恢复。BUG-692：``cancelling`` 期间同样续约——
        长取消窗口若停止续约，租约过期会被恢复路径判 ``interrupted``，
        操作占死队列名额。
        """
        with self.txn() as tx:
            cur = tx.execute(
                "UPDATE agent_operations SET lease_until = ?, updated_at = ?"
                " WHERE operation_id = ? AND status IN ('running', 'cancelling')"
                " AND worker_identity = ?",
                (lease_until, now, operation_id, worker_identity),
            )
            return cur.rowcount == 1

    def cas_agent_operation_status(
        self,
        operation_id: str,
        *,
        expected_statuses: Collection[str],
        new_status: str,
        now: str,
        phase: str | None = None,
        error: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        target_instance_id: str | None = None,
    ) -> bool:
        """状态机 CAS：仅当当前状态在 ``expected_statuses`` 内时迁移。

        worker 收尾与取消共用此入口，避免并发把已终态的操作改写回活跃态。
        """
        marks = ", ".join("?" for _ in expected_statuses)
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [new_status, now]
        if phase is not None:
            sets.append("phase = ?")
            params.append(phase)
        if error is not None:
            sets.append("error_json = ?")
            params.append(_canonical_json(error))
        if result is not None:
            sets.append("result_json = ?")
            params.append(_canonical_json(result))
        if target_instance_id is not None:
            sets.append("target_instance_id = ?")
            params.append(target_instance_id)
        params.extend(expected_statuses)
        params.append(operation_id)
        with self.txn() as tx:
            cur = tx.execute(
                f"UPDATE agent_operations SET {', '.join(sets)}"
                f" WHERE status IN ({marks}) AND operation_id = ?",
                tuple(params),
            )
            return cur.rowcount == 1

    def sweep_terminal_agent_operations(self, *, before: str, limit: int = 200) -> int:
        """删除 ``updated_at`` 早于 ``before`` 的终态操作（资格筛选与删除同一写事务）。"""
        terminal = tuple(TERMINAL_OPERATION_STATUSES)
        marks = ", ".join("?" for _ in terminal)
        with self.txn() as tx:
            rows = tx.execute(
                "SELECT operation_id FROM agent_operations"
                f" WHERE status IN ({marks}) AND updated_at < ? LIMIT ?",
                (*terminal, before, limit),
            ).fetchall()
            ids = [str(r["operation_id"]) for r in rows]
            if not ids:
                return 0
            placeholders = ", ".join("?" for _ in ids)
            cur = tx.execute(
                "DELETE FROM agent_operations"
                f" WHERE operation_id IN ({placeholders})"
                f" AND status IN ({marks}) AND updated_at < ?",
                (*ids, *terminal, before),
            )
            return int(cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else len(ids))

    def delete_expired_agent_plans(self, *, now: str, limit: int = 100) -> list[str]:
        """过期且无活动引用的计划：同一写事务内重验后删除，只返回实际删除项。"""
        terminal = tuple(TERMINAL_OPERATION_STATUSES)
        marks = ", ".join("?" for _ in terminal)
        with self.txn() as tx:
            rows = tx.execute(
                "SELECT plan_id FROM agent_plans WHERE expires_at < ?"
                " AND plan_id NOT IN ("
                "   SELECT plan_id FROM agent_operations"
                f"  WHERE plan_id IS NOT NULL AND status NOT IN ({marks})"
                " ) LIMIT ?",
                (now, *terminal, limit),
            ).fetchall()
            candidates = [str(r["plan_id"]) for r in rows]
            deleted: list[str] = []
            for plan_id in candidates:
                # 条件删除重新校验：期间新增活动引用或过期时间被续期则保留。
                cur = tx.execute(
                    "DELETE FROM agent_plans WHERE plan_id = ? AND expires_at < ?"
                    " AND plan_id NOT IN ("
                    "   SELECT plan_id FROM agent_operations"
                    f"  WHERE plan_id IS NOT NULL AND status NOT IN ({marks})"
                    " )",
                    (plan_id, now, *terminal),
                )
                if cur.rowcount == 1:
                    deleted.append(plan_id)
            return deleted


__all__ = ["Registry"]
