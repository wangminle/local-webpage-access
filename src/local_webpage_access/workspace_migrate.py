"""LWA 工作区迁移事务（IMP-042 / DEV-089）。

状态机：preflight → backup → quiesce → move → rebind → regenerate →
restore → verify → complete。

v1 仅支持同卷原子改名（macOS / Linux / WSL Linux 盘）；跨卷/跨机 fail-closed。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass, field
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Any

from local_webpage_access.config import Config, load_config
from local_webpage_access.errors import MigrateError
from local_webpage_access.logging import get_logger, now_iso
from local_webpage_access.models import DesiredState
from local_webpage_access.paths import Workspace, rebind_saved_default_workspace
from local_webpage_access.registry import Registry

log = get_logger("workspace_migrate")

JOURNAL_NAME = "workspace-migrate-journal.json"
LOCK_NAME = "workspace-migrate.lock"
SNAPSHOT_NAME = "workspace-migrate-snapshot.json"

_MANIFEST_PATH_KEYS = frozenset(
    {
        "composePath",
        "dockerfilePath",
        "sourceZipPath",
        "appPath",
        "gatewayConfigPath",
    }
)

_PHASE_ORDER: tuple[str, ...] = (
    "preflight",
    "backup",
    "quiesce",
    "move",
    "rebind",
    "regenerate",
    "restore",
    "verify",
    "complete",
)


class MigratePhase(str, Enum):
    PREFLIGHT = "preflight"
    BACKUP = "backup"
    QUIESCE = "quiesce"
    MOVE = "move"
    REBIND = "rebind"
    REGENERATE = "regenerate"
    RESTORE = "restore"
    VERIFY = "verify"
    COMPLETE = "complete"


@dataclass
class MigrateIssue:
    code: str
    message: str
    blocking: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MigrateSnapshot:
    restore_instance_ids: list[str] = field(default_factory=list)
    desired_states: dict[str, str] = field(default_factory=dict)
    autostart_installed: list[str] = field(default_factory=list)
    workspace_root: str = ""
    #: 迁前正在跑的控制面（daemon/manager/gateway）；未装自启时 restore 据此拉回（BUG-395）
    control_plane_running: list[str] = field(default_factory=list)
    pageview_hits: dict[str, int] = field(default_factory=dict)
    captured_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MigrateSnapshot:
        return cls(
            restore_instance_ids=list(data.get("restore_instance_ids") or []),
            desired_states=dict(data.get("desired_states") or {}),
            autostart_installed=list(data.get("autostart_installed") or []),
            workspace_root=str(data.get("workspace_root") or ""),
            control_plane_running=list(data.get("control_plane_running") or []),
            pageview_hits={str(k): int(v) for k, v in (data.get("pageview_hits") or {}).items()},
            captured_at=str(data.get("captured_at") or ""),
        )


@dataclass
class PreflightReport:
    ok: bool
    old: str
    new: str
    blocking: list[MigrateIssue] = field(default_factory=list)
    warnings: list[MigrateIssue] = field(default_factory=list)
    planned_phases: list[str] = field(default_factory=lambda: list(_PHASE_ORDER))
    path_holders: list[str] = field(default_factory=list)
    same_device: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "old": self.old,
            "new": self.new,
            "blocking": [i.to_dict() for i in self.blocking],
            "warnings": [i.to_dict() for i in self.warnings],
            "planned_phases": list(self.planned_phases),
            "path_holders": list(self.path_holders),
            "same_device": self.same_device,
        }


@dataclass
class MigrateResult:
    ok: bool
    dry_run: bool = False
    old: str = ""
    new: str = ""
    phase: str = ""
    preflight: PreflightReport | None = None
    snapshot: MigrateSnapshot | None = None
    started: list[str] = field(default_factory=list)
    verify_ok: bool | None = None
    verify_notes: list[str] = field(default_factory=list)
    error: str | None = None
    planned_actions: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    resume_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "old": self.old,
            "new": self.new,
            "phase": self.phase,
            "preflight": self.preflight.to_dict() if self.preflight else None,
            "snapshot": self.snapshot.to_dict() if self.snapshot else None,
            "started": list(self.started),
            "verify_ok": self.verify_ok,
            "verify_notes": list(self.verify_notes),
            "error": self.error,
            "planned_actions": list(self.planned_actions),
            "failures": list(self.failures),
            "resume_from": self.resume_from,
        }


# ---- journal / lock --------------------------------------------------------


def journal_path(workspace: Workspace) -> Path:
    return workspace.run / JOURNAL_NAME


def lock_path(workspace: Workspace) -> Path:
    return workspace.run / LOCK_NAME


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def read_journal(workspace: Workspace) -> dict[str, Any] | None:
    path = journal_path(workspace)
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MigrateError(f"无法读取迁移 journal：{exc}") from exc


def write_journal(workspace: Workspace, data: dict[str, Any]) -> None:
    data = dict(data)
    data["updated_at"] = now_iso()
    _atomic_write_json(journal_path(workspace), data)


def next_phase(current: str | MigratePhase) -> str | None:
    name = current.value if isinstance(current, MigratePhase) else str(current)
    if name not in _PHASE_ORDER:
        raise MigrateError(f"非法迁移阶段：{name}")
    idx = _PHASE_ORDER.index(name)
    if idx + 1 >= len(_PHASE_ORDER):
        return None
    return _PHASE_ORDER[idx + 1]


def assert_phase_transition(current: str | None, target: str) -> None:
    if target not in _PHASE_ORDER:
        raise MigrateError(f"非法目标阶段：{target}")
    if current is None:
        if target != MigratePhase.PREFLIGHT.value:
            raise MigrateError(f"迁移必须从 preflight 开始，不能直接进入 {target}")
        return
    if current == target:
        return
    nxt = next_phase(current)
    if nxt != target and current != MigratePhase.COMPLETE.value:
        # allow resume to re-enter same failed phase or advance one step
        if target in _PHASE_ORDER and current in _PHASE_ORDER:
            if _PHASE_ORDER.index(target) <= _PHASE_ORDER.index(current):
                return
            if nxt == target:
                return
        raise MigrateError(f"非法阶段跳转：{current} → {target}")


@contextlib.contextmanager
def migrate_lock(workspace: Workspace) -> Iterator[list[Path]]:
    """PID 文件锁（O_CREAT|O_EXCL 防 TOCTOU，BUG-396）。

    yield 一个可变的 ``[lock_path]`` 列表，move 后调用方可把路径改到新工作区，
    以便 finally 仍能正确释锁。
    """
    path = lock_path(workspace)
    workspace.run.mkdir(parents=True, exist_ok=True)

    def _try_acquire() -> None:
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(str(path), flags, 0o600)
        except FileExistsError:
            try:
                old_pid = int(path.read_text(encoding="utf-8").strip() or "0")
            except (ValueError, OSError):
                old_pid = 0
            if old_pid and _pid_alive(old_pid) and old_pid != os.getpid():
                raise MigrateError(
                    f"工作区迁移锁被占用（pid={old_pid}）；若确认无迁移在跑可删除 {path}"
                )
            # 死锁或本进程残留：清掉后重试一次
            with contextlib.suppress(OSError):
                path.unlink()
            try:
                fd = os.open(str(path), flags, 0o600)
            except FileExistsError as exc:
                raise MigrateError(f"工作区迁移锁被占用；若确认无迁移在跑可删除 {path}") from exc
        try:
            os.write(fd, str(os.getpid()).encode("utf-8"))
        finally:
            os.close(fd)

    _try_acquire()
    holder: list[Path] = [path]
    try:
        yield holder
    finally:
        with contextlib.suppress(OSError):
            lp = holder[0]
            if lp.is_file() and lp.read_text(encoding="utf-8").strip() == str(os.getpid()):
                lp.unlink()


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


# ---- preflight -------------------------------------------------------------


def _device_id(path: Path) -> int | None:
    try:
        target = path if path.exists() else path.parent
        return target.resolve().stat().st_dev
    except OSError:
        return None


def _same_device(old: Path, new: Path) -> bool | None:
    a, b = _device_id(old), _device_id(new)
    if a is None or b is None:
        return None
    return a == b


def _list_path_holders(workspace: Workspace) -> list[str]:
    holders: list[str] = []
    old = str(workspace.root.resolve())
    apps = workspace.apps
    if apps.is_dir():
        for manifest_path in apps.glob("*/local-web.json"):
            try:
                text = manifest_path.read_text(encoding="utf-8")
            except OSError:
                continue
            if old in text:
                holders.append(str(manifest_path.relative_to(workspace.root)))
    db = workspace.db_path
    if db.is_file():
        try:
            conn = sqlite3.connect(db)
            try:
                for table, cols in (
                    ("instances", ("app_path", "source_zip_path")),
                    ("containers", ("compose_path", "dockerfile_path")),
                    ("static_sites", ("gateway_config_path",)),
                    ("builds", ("log_path", "config_snapshot")),
                ):
                    for col in cols:
                        try:
                            row = conn.execute(
                                f"SELECT 1 FROM {table} WHERE {col} LIKE ? LIMIT 1",
                                (old + "%",),
                            ).fetchone()
                        except sqlite3.Error:
                            continue
                        if row:
                            holders.append(f"registry:{table}.{col}")
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return holders


def _visibility_migration_block_reason(workspace: Workspace) -> str | None:
    """W09-C10：目录搬迁预检/验收必须识别未完成的可见范围迁移/恢复态。"""
    if not workspace.config_path.is_file():
        return None
    try:
        from local_webpage_access.visibility_migration import read_journal_detailed
        from local_webpage_access.visibility_store import (
            MIGRATION_UNRESOLVED_STATES,
            classify_workspace,
        )
    except Exception:  # noqa: BLE001
        return None
    journal, journal_error = read_journal_detailed(workspace)
    if journal_error:
        return f"可见范围迁移日志损坏（{journal_error}），请先执行 lwa workspace visibility-migrate-preview 并恢复"
    status = str((journal or {}).get("status") or "")
    if status in MIGRATION_UNRESOLVED_STATES:
        return (
            f"可见范围迁移/恢复未完成（journal status={status}），"
            "禁止目录搬迁；请先完成 lwa workspace visibility-migrate-apply --confirm-recovery "
            "或 lwa workspace visibility-migrate-restore --confirm-old-ports-reopen"
        )
    try:
        classification = classify_workspace(Path(workspace.root))
    except Exception as exc:  # noqa: BLE001
        return f"无法确认工作区迁移状态，拒绝目录搬迁：{exc}"
    if classification == "recovery_required":
        return (
            "工作区处于恢复阻断态（recovery_required，旧配置/数据库/迁移标记冲突），"
            "请先完成可见范围迁移或整套恢复后再搬迁目录"
        )
    return None


def preflight_migrate(old: Path, new: Path) -> PreflightReport:
    """只读预检。"""
    old_r = old.resolve()
    new_r = new.resolve()
    blocking: list[MigrateIssue] = []
    warnings: list[MigrateIssue] = []

    if not (old_r / "local-web.yml").is_file():
        blocking.append(
            MigrateIssue("not_workspace", f"旧路径不是 LWA 工作区（缺 local-web.yml）：{old_r}")
        )
    else:
        vis_block = _visibility_migration_block_reason(Workspace(old_r))
        if vis_block:
            blocking.append(MigrateIssue("visibility_migration_pending", vis_block))

    if new_r.exists():
        blocking.append(MigrateIssue("target_exists", f"目标路径已存在：{new_r}"))

    same = _same_device(old_r, new_r)
    if same is False:
        blocking.append(
            MigrateIssue(
                "cross_device",
                "旧路径与新路径不在同一文件系统/卷；v1 仅支持同卷原子改名"
                "（见 docs/workspace-rename.md / IMP-042.b）",
            )
        )

    try:
        from local_webpage_access.platform_support import is_wsl_drvfs_path

        if is_wsl_drvfs_path(new_r) or is_wsl_drvfs_path(old_r):
            blocking.append(
                MigrateIssue(
                    "wsl_drvfs",
                    "工作区位于 /mnt/<drive>（Windows 文件系统）；请迁到 Linux 盘后再用本命令",
                )
            )
    except Exception:  # noqa: BLE001
        pass

    path_holders: list[str] = []
    if (old_r / "local-web.yml").is_file():
        path_holders = _list_path_holders(Workspace(old_r))

    try:
        import local_webpage_access as pkg

        pkg_file = getattr(pkg, "__file__", None) or ""
        if pkg_file and str(old_r) in str(Path(pkg_file).resolve()):
            warnings.append(
                MigrateIssue(
                    "editable_inside_workspace",
                    "当前 import 的 local_webpage_access 位于旧工作区内；迁后需在新路径 "
                    "pip install -e，或改用独立 venv",
                    blocking=False,
                )
            )
    except Exception:  # noqa: BLE001
        pass

    ok = not blocking
    return PreflightReport(
        ok=ok,
        old=str(old_r),
        new=str(new_r),
        blocking=blocking,
        warnings=warnings,
        path_holders=path_holders,
        same_device=same,
    )


# ---- snapshot / backup -----------------------------------------------------


def capture_snapshot(
    workspace: Workspace,
    registry: Registry,
    *,
    read_only: bool = False,
) -> MigrateSnapshot:
    restore: list[str] = []
    desired: dict[str, str] = {}
    for row in registry.list_instances():
        iid = row["id"]
        ds = str(row.get("desired_state") or "")
        st = str(row.get("status") or "")
        desired[iid] = ds
        if ds == DesiredState.RUNNING.value or st == "running":
            restore.append(iid)

    pageview_hits: dict[str, int] = {}
    pv_path = workspace.run / "pageviews.db"
    # dry-run / read_only：不得因采样而创建 pageviews.db（BUG-394）
    if pv_path.is_file() or not read_only:
        try:
            from local_webpage_access.pageviews import PageviewStore

            if read_only and not pv_path.is_file():
                pass
            else:
                store = PageviewStore.for_workspace(workspace)
                try:
                    for iid, info in store.summary().items():
                        pageview_hits[iid] = int(info.get("hits") or 0)
                finally:
                    store.close()
        except Exception as exc:  # noqa: BLE001
            log.debug("采集 pageviews 基线失败（忽略）：%s", exc)

    installed: list[str] = []
    try:
        from local_webpage_access import autostart as asm

        installed = list(asm.installed_services(workspace))
    except Exception as exc:  # noqa: BLE001
        log.debug("采集自启清单失败（忽略）：%s", exc)

    control_plane: list[str] = []
    cfg: Config | None = None
    try:
        cfg = load_config(workspace)
    except Exception as exc:  # noqa: BLE001
        log.debug("加载配置失败（控制面探测降级）：%s", exc)
    try:
        from local_webpage_access.daemon import is_running as daemon_is_running

        if daemon_is_running(workspace):
            control_plane.append("daemon")
    except Exception as exc:  # noqa: BLE001
        log.debug("探测 daemon 运行态失败（忽略）：%s", exc)
    if cfg is not None:
        try:
            from local_webpage_access.manager_service import (
                is_running as manager_is_running,
            )

            if manager_is_running(workspace, cfg):
                control_plane.append("manager")
        except Exception as exc:  # noqa: BLE001
            log.debug("探测 manager 运行态失败（忽略）：%s", exc)
        try:
            from local_webpage_access.gateway_service import is_gateway_running

            if is_gateway_running(workspace, cfg):
                control_plane.append("gateway")
        except Exception as exc:  # noqa: BLE001
            log.debug("探测 gateway 运行态失败（忽略）：%s", exc)

    return MigrateSnapshot(
        restore_instance_ids=restore,
        desired_states=desired,
        autostart_installed=installed,
        workspace_root=str(workspace.root.resolve()),
        control_plane_running=control_plane,
        pageview_hits=pageview_hits,
        captured_at=now_iso(),
    )


def _backup_sqlite_file(src: Path, dest: Path) -> None:
    """用 SQLite Online Backup API 拷贝，避免 WAL 热拷贝撕裂/丢提交（BUG-392）。"""
    src_conn = sqlite3.connect(f"{Path(src).resolve().as_uri()}?mode=ro", uri=True)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest_conn = sqlite3.connect(str(dest))
        try:
            src_conn.backup(dest_conn)
        finally:
            dest_conn.close()
    finally:
        src_conn.close()


def write_backup(
    workspace: Workspace,
    snapshot: MigrateSnapshot,
    *,
    backup_root: Path | None = None,
) -> Path:
    """备份关键配置到 workspace.run/migrate-backup-<ts> 或指定目录。"""
    ts = time.strftime("%Y%m%d%H%M%S")
    dest = backup_root or (workspace.run / f"migrate-backup-{ts}")
    dest.mkdir(parents=True, exist_ok=True)

    _atomic_write_json(dest / SNAPSHOT_NAME, snapshot.to_dict())

    yml = workspace.config_path
    if yml.is_file():
        shutil.copy2(yml, dest / "local-web.yml")

    reg = workspace.db_path
    if reg.is_file():
        _backup_sqlite_file(reg, dest / "local-web.db")

    pv = workspace.run / "pageviews.db"
    if pv.is_file():
        _backup_sqlite_file(pv, dest / "pageviews.db")

    manifests = dest / "manifests"
    manifests.mkdir(exist_ok=True)
    if workspace.apps.is_dir():
        for mp in workspace.apps.glob("*/local-web.json"):
            shutil.copy2(mp, manifests / f"{mp.parent.name}.json")

    # 自启 unit 副本（best-effort）
    try:
        from local_webpage_access import autostart as asm

        backend = asm.select_backend()
        units_dir = dest / "autostart-units"
        units_dir.mkdir(exist_ok=True)
        for name in asm.installed_services(workspace, backend):
            up = backend.unit_path(name)
            if up.is_file():
                shutil.copy2(up, units_dir / up.name)
    except Exception as exc:  # noqa: BLE001
        log.debug("备份自启单元失败（忽略）：%s", exc)

    return dest


# ---- path rewrite ----------------------------------------------------------


def _rewrite_str(value: str, old: str, new: str) -> str:
    """M28：路径字段按完整路径组件改写，兼容 / 与 \\ 分隔符。"""
    if not value or not old or old == new:
        return value
    old_clean = old.rstrip("/\\") or old
    new_clean = new.rstrip("/\\") or new
    value_norm = value.replace("\\", "/")
    old_norm = old_clean.replace("\\", "/")
    if value_norm == old_norm:
        return new_clean
    if value_norm.startswith(old_norm + "/"):
        # old_clean 与规范化前缀等长（分隔符均单字符），保留原值后缀与分隔符。
        return new_clean + value[len(old_clean):]
    return value


_UNQUOTED_SIBLING_SEGMENT_RE = re.compile(
    r"^[ \t]+[^\s\"'`#;{}()=,\-/\\]+[/\\]"
)


def _old_path_regex(old: str) -> re.Pattern[str]:
    """M28/B12：路径组件按 `[/\\]` 统一匹配，左右边界覆盖 Unicode 词字符。

    紧邻 Unicode 词字符、`.`、`-`（如 `/opt/lwa副本`、`/opt/lwa-backup`）视为
    兄弟路径，不匹配；含空格的兄弟路径（如 `"/opt/lwa 2"`、`/opt/lwa 2/apps`）
    由 :func:`_iter_old_path_spans` 结合引号与后续路径段区分，避免误伤
    `--workspace /opt/lwa --foreground` 或 `path /opt/lwa # comment`。
    """
    old_clean = old.rstrip("/\\") or old
    parts = [part for part in re.split(r"[/\\]", old_clean) if part]
    if not parts:
        return re.compile(r"(?!x)x")
    leading_sep = bool(old_clean[:1] in ("/", "\\"))
    drive_prefix = ""
    if parts and re.fullmatch(r"[A-Za-z]:", parts[0]):
        drive_prefix = re.escape(parts[0])
        parts = parts[1:]
    if not parts:
        return re.compile(r"(?!x)x")
    body = r"[/\\]".join(re.escape(part) for part in parts)
    if leading_sep and not drive_prefix:
        # 根分隔符保持平台边界：POSIX `/srv/lwa` 不得误改 Windows
        # `D:\srv\lwa`；路径组件内部仍兼容混用分隔符。
        body = re.escape(old_clean[0]) + body
    elif drive_prefix:
        body = drive_prefix + r"[/\\]" + body
    return re.compile(r"(?<![\w.\-/\\])" + body + r"(?![\w.\-])")


def _iter_old_path_spans(text: str, old: str) -> list[tuple[int, int]]:
    """返回文本中所有命中完整路径边界的旧工作区前缀区间 ``(start, end)``。"""
    spans: list[tuple[int, int]] = []
    for match in _old_path_regex(old).finditer(text):
        start, end = match.span()
        rest = text[end:]
        if rest[:1] in ("/", "\\"):
            spans.append((start, end))
            continue
        quote_char = text[start - 1] if start > 0 and text[start - 1] in ('"', "'", "`") else None
        if quote_char is not None:
            # 引号包裹的路径（如 `"/opt/lwa 2"` 或 `"/opt/lwa copy/apps"`）只有在
            # 紧邻闭合引号或分隔符时才表示完整工作区根。
            if rest.startswith(quote_char):
                spans.append((start, end))
            continue
        if _UNQUOTED_SIBLING_SEGMENT_RE.match(rest):
            # 无引号文本中紧接含空格兄弟路径组件（如 `/opt/lwa 2/apps`）跳过；
            # 命令行参数 `--flag`、注释 `# ...`、后续键 `next=1` 等仍正常命中。
            continue
        spans.append((start, end))
    return spans


def _rewrite_obj(obj: Any, old: str, new: str, *, only_keys: bool) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            if only_keys and k in _MANIFEST_PATH_KEYS and isinstance(v, str):
                out[k] = _rewrite_str(v, old, new)
            else:
                out[k] = _rewrite_obj(v, old, new, only_keys=only_keys)
        return out
    if isinstance(obj, list):
        return [_rewrite_obj(x, old, new, only_keys=only_keys) for x in obj]
    return obj


def rewrite_manifest_paths(manifest_path: Path, old: str, new: str) -> bool:
    """结构化改写 manifest；返回是否有变更。"""
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    rewritten = _rewrite_obj(data, old, new, only_keys=True)
    # 清陈旧容器身份，便于 start 走 up -d（BUG-382）
    container = rewritten.get("container")
    if isinstance(container, dict) and container.get("containerId"):
        container["containerId"] = None
        container["imageId"] = None
    changed = rewritten != data
    # 评审-组6：返回真实变更标志（原恒 True 与 docstring 不符），死分支已删；
    # 容器身份清空也计为变更
    orig_container = data.get("container") or {}
    if orig_container.get("containerId") is not None:
        changed = True
    if changed:
        text = json.dumps(rewritten, ensure_ascii=False, indent=2) + "\n"
        tmp = manifest_path.with_suffix(".json.tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, manifest_path)
    return changed


def rewrite_registry_paths(db_path: Path, old: str, new: str) -> None:
    if not db_path.is_file():
        return
    if not old or old == new:
        return
    conn = sqlite3.connect(db_path)
    try:
        # BUG-473：可写 registry 连接统一开外键不变量（与 connect() 对齐），
        # 防止任何写入意外留下破坏引用完整性的行。
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        updates = (
            ("instances", ("app_path", "source_zip_path")),
            ("containers", ("compose_path", "dockerfile_path")),
            ("static_sites", ("gateway_config_path",)),
            ("builds", ("log_path", "config_snapshot")),
        )
        old_clean = old.rstrip("/\\") or old
        variants: list[str] = []
        for candidate in (old_clean, old_clean.replace("\\", "/"), old_clean.replace("/", "\\")):
            if candidate and candidate not in variants:
                variants.append(candidate)
        for table, cols in updates:
            for col in cols:
                # BUG-518/527：边界安全 + 幂等改写。用 substr 精确匹配正常化后的
                # 旧路径或 old/、old\ 前缀，避免 LIKE 把路径中的 _/% 当通配符，
                # 也覆盖尾斜杠与 /\ 混用。
                conditions: list[str] = []
                params: list[Any] = []
                for variant in variants:
                    prefix_len = len(variant) + 1
                    conditions.append(f"{col} = ?")
                    params.append(variant)
                    conditions.append(f"substr({col}, 1, ?) = ?")
                    params.extend((prefix_len, variant + "/"))
                    conditions.append(f"substr({col}, 1, ?) = ?")
                    params.extend((prefix_len, variant + "\\"))
                try:
                    rows = conn.execute(
                        f"SELECT rowid, {col} FROM {table} "
                        f"WHERE {col} IS NOT NULL AND (" + " OR ".join(conditions) + ")",
                        tuple(params),
                    ).fetchall()
                except sqlite3.Error:
                    continue
                for row in rows:
                    value = row[1]
                    if not isinstance(value, str) or not value:
                        continue
                    rewritten = _rewrite_text_paths(value, old, new)
                    if rewritten != value:
                        conn.execute(
                            f"UPDATE {table} SET {col}=? WHERE rowid=?",
                            (rewritten, row[0]),
                        )
        # 清空陈旧 container_id
        with contextlib.suppress(sqlite3.Error):
            conn.execute("UPDATE containers SET container_id=NULL, image_id=NULL")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _rewrite_text_paths(text: str, old: str, new: str) -> str:
    """边界安全地字面量替换文本中的工作区路径前缀（避免 /lwa 误伤 /lwa-backup）。"""
    if old == new or not old or not text:
        return text
    # M28：左/右均要求完整路径边界，按字面量拼接避免解释 new 中反斜杠；
    # 新路径按字面量保留，不能规范化掉其中的转义符或分隔符。
    spans = _iter_old_path_spans(text, old)
    if not spans:
        return text
    new_clean = new.rstrip("/\\") or new
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        parts.append(new_clean)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _contains_old_path(text: str, old: str) -> bool:
    """边界安全地判断文本是否仍含旧工作区路径（与 :func:`_rewrite_text_paths` 同口径）。

    BUG-519：裸 ``old in text`` 会把 ``old`` 为 ``new`` 前缀（``lwa→lwa2``）或兄弟
    目录（``/lwa-backup``）的情况误判为“仍含旧路径”，导致 verify 恒报失败。
    """
    if not old or not text:
        return False
    return bool(_iter_old_path_spans(text, old))


def rewrite_gateway_fragment_paths(workspace: Workspace, old: str, new: str) -> list[str]:
    """改写 static-gateway sites/aliases 片段内的绝对路径（BUG-404）。"""
    changed: list[str] = []
    for pattern in (
        "static-gateway/sites/*.conf",
        "static-gateway/aliases/*.conf",
    ):
        for path in workspace.root.glob(pattern):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            rewritten = _rewrite_text_paths(text, old, new)
            if rewritten != text:
                tmp = path.with_suffix(path.suffix + ".tmp")
                tmp.write_text(rewritten, encoding="utf-8")
                os.replace(tmp, path)
                changed.append(str(path.relative_to(workspace.root)))
    return changed


def rebind_workspace_paths(workspace: Workspace, old: str, new: str) -> list[str]:
    changed: list[str] = []
    if workspace.apps.is_dir():
        for mp in workspace.apps.glob("*/local-web.json"):
            rewrite_manifest_paths(mp, old, new)
            changed.append(str(mp.relative_to(workspace.root)))
    if workspace.db_path.is_file():
        rewrite_registry_paths(workspace.db_path, old, new)
        changed.append("registry/local-web.db")
    changed.extend(rewrite_gateway_fragment_paths(workspace, old, new))
    return changed


# ---- quiesce / move / regenerate / restore / verify ------------------------


@dataclass
class QuiesceResult:
    """停机结果（#53 / PLN-052 S1-05）。

    - ``actions``：动作清单（dry-run 与执行共用）；
    - ``errors``：各步骤抛出的异常，仅作留痕；是否真正停住以后置校验为准；
    - ``failures``：停机后仍在运行或无法确认已停止的对象。非空时迁移必须中止（D6）。
    """

    actions: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)


def _quiesce_step(result: QuiesceResult, label: str, fn: Callable[[], Any]) -> None:
    """执行一个停机步骤；布尔 False 视为终止失败，异常记入 ``errors`` 并告警。"""
    try:
        ok = fn()
    except Exception as exc:  # noqa: BLE001 — 每步独立，失败须可见
        msg = f"{label}：{exc}"
        result.errors.append(msg)
        log.warning("停机步骤异常（以后置校验为准）：%s", msg)
        return
    if ok is False:
        result.failures.append(f"{label}：终止失败")
        log.warning("停机步骤未成功终止：%s", label)


def _compose_down(workspace: Workspace, registry: Registry, iid: str) -> None:
    from local_webpage_access.docker_runtime import DockerRuntime
    from local_webpage_access.hosting import stop_or_abort

    DockerRuntime.ensure_available()
    # S2-01/#54：停机失败抛出 HostingError（经 _quiesce_step 记入 errors），
    # 且 S1-05 后置校验（container_id_strict）会把仍在运行/无法确认的对象计入
    # failures 阻断迁移——两处语义互补，不重复校验。
    stop_or_abort(
        DockerRuntime(workspace, registry),
        iid,
        purpose="迁移",
        only_if_running=False,
    )


def _service_pid_snapshot(workspace: Workspace) -> dict[str, int | None]:
    """停机前记录各服务状态文件中的 PID，供后置校验做归属三分（BUG-776）。"""
    from local_webpage_access import daemon, gateway_service, manager_service

    snapshot: dict[str, int | None] = {}
    for name, read in (
        ("daemon", daemon.read_state),
        ("manager", manager_service.read_state),
        ("gateway", gateway_service.read_state),
    ):
        state = read(workspace)
        snapshot[name] = state.pid if state else None
    return snapshot


def _pid_exit_state(workspace: Workspace, pid: int | None, *needles: str) -> str:
    """停机前 PID 的退出确认（BUG-776）：返回 ``exited`` / ``running`` /
    ``foreign``（明确属于其他进程）/ ``unknown``（命令行不可读，归属无法确认）。"""
    from local_webpage_access import daemon

    if not pid or not daemon.is_pid_alive(pid):
        return "exited"
    cmdline = daemon.read_pid_cmdline(pid)
    if cmdline is None:
        return "unknown"
    if all(not needle or needle in cmdline for needle in needles):
        return "running"
    return "foreign"


def _verify_quiesced(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    result: QuiesceResult,
    pids: dict[str, int | None] | None = None,
) -> None:
    """停机后置校验（#53）：所有带 compose 的实例与 daemon/manager/gateway 均已退出。

    无法确认状态（如 docker 查询失败/超时）同样计为失败，避免在不确定时迁移目录。
    进程退出以停机前 PID 快照的存活 + 工作区归属事实为准；已退出 / 明确属于其他
    进程 / 归属无法确认三者分开，归属无法确认按未退出阻断（BUG-776）；enabled/HTTP
    健康只作辅助信号，不得单独作为"已退出"的证据（BUG-763）。
    """
    from local_webpage_access import daemon, gateway_service, manager_service
    from local_webpage_access.docker_runtime import DockerRuntime

    for row in registry.list_instances():
        iid = row["id"]
        if not workspace.app_compose_path(iid).is_file():
            continue
        try:
            # BUG-764：严格查询——仅"查询成功且无运行容器"视为已停止；
            # 查询错误/超时/Compose 无法解析必须阻断迁移。
            still_up = DockerRuntime(workspace, registry).container_id_strict(iid)
        except Exception as exc:  # noqa: BLE001
            result.failures.append(f"实例 {iid}：无法确认已停止（{exc}）")
            continue
        if still_up:
            result.failures.append(f"实例 {iid}：容器仍在运行")

    if pids is None:
        pids = _service_pid_snapshot(workspace)

    checks = (
        (
            "daemon",
            ("local_webpage_access.daemon", str(workspace.root)),
            lambda: daemon.is_running(workspace),
        ),
        (
            "manager",
            ("local_webpage_access.manager_service", str(workspace.root)),
            lambda: manager_service.is_running(workspace, config),
        ),
        ("gateway", (str(workspace.root),), lambda: gateway_service.is_gateway_running(workspace, config)),
    )
    for name, needles, check in checks:
        try:
            kind = _pid_exit_state(workspace, pids.get(name), *needles)
            if kind == "unknown":
                result.failures.append(f"{name}：无法确认进程归属（命令行不可读），按未退出处理")
            elif kind == "running" or check():
                result.failures.append(f"{name} 仍在运行")
        except Exception as exc:  # noqa: BLE001
            result.failures.append(f"{name}：无法确认已停止（{exc}）")

    for failure in result.failures:
        log.warning("迁移停机后置校验未通过：%s", failure)


def quiesce_workspace(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    snapshot: MigrateSnapshot,
    *,
    dry_run: bool = False,
) -> QuiesceResult:
    """停业务实例、down 容器、停自启与 daemon/manager/gateway。不删 daemon-processed.json。

    #53 / S1-05：每一步独立执行，异常不再被 ``suppress`` 吞掉；执行结束后做后置校验，
    仍在运行或无法确认的对象进入 ``failures``，由调用方决定是否中止迁移。
    """
    result = QuiesceResult()
    from local_webpage_access.lifecycle import stop_instance_op

    for iid in snapshot.restore_instance_ids:
        result.actions.append(f"stop:{iid}")
        if dry_run:
            continue
        _quiesce_step(
            result,
            f"stop:{iid}",
            partial(stop_instance_op, workspace, config, registry, iid),
        )

    for iid in snapshot.restore_instance_ids:
        compose = workspace.app_compose_path(iid)
        if not compose.is_file():
            continue
        result.actions.append(f"compose_down:{iid}")
        if dry_run:
            continue
        _quiesce_step(
            result,
            f"compose_down:{iid}",
            partial(_compose_down, workspace, registry, iid),
        )

    # 评审-组6：动作清单须在 dry-run 下也完整（原三个 stop 只在执行分支里
    # append，预演计划漏列）；执行仍受 not dry_run 保护。
    result.actions.extend(
        ["autostart_disable", "stop:daemon", "stop:manager", "stop:gateway"]
    )
    if dry_run:
        return result

    from local_webpage_access import autostart as asm
    from local_webpage_access.daemon import stop_daemon
    from local_webpage_access.gateway_service import stop_gateway
    from local_webpage_access.manager_service import stop_manager

    pids = _service_pid_snapshot(workspace)

    _quiesce_step(result, "autostart_disable", partial(asm.disable, workspace, config))
    _quiesce_step(result, "stop:daemon", partial(stop_daemon, workspace))
    _quiesce_step(result, "stop:manager", partial(stop_manager, workspace))
    _quiesce_step(result, "stop:gateway", partial(stop_gateway, workspace, config))

    # 显式保留 daemon-processed.json
    processed = workspace.run / "daemon-processed.json"
    if processed.is_file():
        result.actions.append("keep:daemon-processed.json")

    _verify_quiesced(workspace, config, registry, result, pids)
    return result


def move_workspace_root(old: Path, new: Path) -> None:
    """同卷原子改名；跨设备抛 MigrateError。"""
    old_r = old.resolve()
    new_r = new.resolve()
    if new_r.exists():
        raise MigrateError(f"目标已存在：{new_r}")
    new_r.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(old_r, new_r)
    except OSError as exc:
        # EXDEV = cross-device
        if getattr(exc, "errno", None) == getattr(__import__("errno"), "EXDEV", 18):
            raise MigrateError(
                "跨文件系统改名不被 v1 支持；请同卷迁移或参见 DOC-081 人工流程"
            ) from exc
        raise MigrateError(f"工作区改名失败：{exc}") from exc


def regenerate_after_move(
    workspace: Workspace,
    config: Config,
    *,
    snapshot: MigrateSnapshot | None = None,
    moved_from: Path | None = None,
) -> list[str]:
    actions: list[str] = []
    # capability 缓存
    for name in (
        "capability-manager.json",
        "capability-daemon.json",
        "capability-gateway.json",
    ):
        p = workspace.run / name
        if p.is_file():
            p.unlink()
            actions.append(f"rm:{name}")

    installed = list((snapshot or MigrateSnapshot()).autostart_installed)
    if moved_from is None and snapshot is not None and snapshot.workspace_root:
        moved_from = Path(snapshot.workspace_root)
    if installed:
        try:
            from local_webpage_access import autostart as asm

            # 仅当迁前已装过对应单元时才 repair；with_caddy 跟快照走（BUG-388）
            asm.repair(
                workspace,
                config,
                with_caddy="gateway" in installed,
                moved_from=moved_from,
            )
            actions.append("autostart_repair")
        except Exception as exc:  # noqa: BLE001
            log.warning("autostart repair 失败：%s", exc)
            actions.append(f"autostart_repair_failed:{exc}")
    else:
        actions.append("autostart_skipped")

    try:
        from local_webpage_access.static_gateway import StaticGateway

        gw = StaticGateway(workspace, config)
        gw._sync_main_config()  # noqa: SLF001 — 生成器重生主 Caddyfile
        actions.append("caddy_sync_main")
        try:
            from local_webpage_access.visibility_routes import refresh_workspace_route_manifest

            reg_doc = Registry(workspace.db_path)
            if getattr(config, "visibility", None) is not None and workspace.db_path.is_file():
                reg_doc.open()
                try:
                    plan = refresh_workspace_route_manifest(workspace, config, reg_doc)
                    if plan is not None and moved_from is not None:
                        from local_webpage_access.visibility_apply import (
                            rebase_apply_state_after_move,
                        )

                        rebased = rebase_apply_state_after_move(
                            workspace,
                            plan,
                            old_root=str(moved_from),
                            new_root=str(workspace.root),
                        )
                        if rebased:
                            actions.append("visibility_apply_state_rebased")
                finally:
                    reg_doc.close()
        except Exception as exc:  # noqa: BLE001
            actions.append(f"manifest_sync_failed:{exc}")
    except Exception as exc:  # noqa: BLE001
        log.warning("Caddy 主配置重生失败：%s", exc)
        actions.append(f"caddy_sync_failed:{exc}")

    return actions


def restore_instances(
    workspace: Workspace,
    config: Config,
    registry: Registry,
    snapshot: MigrateSnapshot,
) -> list[str]:
    started: list[str] = []
    # 跨机恢复：主机身份变化时为仍存活的实例生成新身份与新授权上下文，
    # 不复活旧主机上的公开授权（由后续启动前核对/暂停兜底）。
    try:
        from local_webpage_access.visibility_store import (
            get_instance_state,
            get_workspace_host_identity,
            current_host_identity,
        )

        stored_host = get_workspace_host_identity(registry)
        live_host = current_host_identity()
        if stored_host is not None and stored_host != live_host:
            from local_webpage_access.visibility_service import (
                create_restored_authorization_context,
            )

            rows = registry._fetchall(
                "SELECT instance_id FROM visibility_identities WHERE state = 'active'"
            )
            for row in rows:
                iid = str(row["instance_id"])
                state = get_instance_state(registry, iid) or {}
                create_restored_authorization_context(
                    registry,
                    iid,
                    source_identity=state.get("source_identity"),
                    default_private=list(state.get("private_scope") or []),
                    workspace_id=state.get("workspace_id"),
                    host_identity=live_host,
                    stored_host_identity=stored_host,
                )
    except Exception as exc:  # noqa: BLE001 — 记录并继续由启动前核对暂停旧公网
        log.warning("跨机恢复授权上下文处理失败：%s", exc)
    try:
        from local_webpage_access import autostart as asm

        if snapshot.autostart_installed:
            with contextlib.suppress(Exception):
                # BUG-1023：repair 会保留并停用配置已关闭的旧单元；全局 enable
                # 会把它们重新加载。只恢复快照中仍获配置允许、且明确自有的单元。
                targets = set(asm.select_services(
                    config, with_caddy="gateway" in snapshot.autostart_installed
                ))
                services = [
                    name for name in asm.owned_services(workspace)
                    if name in targets and name in snapshot.autostart_installed
                ]
                if services:
                    asm.enable(workspace, config, services=services)
        else:
            # 未装自启：按迁前控制面运行态拉回 detached 进程（BUG-395）
            for name in snapshot.control_plane_running:
                try:
                    if name == "daemon":
                        from local_webpage_access.daemon import start_daemon

                        start_daemon(workspace, config)
                    elif name == "manager":
                        from local_webpage_access.manager_service import (
                            maybe_start_manager,
                        )

                        maybe_start_manager(workspace, config)
                except Exception as exc:  # noqa: BLE001
                    log.warning("恢复 detached %s 失败：%s", name, exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("autostart/控制面恢复失败：%s", exc)

    if config.staticGateway == "caddy" or "gateway" in snapshot.control_plane_running:
        try:
            from local_webpage_access.gateway_service import maybe_start_gateway

            maybe_start_gateway(workspace, config)
        except Exception as exc:  # noqa: BLE001
            log.warning("gateway 启动失败：%s", exc)

    from local_webpage_access.lifecycle import start_instance

    for iid in snapshot.restore_instance_ids:
        try:
            start_instance(workspace, config, registry, iid)
            started.append(iid)
        except Exception as exc:  # noqa: BLE001
            log.error("恢复实例 %s 失败：%s", iid, exc)
            raise MigrateError(
                f"恢复实例 {iid} 失败：{exc}；可 lwa start / rebuild 后 "
                "lwa workspace relocate --verify"
            ) from exc
    return started


def verify_migrate(
    workspace: Workspace,
    old: str,
    new: str,
    snapshot: MigrateSnapshot,
) -> tuple[bool, list[str]]:
    notes: list[str] = []
    ok = True
    root = str(workspace.root.resolve())
    if root != str(Path(new).resolve()):
        notes.append(f"当前工作区根 {root} ≠ 期望 {new}")
        ok = False
    vis_block = _visibility_migration_block_reason(workspace)
    if vis_block:
        notes.append(vis_block)
        ok = False

    # 关键配置不应再含 OLD（日志除外）；含 sites/aliases 与可见范围 apply state
    for pattern in (
        "apps/*/local-web.json",
        "static-gateway/Caddyfile",
        "static-gateway/sites/*.conf",
        "static-gateway/aliases/*.conf",
        "static-gateway/visibility-routes.json",
        "run/visibility-gateway-state.json",
    ):
        for path in workspace.root.glob(pattern):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if _contains_old_path(text, old):
                notes.append(f"仍含旧路径：{path.relative_to(workspace.root)}")
                ok = False

    # pageviews 不翻倍
    try:
        from local_webpage_access.pageviews import PageviewStore

        store = PageviewStore.for_workspace(workspace)
        try:
            summary = store.summary()
            for iid, base in snapshot.pageview_hits.items():
                cur = int((summary.get(iid) or {}).get("hits") or 0)
                # 允许少量新流量；禁止接近翻倍
                if base > 0 and cur > max(base * 1.05 + 20, base + 20):
                    notes.append(f"pageviews[{iid}] 异常增长：基线 {base} → {cur}")
                    ok = False
        finally:
            store.close()
    except Exception as exc:  # noqa: BLE001
        notes.append(f"pageviews 对账跳过：{exc}")

    processed = workspace.run / "daemon-processed.json"
    if not processed.exists():
        # 不一定必须存在；仅当备份时有才警告——此处只记录提示
        notes.append("info: daemon-processed.json 当前不存在（若迁前也没有则正常）")

    if snapshot.control_plane_running and not snapshot.autostart_installed:
        notes.append(
            "info: 迁前控制面为 detached 运行（"
            + ",".join(snapshot.control_plane_running)
            + "）；已尝试拉回，请用 lwa daemon/manager/gateway status 确认"
        )

    try:
        from local_webpage_access import autostart as asm

        report = asm.run_check(workspace, load_config(workspace))
        if getattr(report, "overall", "") == "fail":
            notes.append("autostart check 存在 fail 项")
            # 不强制 ok=False：单元可能尚未 enable
    except Exception as exc:  # noqa: BLE001
        notes.append(f"autostart check 跳过：{exc}")

    return ok, notes


# ---- orchestration ---------------------------------------------------------


def run_migrate(
    old: Path,
    new: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,  # noqa: ARG001 — CLI 层处理确认
    snapshot_out: Path | None = None,
    resume: bool = False,
    verify_only: bool = False,
    rollback: bool = False,
    force_quiesce: bool = False,
) -> MigrateResult:
    """执行或预演工作区迁移。

    ``force_quiesce``（D6）：停机后置校验未通过时仍强行继续。默认 False，此时迁移中止，
    journal 停在 QUIESCE 阶段，修复后可 ``--resume``。
    """
    if verify_only:
        ws = Workspace(old if (old / "local-web.yml").is_file() else new)
        if not (ws.root / "local-web.yml").is_file():
            # 尝试 new
            ws = Workspace(new)
        journal = read_journal(ws) or {}
        snap_data = journal.get("snapshot") or {}
        snapshot = MigrateSnapshot.from_dict(snap_data) if snap_data else MigrateSnapshot()
        old_s = str(journal.get("old") or old)
        new_s = str(journal.get("new") or ws.root)
        vok, notes = verify_migrate(ws, old_s, new_s, snapshot)
        return MigrateResult(
            ok=vok,
            old=old_s,
            new=new_s,
            phase=MigratePhase.VERIFY.value,
            snapshot=snapshot,
            verify_ok=vok,
            verify_notes=notes,
        )

    if rollback:
        # 与正向迁移共用锁，避免与并发 relocate 互踩（BUG-396）
        old_r, new_r = old.resolve(), new.resolve()
        lock_ws = Workspace(new_r) if (new_r / "local-web.yml").is_file() else Workspace(old_r)
        if not lock_ws.root.exists():
            raise MigrateError("回滚目标工作区不存在")
        with migrate_lock(lock_ws):
            from local_webpage_access.visibility_service import visibility_operation_lock

            with visibility_operation_lock(lock_ws):
                return _rollback_migrate(old, new, force_quiesce=force_quiesce)

    old_r = old.resolve()
    new_r = new.resolve()
    preflight = preflight_migrate(old_r, new_r)
    planned = [
        "preflight",
        "backup",
        "quiesce",
        "move",
        "rebind",
        "regenerate",
        "restore",
        "verify",
        "complete",
    ]

    if dry_run:
        actions = list(planned)
        if preflight.ok:
            try:
                ws = Workspace(old_r)
                # 零副作用：只读打开；registry 不存在则跳过采样（BUG-394）
                if not ws.db_path.is_file():
                    actions.append("snapshot_preview_skipped:no_registry")
                else:
                    reg = Registry(ws.db_path)
                    reg.open_readonly(immutable=True)
                    try:
                        snap = capture_snapshot(ws, reg, read_only=True)
                        preview = quiesce_workspace(ws, load_config(ws), reg, snap, dry_run=True)
                        actions.extend(preview.actions)
                    finally:
                        reg.close()
            except Exception as exc:  # noqa: BLE001
                actions.append(f"snapshot_preview_failed:{exc}")
        return MigrateResult(
            ok=preflight.ok,
            dry_run=True,
            old=preflight.old,
            new=preflight.new,
            phase=MigratePhase.PREFLIGHT.value,
            preflight=preflight,
            planned_actions=actions,
            error=None if preflight.ok else "; ".join(i.message for i in preflight.blocking),
        )

    if not preflight.ok and not resume:
        return MigrateResult(
            ok=False,
            old=preflight.old,
            new=preflight.new,
            phase=MigratePhase.PREFLIGHT.value,
            preflight=preflight,
            error="; ".join(i.message for i in preflight.blocking),
        )

    # 真实执行：锁在旧工作区上获取；move 后 journal 跟到新路径
    ws = Workspace(old_r)
    if resume:
        # journal 可能已在 new
        if (new_r / "run" / JOURNAL_NAME).is_file():
            ws = Workspace(new_r)
        elif not (old_r / "local-web.yml").is_file() and (new_r / "local-web.yml").is_file():
            ws = Workspace(new_r)

    lock_ws = ws if ws.root.exists() else Workspace(old_r)
    from local_webpage_access.visibility_service import visibility_operation_lock

    with migrate_lock(lock_ws) as lock_holder, visibility_operation_lock(lock_ws):
        # 评审-组6：rollback 把目录搬回 OLD 后，锁释放路径也要跟回 OLD
        def callback(old_ws):
            lock_holder.__setitem__(0, lock_path(Workspace(old_ws)))

        _rollback_lock_moved_cb.append(callback)
        try:
            return _run_migrate_locked(
                old_r,
                new_r,
                preflight=preflight,
                resume=resume,
                snapshot_out=snapshot_out,
                lock_holder=lock_holder,
                force_quiesce=force_quiesce,
            )
        finally:
            with contextlib.suppress(ValueError):
                _rollback_lock_moved_cb.remove(callback)


def _run_migrate_locked(
    old_r: Path,
    new_r: Path,
    *,
    preflight: PreflightReport,
    resume: bool,
    snapshot_out: Path | None,
    lock_holder: list[Path],
    force_quiesce: bool = False,
) -> MigrateResult:
    ws = Workspace(old_r)
    journal = read_journal(ws) if (ws.run / JOURNAL_NAME).is_file() else None
    if resume and journal is None and (new_r / "run" / JOURNAL_NAME).is_file():
        ws = Workspace(new_r)
        journal = read_journal(ws)
        lock_holder[0] = lock_path(ws)

    phase = (journal or {}).get("phase", MigratePhase.PREFLIGHT.value)
    snapshot = MigrateSnapshot.from_dict((journal or {}).get("snapshot") or {})
    backup_dir = (journal or {}).get("backup_dir")
    reg: Registry | None = None

    def _save(p: str, **extra: Any) -> None:
        nonlocal journal
        data = {
            "phase": p,
            "old": str(old_r),
            "new": str(new_r),
            "snapshot": snapshot.to_dict(),
            "backup_dir": backup_dir,
            **extra,
        }
        write_journal(ws, data)
        journal = data

    try:
        # PREFLIGHT
        if not resume or phase in (MigratePhase.PREFLIGHT.value, None):
            if not preflight.ok:
                raise MigrateError("; ".join(i.message for i in preflight.blocking))
            ws.run.mkdir(parents=True, exist_ok=True)
            _save(MigratePhase.PREFLIGHT.value)
            phase = MigratePhase.BACKUP.value

        # resume 时若已过 move，ws 已在 new；否则仍在 old
        if resume and phase in (
            MigratePhase.REBIND.value,
            MigratePhase.REGENERATE.value,
            MigratePhase.RESTORE.value,
            MigratePhase.VERIFY.value,
            MigratePhase.COMPLETE.value,
        ):
            if (new_r / "local-web.yml").is_file():
                ws = Workspace(new_r)
                lock_holder[0] = lock_path(ws)

        config = load_config(ws)
        reg = Registry(ws.db_path)
        reg.open()

        # BUG-519：resume 且 journal 已是 complete 时，禁止把 verify_ok 默认成 True。
        # 首次 verify 失败仍会把 phase 写成 complete；COMPLETE 写入若丢掉
        # verify_ok，resume 会直接报成功。缺字段或明确失败时重新验收。
        if resume and phase == MigratePhase.COMPLETE.value:
            stored_ok = (journal or {}).get("verify_ok")
            stored_notes = list((journal or {}).get("verify_notes") or [])
            resume_started = list((journal or {}).get("restored_ids") or [])
            if stored_ok is True:
                resume_verify_ok, resume_verify_notes = True, stored_notes
            else:
                resume_verify_ok, resume_verify_notes = verify_migrate(
                    ws, str(old_r), str(new_r), snapshot
                )
            if resume_verify_ok:
                # BUG-855：默认工作区文件写入失败不得中断 journal 收尾——
                # 迁移物理上已完成，降级为提示（回滚分支仍保持硬失败语义）。
                try:
                    rebind_saved_default_workspace(old_r, new_r)
                except OSError as exc:
                    log.warning(
                        "迁移完成，但默认工作区同步失败：%s；请执行 lwa workspace use %s",
                        exc,
                        new_r,
                    )
                    resume_verify_notes = [
                        *resume_verify_notes,
                        f"默认工作区同步失败：{exc}（请执行 lwa workspace use {new_r}）",
                    ]
            _save(
                MigratePhase.COMPLETE.value,
                completed_at=now_iso(),
                verify_ok=resume_verify_ok,
                verify_notes=resume_verify_notes,
                restored_ids=resume_started,
                failures=[] if resume_verify_ok else list(resume_verify_notes),
                resume_from=None if resume_verify_ok else "verify",
            )
            return MigrateResult(
                ok=resume_verify_ok,
                old=str(old_r),
                new=str(new_r),
                phase=MigratePhase.COMPLETE.value,
                preflight=preflight,
                snapshot=snapshot,
                started=resume_started,
                verify_ok=resume_verify_ok,
                verify_notes=resume_verify_notes,
                failures=[] if resume_verify_ok else list(resume_verify_notes),
                resume_from=None if resume_verify_ok else "verify",
            )

        # BACKUP
        if phase == MigratePhase.BACKUP.value:
            # resume：仅当 journal 已有真正采集过的快照时复用（captured_at 非空），
            # 避免 PREFLIGHT 写入的空 snapshot={} 导致跳过采样（BUG-387）
            prior = (journal or {}).get("snapshot") if resume else None
            prior_ok = isinstance(prior, dict) and bool(str(prior.get("captured_at") or "").strip())
            if prior_ok:
                snapshot = MigrateSnapshot.from_dict(prior)  # type: ignore[arg-type]
                if not backup_dir:
                    backup_dir = (journal or {}).get("backup_dir")
            else:
                snapshot = capture_snapshot(ws, reg)
                bdir = write_backup(ws, snapshot)
                backup_dir = str(bdir)
                if snapshot_out is not None:
                    snapshot_out.parent.mkdir(parents=True, exist_ok=True)
                    _atomic_write_json(snapshot_out, snapshot.to_dict())
            _save(MigratePhase.BACKUP.value)
            phase = MigratePhase.QUIESCE.value

        # QUIESCE
        if phase == MigratePhase.QUIESCE.value:
            quiesced = quiesce_workspace(ws, config, reg, snapshot, dry_run=False)
            if quiesced.failures and not force_quiesce:
                # D6（#53）：未停住就 rename 会搬走仍在写入的数据。journal 停在 QUIESCE
                # 阶段，修复后 --resume 从停机重试；--force-quiesce 可显式越过。
                raise MigrateError(
                    "迁移前停机未完成，已中止（journal 已保留，修复后可 --resume；"
                    "或显式使用 --force-quiesce 越过）：" + "；".join(quiesced.failures),
                    code="MIGRATE_QUIESCE_INCOMPLETE",
                )
            _save(
                MigratePhase.QUIESCE.value,
                quiesce_actions=quiesced.actions,
                quiesce_failures=quiesced.failures,
            )
            phase = MigratePhase.MOVE.value

        # MOVE
        if phase == MigratePhase.MOVE.value:
            if not (new_r / "local-web.yml").is_file():
                if resume:
                    # BUG-777：journal 停在 move（rename 前中断/失败）后旧目录服务
                    # 可能已恢复；实际搬移前重新停机并后置校验，遵循同一 force 契约。
                    requiesced = quiesce_workspace(ws, config, reg, snapshot, dry_run=False)
                    if requiesced.failures and not force_quiesce:
                        raise MigrateError(
                            "迁移前停机未完成，已中止（journal 已保留，修复后可 --resume；"
                            "或显式使用 --force-quiesce 越过）：" + "；".join(requiesced.failures),
                            code="MIGRATE_QUIESCE_INCOMPLETE",
                        )
                _save(MigratePhase.MOVE.value, moving=True)
                move_workspace_root(old_r, new_r)
            ws = Workspace(new_r)
            lock_holder[0] = lock_path(ws)
            # backup_dir 随目录树搬到 NEW，刷新 journal 内绝对路径（BUG-393）
            if backup_dir:
                old_s = str(old_r)
                if (
                    backup_dir == old_s
                    or backup_dir.startswith(old_s + os.sep)
                    or backup_dir.startswith(old_s + "/")
                ):
                    backup_dir = str(new_r) + backup_dir[len(old_s) :]
            config = load_config(ws)
            reg.close()
            reg = Registry(ws.db_path)
            reg.open()
            _save(MigratePhase.MOVE.value, moved_at=now_iso())
            phase = MigratePhase.REBIND.value

        # REBIND
        if phase == MigratePhase.REBIND.value:
            changed = rebind_workspace_paths(ws, str(old_r), str(new_r))
            _save(MigratePhase.REBIND.value, rewritten=changed)
            phase = MigratePhase.REGENERATE.value

        # REGENERATE
        if phase == MigratePhase.REGENERATE.value:
            # 跨机复制/改名后的工作区在重新生成主 Caddyfile 之前先核对主机身份；
            # 主机变化时暂停旧公网并撤回路由，避免旧监听在重组配置时被重新带入。
            try:
                from local_webpage_access.visibility_runtime import uses_visibility_model
                from local_webpage_access.visibility_service import verify_workspace_host

                if uses_visibility_model(config):
                    verify_workspace_host(
                        reg, workspace=ws, config=config, withdraw_routes=True
                    )
            except Exception as exc:  # noqa: BLE001
                log.warning("工作区迁移主机身份核对失败：%s", exc)
            actions = regenerate_after_move(
                ws, config, snapshot=snapshot, moved_from=old_r
            )
            critical_failures = [
                action
                for action in actions
                if action.startswith(
                    ("caddy_sync_failed:", "manifest_sync_failed:", "autostart_repair_failed:")
                )
            ]
            if critical_failures:
                _save(
                    MigratePhase.REGENERATE.value,
                    regenerate_actions=actions,
                    failures=critical_failures,
                    resume_from=MigratePhase.REGENERATE.value,
                )
                raise MigrateError(
                    "工作区路径再生成失败：" + "；".join(critical_failures)
                )
            _save(MigratePhase.REGENERATE.value, regenerate_actions=actions)
            phase = MigratePhase.RESTORE.value

        # RESTORE
        started: list[str] = []
        if phase == MigratePhase.RESTORE.value:
            started = restore_instances(ws, config, reg, snapshot)
            _save(MigratePhase.RESTORE.value, restored_ids=started)
            phase = MigratePhase.VERIFY.value
        else:
            started = list((journal or {}).get("restored_ids") or [])

        # VERIFY
        verify_ok = True
        verify_notes: list[str] = []
        if phase == MigratePhase.VERIFY.value:
            verify_ok, verify_notes = verify_migrate(ws, str(old_r), str(new_r), snapshot)
            _save(
                MigratePhase.VERIFY.value,
                verify_ok=verify_ok,
                verify_notes=verify_notes,
            )
            phase = MigratePhase.COMPLETE.value

        # COMPLETE（必须带上 verify_ok，避免 resume 丢失验收结果）
        if verify_ok:
            # BUG-855：同 resume 分支——同步失败降级为 notes 提示，journal 照常落盘。
            try:
                rebind_saved_default_workspace(old_r, new_r)
            except OSError as exc:
                log.warning(
                    "迁移完成，但默认工作区同步失败：%s；请执行 lwa workspace use %s",
                    exc,
                    new_r,
                )
                verify_notes = [
                    *verify_notes,
                    f"默认工作区同步失败：{exc}（请执行 lwa workspace use {new_r}）",
                ]
        _save(
            MigratePhase.COMPLETE.value,
            completed_at=now_iso(),
            verify_ok=verify_ok,
            verify_notes=verify_notes,
            restored_ids=started,
            failures=[] if verify_ok else list(verify_notes),
            resume_from=None if verify_ok else "verify",
        )
        return MigrateResult(
            ok=verify_ok,
            old=str(old_r),
            new=str(new_r),
            phase=MigratePhase.COMPLETE.value,
            preflight=preflight,
            snapshot=snapshot,
            started=started,
            verify_ok=verify_ok,
            verify_notes=verify_notes,
            failures=[] if verify_ok else list(verify_notes),
            resume_from=None if verify_ok else "verify",
        )
    except Exception as exc:
        err = str(exc)
        prior_failures = list((journal or {}).get("failures") or [])
        current_failure = f"{phase}: {err}"
        failures = list(dict.fromkeys([*prior_failures, current_failure]))
        # M28：新异常发生在当前阶段，resume_from 不得沿用旧阶段遗留值。
        resume_from = phase
        with contextlib.suppress(Exception):
            write_journal(
                ws,
                {
                    "phase": phase,
                    "old": str(old_r),
                    "new": str(new_r),
                    "snapshot": snapshot.to_dict(),
                    "backup_dir": backup_dir,
                    "error": err,
                    "failures": failures,
                    "resume_from": resume_from,
                },
            )
        return MigrateResult(
            ok=False,
            old=str(old_r),
            new=str(new_r),
            phase=phase,
            preflight=preflight,
            snapshot=snapshot,
            error=err,
            failures=failures,
            resume_from=resume_from,
        )
    except KeyboardInterrupt:
        # Ctrl-C 不是 Exception；必须落盘 journal 才能 --resume（BUG-387）
        with contextlib.suppress(Exception):
            write_journal(
                ws,
                {
                    "phase": phase,
                    "old": str(old_r),
                    "new": str(new_r),
                    "snapshot": snapshot.to_dict(),
                    "backup_dir": backup_dir,
                    "error": "KeyboardInterrupt",
                },
            )
        raise
    finally:
        if reg is not None:
            with contextlib.suppress(Exception):
                reg.close()



# 评审-组6：_rollback_migrate 无 lock_holder 引用，用模块级回调通知路径变化
_rollback_lock_moved_cb: list = []


def _rollback_notify_lock_moved(old: Path) -> None:
    for cb in _rollback_lock_moved_cb:
        with contextlib.suppress(Exception):
            cb(old)

def _rollback_migrate(old: Path, new: Path, *, force_quiesce: bool = False) -> MigrateResult:
    """v1 回滚：rename 回 OLD，并反向改写路径 / 重生配置（BUG-386）。

    回滚搬移前与正向迁移共用同一停机安全门（BUG-765）：停机失败或无法确认
    时保持 journal 与可恢复现场并中止，只有显式 ``force_quiesce`` 才继续搬移。
    """
    old_r, new_r = old.resolve(), new.resolve()
    ws_new = Workspace(new_r) if (new_r / "local-web.yml").is_file() else None
    journal = read_journal(ws_new) if ws_new else None
    if journal is None and (old_r / "run" / JOURNAL_NAME).is_file():
        journal = read_journal(Workspace(old_r))

    if not journal:
        raise MigrateError("无迁移 journal，无法自动回滚；请见 docs/workspace-rename.md")

    j_old = Path(str(journal.get("old") or old_r))
    j_new = Path(str(journal.get("new") or new_r))
    snap = MigrateSnapshot.from_dict(journal.get("snapshot") or {})
    notes: list[str] = []
    failures: list[str] = []
    resume_from: str | None = None
    forced_failures: list[str] = []
    if j_new.exists() and not j_old.exists():
        # quiesce on new then rename back；停机未确认成功时中止搬移（BUG-765）
        stopped: QuiesceResult | None = None
        try:
            ws = Workspace(j_new)
            config = load_config(ws)
            reg = Registry(ws.db_path)
            reg.open()
            try:
                stopped = quiesce_workspace(ws, config, reg, snap, dry_run=False)
            finally:
                reg.close()
        except Exception as exc:  # noqa: BLE001
            if not force_quiesce:
                raise MigrateError(
                    "回滚前停机未完成，已中止搬移（journal 与现场已保留，"
                    f"显式使用 --force-quiesce 可越过）：{exc}",
                    code="MIGRATE_QUIESCE_INCOMPLETE",
                ) from exc
            log.warning("回滚前停服失败（--force-quiesce 越过）：%s", exc)
            forced_failures.append(f"quiesce: {exc}")
        if stopped is not None and stopped.failures:
            if not force_quiesce:
                raise MigrateError(
                    "回滚前停机未完成，已中止搬移（journal 与现场已保留，"
                    "显式使用 --force-quiesce 可越过）：" + "；".join(stopped.failures),
                    code="MIGRATE_QUIESCE_INCOMPLETE",
                )
            log.warning("回滚前停服未完成（--force-quiesce 越过）：%s", "；".join(stopped.failures))
            forced_failures.append("quiesce: " + "；".join(stopped.failures))
        if forced_failures:
            notes.extend(f"强制越过非关键失败：{item}" for item in forced_failures)
        move_workspace_root(j_new, j_old)
        # 评审-组6：目录树已搬回 OLD，锁文件随之回到 OLD/run/；通知外层
        # migrate_lock 的 finally 按 OLD 路径释放（原按 NEW 删、静默失败留残留）
        _rollback_notify_lock_moved(j_old)

        # 反向改写：NEW → OLD（REBIND 的逆操作）
        ws = Workspace(j_old)
        try:
            changed = rebind_workspace_paths(ws, str(j_new), str(j_old))
            notes.append(f"已反向改写 {len(changed)} 处路径")
        except Exception as exc:  # noqa: BLE001
            log.warning("回滚反向改写失败：%s", exc)
            notes.append(f"反向改写失败：{exc}")
            failures.append(f"rebind: {exc}")
            resume_from = resume_from or "rebind"

        config = load_config(ws)
        try:
            regen = regenerate_after_move(
                ws, config, snapshot=snap, moved_from=j_new
            )
            notes.append(f"regenerate: {', '.join(regen) or 'ok'}")
            regen_failed = [
                action
                for action in regen
                if action.startswith(("caddy_sync_failed:", "manifest_sync_failed:"))
            ]
            if regen_failed:
                failures.extend(f"regenerate: {item}" for item in regen_failed)
                resume_from = resume_from or "regenerate"
        except Exception as exc:  # noqa: BLE001
            log.warning("回滚 regenerate 失败：%s", exc)
            notes.append(f"regenerate 失败：{exc}")
            failures.append(f"regenerate: {exc}")
            resume_from = resume_from or "regenerate"

        started: list[str] = []
        reg = Registry(ws.db_path)
        reg.open()
        try:
            started = restore_instances(ws, config, reg, snap)
        except Exception as exc:  # noqa: BLE001
            log.warning("回滚后恢复实例失败：%s", exc)
            notes.append(f"恢复实例失败：{exc}")
            failures.append(f"restore: {exc}")
            resume_from = resume_from or "restore"
        finally:
            reg.close()

        try:
            rebind_saved_default_workspace(j_new, j_old)
        except OSError as exc:
            failures.append(f"default_workspace: {exc}")
            resume_from = resume_from or "default_workspace"
            with contextlib.suppress(Exception):
                write_journal(
                    ws,
                    {
                        "phase": "rollback",
                        "old": str(j_new),
                        "new": str(j_old),
                        "snapshot": snap.to_dict(),
                        "rolled_back_at": now_iso(),
                        "failures": failures,
                        "resume_from": resume_from,
                        "forced_failures": forced_failures,
                    },
                )
            raise MigrateError(
                f"工作区已回滚到 {j_old}，但默认工作区同步失败：{exc}。"
                f"请执行 lwa workspace use {j_old} 更新默认值。"
            ) from exc

        with contextlib.suppress(Exception):
            write_journal(
                ws,
                {
                    "phase": "rollback",
                    "old": str(j_new),
                    "new": str(j_old),
                    "snapshot": snap.to_dict(),
                    "rolled_back_at": now_iso(),
                    "ok": not failures,
                    "failures": failures,
                    "resume_from": resume_from,
                    "forced_failures": forced_failures,
                },
            )

        notes.insert(0, "已将工作区 rename 回旧路径并反向改写配置")
        return MigrateResult(
            ok=not failures,
            old=str(j_new),
            new=str(j_old),
            phase="rollback",
            snapshot=snap,
            started=started,
            verify_notes=notes,
            error="；".join(failures) or None,
            failures=failures,
            resume_from=resume_from,
        )
    raise MigrateError("自动回滚条件不满足（需 NEW 在、OLD 不在）；请按 DOC-081 人工回滚")


__all__ = [
    "JOURNAL_NAME",
    "MigrateIssue",
    "MigratePhase",
    "MigrateResult",
    "MigrateSnapshot",
    "PreflightReport",
    "assert_phase_transition",
    "capture_snapshot",
    "journal_path",
    "migrate_lock",
    "move_workspace_root",
    "next_phase",
    "preflight_migrate",
    "QuiesceResult",
    "quiesce_workspace",
    "read_journal",
    "rebind_workspace_paths",
    "regenerate_after_move",
    "restore_instances",
    "rewrite_gateway_fragment_paths",
    "rewrite_manifest_paths",
    "rewrite_registry_paths",
    "run_migrate",
    "verify_migrate",
    "write_backup",
    "write_journal",
]
