"""W09：旧工作区全量升级、重建/迁移清单、整体切换与整套恢复。

区别于 workspace_migrate 目录搬迁：这里负责旧可见范围模型到 v1 新模型的整体切换。
预览严格只读（不迁移 schema、不刷新、不写配置、不重载、不创建授权）；切换必须先
停旧并保存一致快照，旧 0.0.0.0 与公网链接绝不自动转换为新授权。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Callable

from local_webpage_access.config import load_config
from local_webpage_access.logging import now_iso
from local_webpage_access.visibility_service import operation_locked
from local_webpage_access.visibility_policy import (
    WorkspaceVisibilityPolicy,
    digest_payload,
)
from local_webpage_access.visibility_store import (
    MIGRATION_STATE_KEY,
    classify_workspace,
    create_operation,
    ensure_instance_identity,
    source_identity_for,
)

JOURNAL_FILENAME = "visibility-migration-journal.json"
SNAPSHOT_DIR = "visibility-migration-snapshot"
EXECUTION_UNRESOLVED = frozenset({"in_progress", "failed", "recovery_required", "rolled_back_pending"})


class MigrationError(ValueError):
    """迁移预览/切换/恢复被阻断。"""

    def __init__(self, message: str, *, code: str = "migration_blocked") -> None:
        super().__init__(message)
        self.code = code


def journal_path(workspace: Any) -> Path:
    root = Path(getattr(workspace, "root", workspace))
    return root / "run" / JOURNAL_FILENAME


def snapshot_dir(workspace: Any) -> Path:
    root = Path(getattr(workspace, "root", workspace))
    return root / "run" / SNAPSHOT_DIR


def read_journal(workspace: Any) -> dict[str, Any] | None:
    path = journal_path(workspace)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _write_journal(workspace: Any, payload: dict[str, Any]) -> None:
    path = journal_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _db_schema_version(db_path: Path) -> int | None:
    if not db_path.is_file():
        return None
    try:
        from urllib.parse import quote

        conn = sqlite3.connect(
            f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=2.0
        )
        try:
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _wal_active(workspace: Any) -> bool:
    db = Path(workspace.db_path)
    for suffix in ("-wal", "-journal"):
        side = db.with_name(db.name + suffix)
        with contextlib.suppress(OSError):
            if side.is_file() and side.stat().st_size > 0:
                return True
    return False


def _tree_fingerprint(workspace: Any) -> str:
    root = Path(workspace.root)
    h = hashlib.sha256()
    paths: list[Path] = []
    for candidate in (
        Path(workspace.config_path),
        Path(workspace.db_path),
    ):
        if candidate.is_file():
            paths.append(candidate)
    apps_dir = Path(workspace.apps)
    if apps_dir.is_dir():
        for manifest in sorted(apps_dir.glob("*/local-web.json")):
            paths.append(manifest)
    gw = Path(workspace.static_gateway)
    if gw.is_dir():
        for path in sorted(gw.rglob("*")):
            if path.is_file() and path.name != "visibility-routes.json":
                paths.append(path)
    for path in sorted(set(paths)):
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            pass
        h.update(b"\1")
    return h.hexdigest()


def _read_old_config(workspace: Any) -> dict[str, Any]:
    import yaml

    try:
        raw = yaml.safe_load(Path(workspace.config_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _old_instances(workspace: Any) -> list[dict[str, Any]]:
    db = Path(workspace.db_path)
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "instances" not in tables:
                return []
            rows = conn.execute("SELECT * FROM instances ORDER BY created_at ASC").fetchall()
            return [dict(row) for row in rows]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def _manifest_source_identity(
    workspace: Any, instance_id: str, manifest: Any
) -> tuple[str | None, str]:
    """从旧 manifest 推导稳定来源身份；证据不足时返回 (None, 原因)。"""
    if manifest is None:
        return None, "manifest_missing"
    kind = str(getattr(manifest, "sourceKind", "zip") or "zip").strip().lower()
    if kind == "git":
        repo = getattr(manifest, "sourceGitUrl", None)
        if not repo:
            return None, "git_repo_missing"
        subdir = getattr(manifest, "sourceGitSubdir", None)
        return source_identity_for("git", repo=str(repo), subdir=subdir), "git"
    if kind == "folder":
        raw_path = getattr(manifest, "sourceDirPath", None)
        if not raw_path:
            return None, "folder_path_missing"
        try:
            resolved = str(Path(str(raw_path)).resolve())
        except OSError:
            resolved = str(raw_path)
        return source_identity_for("folder", path=resolved), "folder"
    if kind == "zip":
        original = Path(workspace.app_original_zip(instance_id))
        if original.is_file():
            return source_identity_for("zip", path=str(original)), "zip"
        stored_zip = getattr(manifest, "sourceZipPath", None)
        if stored_zip:
            return source_identity_for("zip", path=str(stored_zip)), "zip_manifest"
        return None, "zip_missing"
    return None, f"unsupported_kind:{kind}"


def _instance_old_view(workspace: Any, row: dict[str, Any]) -> dict[str, Any]:
    from local_webpage_access.models import InstanceManifest

    iid = str(row.get("id") or "")
    manifest = None
    manifest_path = Path(workspace.app_manifest_path(iid))
    manifest_error = None
    if manifest_path.is_file():
        try:
            manifest = InstanceManifest.load(manifest_path)
        except Exception as exc:  # noqa: BLE001
            manifest_error = str(exc)
    old_links: list[str] = []
    old_aliases: list[str] = []
    host_port = None
    runtime = str(row.get("runtime") or "")
    source_ident, source_reason = _manifest_source_identity(workspace, iid, manifest)
    if manifest is not None:
        runtime = str(manifest.runtime.value if hasattr(manifest.runtime, "value") else manifest.runtime)
        if manifest.network is not None:
            host_port = manifest.network.hostPort
            for field in ("lanUrl", "routeUrl", "healthUrl"):
                value = getattr(manifest.network, field, None)
                if value:
                    old_links.append(str(value))
            if manifest.network.routeMode == "name" and manifest.network.routeHost:
                old_aliases.append(str(manifest.network.routeHost))
        if host_port is None and manifest.static is not None:
            host_port = manifest.static.hostPort
        if host_port is None and manifest.container is not None:
            host_port = manifest.container.hostPort
    if host_port is not None:
        old_links.append(f"http://127.0.0.1:{int(host_port)}/")
    data_dir = Path(workspace.app_data(iid))
    data_files: list[str] = []
    if data_dir.is_dir():
        for path in sorted(data_dir.rglob("*")):
            if path.is_file():
                data_files.append(path.relative_to(data_dir).as_posix())
    action = "rebuild" if runtime == "docker-compose" else "migrate"
    return {
        "instanceId": iid,
        "name": row.get("name") or iid,
        "runtime": runtime or "unknown",
        "action": action,
        "hasData": bool(data_files),
        "dataFiles": data_files[:50],
        "dataBackupRequired": bool(data_files),
        "manifestPresent": manifest is not None,
        "manifestError": manifest_error,
        "oldLinks": old_links,
        "oldAliases": old_aliases,
        "oldHostPort": host_port,
        "oldPublicMode": row.get("public_mode") or row.get("visibility_public") or None,
        "sourceIdentity": source_ident,
        "sourceIdentityKnown": bool(source_ident),
        "sourceIdentityReason": source_reason,
        "sourceReviewRequired": source_ident is None,
        "externalProxyRisk": (
            "unknown" if (old_aliases or any("lanUrl" not in link for link in old_links if "route" in link)) else "low"
        ),
        "newCandidates": (
            {
                "loopbackUrl": f"http://127.0.0.1:{int(host_port)}/" if host_port else None,
                "private": [],
                "public": None,
                "note": "需重新授权私网或显式选择公网方式；旧 0.0.0.0 / 旧链接不自动继承",
            }
            if host_port
            else None
        ),
        "requiresNewAuthorization": True,
    }


def detect_migration_inputs(workspace: Any) -> dict[str, Any]:
    classification = classify_workspace(Path(workspace.root))
    old_config = _read_old_config(workspace)
    schema_version = _db_schema_version(Path(workspace.db_path))
    autostart_manifest: list[str] = []
    try:
        from local_webpage_access import autostart

        autostart_manifest = list(autostart.read_manifest(workspace) or [])
    except Exception:  # noqa: BLE001
        autostart_manifest = []
    journal = read_journal(workspace)
    return {
        "classification": classification,
        "schemaVersion": schema_version,
        "oldConfig": {
            "managerHost": old_config.get("managerHost"),
            "instanceBindHost": old_config.get("instanceBindHost"),
            "staticGateway": old_config.get("staticGateway"),
            "staticGatewayPort": old_config.get("staticGatewayPort"),
            "managerPort": old_config.get("managerPort"),
            "hasVisibility": old_config.get("visibility") is not None,
        },
        "oldAutostart": autostart_manifest,
        "journalStatus": journal.get("status") if journal else None,
        "walActive": _wal_active(workspace),
        "dbPresent": Path(workspace.db_path).is_file(),
    }


def preview_migration(workspace: Any) -> dict[str, Any]:
    """严格只读迁移预览；前后指纹比较证明不写库/不写配置/不重载。"""

    before_fp = _tree_fingerprint(workspace)
    inputs = detect_migration_inputs(workspace)
    classification = inputs["classification"]
    blocking: list[str] = []
    warnings: list[str] = []
    projects: list[dict[str, Any]] = []
    if inputs["walActive"]:
        blocking.append("wal_active: 活动 WAL 存在，只读预览无法确认一致性")
    if classification == "recovery_required":
        blocking.append("recovery_required: 工作区存在未完成切换或冲突标记，需恢复流程")
    elif classification == "current":
        warnings.append("工作区已是当前新模型，无需迁移")
    elif classification == "new":
        warnings.append("工作区尚未包含部署，无需迁移")
    if classification in ("legacy", "recovery_required"):
        db = Path(workspace.db_path)
        if db.is_file() and not inputs["walActive"]:
            rows = _old_instances(workspace)
            for row in rows:
                project = _instance_old_view(workspace, row)
                if not project["manifestPresent"]:
                    blocking.append(f"instance {project['instanceId']} 缺少可读 manifest")
                if project["newCandidates"] is None:
                    blocking.append(f"instance {project['instanceId']} 缺少替代入口（无 hostPort）")
                if project["dataBackupRequired"]:
                    blocking.append(f"instance {project['instanceId']} 含持久数据，切换前需显式确认备份")
                if project["externalProxyRisk"] == "unknown":
                    warnings.append(
                        f"instance {project['instanceId']} 旧别名/直连可能被外部代理引用，去向未知"
                    )
                if not project.get("sourceIdentityKnown"):
                    warnings.append(
                        f"instance {project['instanceId']} 缺少可核实来源身份"
                        f"（{project.get('sourceIdentityReason')}），切换后公网发布需复核"
                    )
                projects.append(project)
        elif not db.is_file():
            warnings.append("没有 registry 数据库，将只切换配置与模型标记")
    plan_payload = {
        "classification": classification,
        "schemaVersion": inputs["schemaVersion"],
        "oldConfig": inputs["oldConfig"],
        "projects": projects,
        "managementRecovery": {
            "loopbackUrl": f"http://127.0.0.1:{int(inputs['oldConfig'].get('managerPort') or 17800)}/",
            "hint": "切换后管理仍可通过本机回环恢复；远程管理须重新配置并确认",
        },
        "noAutoPublic": True,
        "newApplicationDefault": "local（仅新实例；旧公网/0.0.0.0 不继承）",
    }
    digest = digest_payload(plan_payload)
    after_fp = _tree_fingerprint(workspace)
    return {
        "readOnly": True,
        "canPreview": not inputs["walActive"],
        "classification": classification,
        "schemaVersion": inputs["schemaVersion"],
        "oldConfig": inputs["oldConfig"],
        "oldAutostart": inputs["oldAutostart"],
        "journalStatus": inputs["journalStatus"],
        "projects": projects,
        "blockingReasons": blocking,
        "warnings": warnings,
        "externalDependencies": [
            {
                "instanceId": p["instanceId"],
                "oldLinks": p["oldLinks"],
                "oldAliases": p["oldAliases"],
                "risk": p["externalProxyRisk"],
                "newCandidates": p["newCandidates"],
                "note": "公网需重新选择 direct/loopback；反代回源由运维调整",
            }
            for p in projects
            if p["oldLinks"] or p["oldAliases"]
        ],
        "managementRecovery": plan_payload["managementRecovery"],
        "noAutoPublic": True,
        "newApplicationDefault": plan_payload["newApplicationDefault"],
        "confirmationDigest": digest,
        "beforeFingerprint": before_fp,
        "afterFingerprint": after_fp,
        "fingerprintUnchanged": before_fp == after_fp,
    }


def _set_loopback_config_fields(workspace: Any) -> None:
    import re

    from local_webpage_access.atomic_io import atomic_write_text
    from local_webpage_access.config_edit import config_save_lock

    path = Path(workspace.config_path)
    with config_save_lock(path):
        text = path.read_text(encoding="utf-8")
        text = re.sub(r"(?m)^(\s*managerHost:\s*)([^\s#]+)", r"\g<1>127.0.0.1", text, count=1)
        text = re.sub(
            r"(?m)^(\s*instanceBindHost:\s*)([^\s#]+)", r"\g<1>127.0.0.1", text, count=1
        )
        atomic_write_text(path, text)


def _snapshot_workspace(workspace: Any, projects: list[dict[str, Any]]) -> dict[str, Any]:
    root = Path(workspace.root)
    target = snapshot_dir(workspace)
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    records: list[str] = []
    config_path = Path(workspace.config_path)
    if config_path.is_file():
        shutil.copy2(config_path, target / "local-web.yml")
        records.append("local-web.yml")
    db_path = Path(workspace.db_path)
    if db_path.is_file():
        shutil.copy2(db_path, target / "registry.db")
        records.append("registry.db")
    for project in projects:
        iid = project["instanceId"]
        manifest = Path(workspace.app_manifest_path(iid))
        if manifest.is_file():
            dest = target / "apps" / iid
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(manifest, dest / "local-web.json")
            records.append(f"apps/{iid}/local-web.json")
        data_dir = Path(workspace.app_data(iid))
        if data_dir.is_dir():
            dest_data = target / "apps" / iid / "data"
            shutil.copytree(data_dir, dest_data)
            records.append(f"apps/{iid}/data")
    gw_dir = Path(root / "static-gateway")
    if gw_dir.is_dir():
        shutil.copytree(gw_dir, target / "static-gateway", dirs_exist_ok=True)
        records.append("static-gateway")
    return {"snapshotDir": str(target), "records": records, "createdAt": now_iso()}


def _clear_old_generated_routes(workspace: Any) -> list[str]:
    removed: list[str] = []
    gw = Path(workspace.static_gateway)
    for sub in ("aliases", "sites"):
        directory = gw / sub
        if directory.is_dir():
            for path in sorted(directory.glob("*.conf")):
                path.unlink()
                removed.append(str(path.relative_to(Path(workspace.root))))
    for name in ("Caddyfile", "Caddyfile.bak"):
        path = gw / name
        if path.is_file():
            path.unlink()
            removed.append(str(path.relative_to(Path(workspace.root))))
    return removed


@operation_locked
def execute_migration(
    workspace: Any,
    *,
    preview_digest: str,
    backup_confirmed: bool = False,
    stop_old: Callable[[dict[str, Any]], Any] | None = None,
    rebuild_project: Callable[[dict[str, Any]], Any] | None = None,
    migrate_project: Callable[[dict[str, Any]], Any] | None = None,
    start_new: Callable[[dict[str, Any]], Any] | None = None,
    verify_project: Callable[[dict[str, Any]], Any] | None = None,
    confirm_recovery: bool = False,
) -> dict[str, Any]:
    """停旧 → 快照 → 重建/迁移 → 清旧路径 → 启新 → 核验 → 写完成标记。"""
    from local_webpage_access.config_edit import save_workspace_visibility
    from local_webpage_access.registry import Registry

    preview = preview_migration(workspace)
    if preview["classification"] in ("current", "migrated"):
        return {"changed": False, "status": "already_current", "digest": preview["confirmationDigest"]}
    if preview["confirmationDigest"] != preview_digest:
        raise MigrationError("迁移预览摘要不匹配或已过期，请重新预览", code="stale_preview")
    if preview["classification"] == "recovery_required" and not confirm_recovery:
        raise MigrationError(
            "检测到未完成切换/恢复状态，需显式 confirm_recovery 重入", code="recovery_required"
        )
    blocking = [b for b in preview["blockingReasons"] if not b.startswith("instance ") or "持久数据" not in b]
    if blocking:
        raise MigrationError("迁移被阻断：" + "；".join(blocking), code="blocked")
    data_projects = [
        p for p in preview["projects"] if p.get("dataBackupRequired") and p.get("hasData")
    ]
    if data_projects and not backup_confirmed:
        raise MigrationError(
            "存在持久数据且未确认已备份，拒绝切换：" + ", ".join(p["instanceId"] for p in data_projects),
            code="backup_unconfirmed",
        )
    journal: dict[str, Any] = {
        "status": "in_progress",
        "previewDigest": preview_digest,
        "classificationBefore": preview["classification"],
        "steps": [],
        "createdAt": now_iso(),
        "updatedAt": now_iso(),
    }
    _write_journal(workspace, journal)
    try:
        # 1) 停旧服务并确认无旧写入者
        journal["steps"].append({"name": "stop_old", "status": "running"})
        _write_journal(workspace, journal)
        if stop_old is not None:
            stop_old({"projects": preview["projects"], "oldAutostart": preview["oldAutostart"]})
        if preview["oldAutostart"]:
            from local_webpage_access import autostart

            with contextlib.suppress(Exception):
                autostart.uninstall(workspace, services=list(preview["oldAutostart"]))
        journal["steps"][-1]["status"] = "succeeded"

        # 2) 一致快照
        snapshot = _snapshot_workspace(workspace, preview["projects"])
        journal["snapshot"] = snapshot
        journal["steps"].append({"name": "snapshot", "status": "succeeded"})
        _write_journal(workspace, journal)

        # 3) 结构升级：registry v9（只增表）+ 写入新模型 visibility 配置
        reg = Registry(workspace.db_path)
        reg.open(migrate_schema=True)
        try:
            with reg.txn() as tx:
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    (MIGRATION_STATE_KEY, "in_progress"),
                )
            policy = WorkspaceVisibilityPolicy()
            save_workspace_visibility(workspace, policy)
            _set_loopback_config_fields(workspace)
            config = load_config(workspace)
            for project in preview["projects"]:
                iid = project["instanceId"]
                source_ident = project.get("sourceIdentity")
                ensure_instance_identity(
                    reg,
                    iid,
                    source_identity=source_ident,
                    default_private=list(config.visibility.applicationDefault.private)
                    if config.visibility is not None
                    else [],
                )
                if not source_ident:
                    # 来源身份未知：不视为可安全继承/发布，标记复核且不创建任何公网授权。
                    from local_webpage_access.logging import now_iso as _now

                    with reg.txn() as tx:
                        tx.execute(
                            "UPDATE visibility_identities SET operation_stage = 'review_required', "
                            "updated_at = ? WHERE instance_id = ?",
                            (_now(), iid),
                        )
                    state = reg._fetchone(
                        "SELECT identity, workspace_id FROM visibility_identities WHERE instance_id = ?",
                        (iid,),
                    )
                    create_operation(
                        reg,
                        operation_id=f"migration-review-{iid}",
                        kind="visibility.review",
                        payload={
                            "event": "migration_source_identity_missing",
                            "instance_id": iid,
                            "instance_identity": state["identity"] if state else None,
                            "reason": project.get("sourceIdentityReason") or "source_identity_missing",
                        },
                        workspace_id=state["workspace_id"] if state else None,
                        instance_id=iid,
                        instance_identity=state["identity"] if state else None,
                        stage="awaiting_review",
                        status="pending",
                    )
        finally:
            reg.close()
        journal["steps"].append({"name": "upgrade_schema", "status": "succeeded"})
        _write_journal(workspace, journal)

        # 4) 逐项重建/迁移
        for project in preview["projects"]:
            step = {"name": f"project:{project['instanceId']}", "action": project["action"], "status": "running"}
            journal["steps"].append(step)
            _write_journal(workspace, journal)
            if project["action"] == "rebuild":
                if rebuild_project is not None:
                    rebuild_project(project)
            elif migrate_project is not None:
                migrate_project(project)
            step["status"] = "succeeded"
            _write_journal(workspace, journal)

        # 5) 清除旧路由生成物（残留 conf 不再形成路由）
        removed = _clear_old_generated_routes(workspace)
        journal["removedOldRoutes"] = removed
        journal["steps"].append({"name": "clear_old_routes", "status": "succeeded"})

        # 6) 启动新版并逐项核验；全部通过才写 completed
        if start_new is not None:
            start_new({"projects": preview["projects"], "managementRecovery": preview["managementRecovery"]})
        for project in preview["projects"]:
            if verify_project is not None:
                verdict = verify_project(project)
                if verdict is False:
                    raise MigrationError(f"项目 {project['instanceId']} 新入口核验失败")
            # 数据仍存在且未丢失
            for rel in project.get("dataFiles") or []:
                data_file = Path(workspace.app_data(project["instanceId"])) / rel
                if not data_file.is_file():
                    raise MigrationError(f"项目 {project['instanceId']} 数据文件丢失：{rel}")
        reg = Registry(workspace.db_path)
        reg.open()
        try:
            with reg.txn() as tx:
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    (MIGRATION_STATE_KEY, "completed"),
                )
        finally:
            reg.close()
        journal.update({"status": "completed", "completedAt": now_iso(), "updatedAt": now_iso()})
        _write_journal(workspace, journal)
        return {
            "changed": True,
            "status": "completed",
            "classificationAfter": classify_workspace(Path(workspace.root)),
            "projects": len(preview["projects"]),
            "removedOldRoutes": removed,
            "snapshot": snapshot,
            "digest": preview_digest,
        }
    except Exception as exc:  # noqa: BLE001
        journal.update(
            {
                "status": "failed",
                "error": str(exc),
                "updatedAt": now_iso(),
            }
        )
        _write_journal(workspace, journal)
        with contextlib.suppress(Exception):
            reg = Registry(workspace.db_path)
            reg.open(migrate_schema=True)
            try:
                with reg.txn() as tx:
                    tx.execute(
                        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                        (MIGRATION_STATE_KEY, "recovery_required"),
                    )
            finally:
                reg.close()
        raise MigrationError(f"迁移中断：{exc}", code="interrupted") from exc


@operation_locked
def restore_migration(
    workspace: Any,
    *,
    confirm_old_ports_reopen: bool = False,
    stop_new: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """按一致快照整套恢复；重开旧端口前必须由维护者明确确认。"""
    journal = read_journal(workspace)
    snapshot = (journal or {}).get("snapshot") or {}
    snapshot_path = Path(snapshot.get("snapshotDir") or snapshot_dir(workspace))
    if not snapshot_path.is_dir():
        raise MigrationError("找不到迁移快照，无法恢复", code="snapshot_missing")
    if not confirm_old_ports_reopen:
        raise MigrationError(
            "整套恢复会重开旧端口，需确认 confirm_old_ports_reopen", code="confirmation_required"
        )
    if stop_new is not None:
        stop_new()
    root = Path(workspace.root)
    # 恢复前先移除新版配置/路由/标记，按快照覆盖
    config_snap = snapshot_path / "local-web.yml"
    if config_snap.is_file():
        shutil.copy2(config_snap, Path(workspace.config_path))
    db_snap = snapshot_path / "registry.db"
    if db_snap.is_file():
        db_path = Path(workspace.db_path)
        for suffix in ("-wal", "-shm"):
            side = db_path.with_name(db_path.name + suffix)
            if side.exists():
                side.unlink()
        shutil.copy2(db_snap, db_path)
    apps_snap = snapshot_path / "apps"
    if apps_snap.is_dir():
        for app_dir in apps_snap.iterdir():
            iid = app_dir.name
            manifest_snap = app_dir / "local-web.json"
            manifest_dest = Path(workspace.app_manifest_path(iid))
            manifest_dest.parent.mkdir(parents=True, exist_ok=True)
            if manifest_snap.is_file():
                shutil.copy2(manifest_snap, manifest_dest)
            data_snap = app_dir / "data"
            data_dest = Path(workspace.app_data(iid))
            if data_dest.exists():
                shutil.rmtree(data_dest)
            if data_snap.is_dir():
                shutil.copytree(data_snap, data_dest)
    gw_snap = snapshot_path / "static-gateway"
    gw_dest = root / "static-gateway"
    if gw_snap.is_dir():
        if gw_dest.exists():
            shutil.rmtree(gw_dest)
        shutil.copytree(gw_snap, gw_dest)
    # 清除新版模型路由清单（快照恢复为旧生成物）
    if journal is not None:
        journal.update(
            {
                "status": "rolled_back_pending",
                "restoredAt": now_iso(),
                "updatedAt": now_iso(),
            }
        )
        _write_journal(workspace, journal)
    return {
        "restored": True,
        "classification": classify_workspace(root),
        "oldPortsReopened": False,
        "note": "快照文件已恢复；旧服务/端口未自动启动，需由维护者确认后启动旧版本",
    }


__all__ = [
    "MigrationError",
    "detect_migration_inputs",
    "execute_migration",
    "journal_path",
    "preview_migration",
    "read_journal",
    "restore_migration",
    "snapshot_dir",
]