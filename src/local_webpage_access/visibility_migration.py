"""W09：旧工作区全量升级、重建/迁移清单、整体切换与整套恢复。

区别于 workspace_migrate 目录搬迁：这里负责旧可见范围模型到 v1 新模型的整体切换。
预览严格只读（不迁移 schema、不刷新、不写配置、不重载、不创建授权）；切换必须先
停旧并保存一致快照，旧 0.0.0.0 与公网链接绝不自动转换为新授权。
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit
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
    MIGRATION_UNRESOLVED_STATES,
    classify_workspace,
    create_operation,
    current_host_identity,
    ensure_instance_identity,
    get_workspace_host_identity,
    source_identity_for,
)

JOURNAL_FILENAME = "visibility-migration-journal.json"
JOURNAL_RELATIVE = f"run/{JOURNAL_FILENAME}"
SNAPSHOT_DIR = "visibility-migration-snapshot"
SNAPSHOT_RELATIVE = f"run/{SNAPSHOT_DIR}"
SNAPSHOT_MANIFEST = "snapshot-manifest.json"
RESTORE_STAGING_DIR = "visibility-migration-restore-staging"
RESTORE_ROLLBACK_DIR = "visibility-migration-rollback"
PRESERVED_DATA_DIR = "visibility-migration-preserved"
EXECUTION_UNRESOLVED = frozenset(
    {
        "in_progress",
        "failed",
        "recovery_required",
        "rolled_back_pending",
        "restore_in_progress",
        "restore_failed",
    }
)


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


def _read_json_file(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_journal_detailed(workspace: Any) -> tuple[dict[str, Any] | None, str | None]:
    """读取迁移日志；区分“文件不存在”与“文件损坏/不可读”（W09-13）。"""
    path = journal_path(workspace)
    if not path.exists():
        return None, None
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:
        return None, f"迁移日志无法读取：{exc}"
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"迁移日志 JSON 损坏：{exc}"
    if not isinstance(data, dict):
        return None, "迁移日志顶层不是对象"
    return data, None


def read_journal(workspace: Any) -> dict[str, Any] | None:
    data, _error = read_journal_detailed(workspace)
    return data


def _write_journal(workspace: Any, payload: dict[str, Any]) -> None:
    path = journal_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _sqlite_readonly_uri(path: Path) -> str:
    """无副作用只读 URI（W09-B24）。

    无 WAL 旁路文件时使用 immutable=1，确保只读预览不创建 -wal/-shm；
    若已有非空 -wal（例如同进程连接尚未 checkpoint），则用 mode=ro 读取
    WAL 中已提交的最新元数据，避免把已写标记误判为缺失。
    """
    wal = path.with_name(path.name + "-wal")
    journal = path.with_name(path.name + "-journal")
    has_wal_or_journal = _path_has_content(wal) or _path_has_content(journal)
    if has_wal_or_journal:
        return f"{path.resolve().as_uri()}?mode=ro"
    return f"{path.resolve().as_uri()}?mode=ro&immutable=1"


def _db_schema_version(db_path: Path) -> int | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=2.0)
        try:
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            return int(row[0]) if row and row[0] is not None else 0
        finally:
            conn.close()
    except sqlite3.Error:
        return None


def _db_read_error(db_path: Path) -> str | None:
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=2.0)
        try:
            conn.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            return None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return str(exc)


def _read_autostart_detailed(workspace: Any) -> tuple[list[str], str | None]:
    path = Path(workspace.run) / "autostart.json"
    if not path.is_file():
        return [], None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [], f"旧自启清单无法读取/解析：{exc}"
    from local_webpage_access.autostart import ALL_SERVICES

    services = data.get("services") if isinstance(data, dict) else None
    if not isinstance(services, list) or any(name not in ALL_SERVICES for name in services):
        return [], "旧自启清单结构或服务名称无效"
    return services, None


def _path_has_content(path: Path) -> bool:
    try:
        return path.stat().st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        # 状态无法确认时保守视为存在活动旁路文件。
        return True


def _wal_active(workspace: Any) -> bool:
    db = Path(workspace.db_path)
    for suffix in ("-wal", "-journal"):
        side = db.with_name(db.name + suffix)
        if _path_has_content(side):
            return True
    return False


def _hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _fingerprint_roots(workspace: Any, *, include_volatile: bool = True) -> list[Path]:
    root = Path(workspace.root)
    paths: list[Path] = []
    for candidate in (Path(workspace.config_path), Path(workspace.db_path)):
        if candidate.is_file():
            paths.append(candidate)
    for side_suffix in ("-wal", "-shm", "-journal"):
        side = Path(workspace.db_path).with_name(Path(workspace.db_path).name + side_suffix)
        if side.is_file():
            paths.append(side)
    apps_dir = Path(workspace.apps)
    if apps_dir.is_dir():
        for app_dir in sorted(p for p in apps_dir.iterdir() if p.is_dir()):
            manifest = app_dir / "local-web.json"
            if manifest.is_file():
                paths.append(manifest)
            for sub in ("data", "docker", "current", "public", "source"):
                directory = app_dir / sub
                if directory.is_dir():
                    for p in sorted(directory.rglob("*")):
                        if p.is_file():
                            paths.append(p)
            # 绑定应用根目录下的部署/配置文件（如 env、额外 compose 文件）。
            for extra in sorted(app_dir.iterdir()):
                if extra.is_file() and extra.name != "local-web.json":
                    paths.append(extra)
    gw = Path(workspace.static_gateway)
    if gw.is_dir():
        for path in sorted(gw.rglob("*")):
            if path.is_file():
                paths.append(path)
    journal = journal_path(workspace)
    if journal.is_file():
        paths.append(journal)
    run_dir = Path(workspace.run)
    if include_volatile:
        logs = Path(workspace.logs) if hasattr(workspace, "logs") else root / "logs"
        if logs.is_dir():
            for path in sorted(logs.rglob("*")):
                if path.is_file():
                    paths.append(path)
        if run_dir.is_dir():
            for path in sorted(run_dir.rglob("*")):
                # operation_locked 在 execute 入口会持有 .lock；锁文件不属于
                # 业务输入指纹，排除以免预览摘要被本次执行自身改变。
                if path.is_file() and not path.name.endswith(".lock"):
                    paths.append(path)
    else:
        # 确认摘要输入指纹只绑定迁移输入与稳定运行态文件，排除 logs/ 和
        # capability 等持续变化文件，避免真实服务运行期间摘要必然过期。
        for name in (
            JOURNAL_FILENAME,
            "autostart.json",
            "manager.json",
            "gateway.json",
            "daemon.json",
        ):
            state_file = run_dir / name
            if state_file.is_file():
                paths.append(state_file)
    return sorted(set(paths))


def _tree_fingerprint(workspace: Any, *, include_volatile: bool = True) -> str:
    root = Path(workspace.root)
    h = hashlib.sha256()
    for path in _fingerprint_roots(workspace, include_volatile=include_volatile):
        try:
            rel = path.relative_to(root).as_posix()
        except ValueError:
            rel = str(path)
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        try:
            h.update(path.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
        h.update(b"\1")
    return h.hexdigest()


def _read_old_config(workspace: Any) -> dict[str, Any]:
    import yaml

    try:
        raw = yaml.safe_load(Path(workspace.config_path).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        raw = {}
    return raw if isinstance(raw, dict) else {}


def _read_registry_rows(workspace: Any) -> tuple[list[dict[str, Any]] | None, str | None]:
    """只读枚举 legacy registry 实例；区分“无库/读取失败”和“零项目”（W09-B13）。"""
    db = Path(workspace.db_path)
    if not db.is_file():
        return None, "registry_missing"
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(db), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            if "instances" not in tables:
                return None, "registry_unreadable: 缺少 instances 表"
            rows = conn.execute("SELECT * FROM instances ORDER BY created_at ASC").fetchall()
            return [dict(row) for row in rows], None
        finally:
            conn.close()
    except sqlite3.Error as exc:
        return None, f"registry_unreadable: {exc}"


def _old_instances(workspace: Any) -> list[dict[str, Any]]:
    rows, error = _read_registry_rows(workspace)
    if error is not None or rows is None:
        return []
    return rows


def _disk_project_dirs(workspace: Any) -> dict[str, Path]:
    apps = Path(workspace.apps)
    if not apps.is_dir():
        return {}
    result: dict[str, Path] = {}
    for child in sorted(apps.iterdir()):
        if not child.is_dir():
            continue
        manifest = child / "local-web.json"
        # W09-12：预检必须对照 apps/ 下所有目录（含空前缀/孤儿目录），
        # 不能只枚举 registry，否则漏报磁盘残留部署。
        result[child.name] = manifest if manifest.is_file() else child
    return result


def _existing_visibility_conflict(workspace: Any) -> dict[str, Any]:
    """检查旧配置/旧库中是否残存 v9 可见范围授权或身份（W09-B05）。"""
    db = Path(workspace.db_path)
    result = {
        "checked": False,
        "hasTables": False,
        "grants": 0,
        "identities": 0,
        "activeGrants": [],
        "activeIdentities": [],
    }
    if not db.is_file():
        return result
    try:
        conn = sqlite3.connect(_sqlite_readonly_uri(db), uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            tables = {
                row["name"]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            result["checked"] = True
            result["activeGrants"] = []
            result["activeIdentities"] = []
            if "visibility_grants" in tables:
                result["hasTables"] = True
                grant_rows = conn.execute(
                    "SELECT instance_id, scope, public_mode, status FROM visibility_grants "
                    "WHERE status IN ('pending','active','revoking')"
                ).fetchall()
                result["grants"] = len(grant_rows)
                result["activeGrants"] = [
                    {
                        "instanceId": row["instance_id"],
                        "scope": row["scope"],
                        "publicMode": row["public_mode"],
                        "status": row["status"],
                    }
                    for row in grant_rows
                ]
            if "visibility_identities" in tables:
                result["hasTables"] = True
                identity_rows = conn.execute(
                    "SELECT instance_id, state, public_mode, private_scope_json "
                    "FROM visibility_identities WHERE state = 'active'"
                ).fetchall()
                result["identities"] = len(identity_rows)
                result["activeIdentities"] = [
                    {
                        "instanceId": row["instance_id"],
                        "state": row["state"],
                        "publicMode": row["public_mode"],
                    }
                    for row in identity_rows
                ]
        finally:
            conn.close()
    except sqlite3.Error:
        return {
            "checked": False,
            "hasTables": False,
            "grants": 0,
            "identities": 0,
            "activeGrants": [],
            "activeIdentities": [],
            "error": True,
        }
    return result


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
            candidate = Path(str(stored_zip))
            if not candidate.is_absolute():
                candidate = Path(workspace.root) / candidate
            # W09-B26：记录路径存在但 ZIP 已丢失时不得认定来源已核实。
            if candidate.is_file():
                return source_identity_for("zip", path=str(candidate)), "zip_manifest"
        return None, "zip_missing"
    return None, f"unsupported_kind:{kind}"


def _collect_data_inventory(data_dir: Path) -> list[dict[str, Any]]:
    inventory: list[dict[str, Any]] = []
    if not data_dir.is_dir():
        return inventory
    for path in sorted(data_dir.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(data_dir).as_posix()
        try:
            stat = path.stat()
            digest = _hash_file(path)
        except OSError as exc:
            inventory.append({"path": rel, "size": None, "sha256": None, "error": str(exc)})
            continue
        inventory.append(
            {"path": rel, "size": int(stat.st_size), "sha256": digest}
        )
    return inventory


def _collect_docker_persistent_refs(
    workspace: Any,
    manifest: Any,
    instance_id: str,
    data_dir: Path,
) -> dict[str, Any]:
    """盘点 Compose 命名卷与外部 bind mount（W09-12）。

    普通 ``../data`` 挂载已由 data 目录完整盘点；此处额外识别命名卷和指向
    app data 之外的宿主路径，避免空 data 目录/外部卷导致持久数据被漏报。
    """
    import yaml

    named_volumes: set[str] = set()
    app_root = Path(workspace.app_dir(instance_id))
    app_docker = Path(workspace.app_docker(instance_id))
    compose_candidates: list[Path] = [Path(workspace.app_compose_path(instance_id))]
    container = getattr(manifest, "container", None) if manifest is not None else None
    if container is not None:
        compose_rel = getattr(container, "composePath", None)
        if compose_rel:
            compose_candidates.append(app_root / str(compose_rel))
    compose_candidates.extend(
        [
            app_docker / "compose.yml",
            app_docker / "docker-compose.yml",
            app_docker / "docker-compose.yaml",
            app_root / "docker-compose.yml",
            app_root / "docker-compose.yaml",
        ]
    )
    compose_paths: list[Path] = []
    seen_compose: set[str] = set()
    for candidate in compose_candidates:
        key = str(candidate)
        if key not in seen_compose:
            seen_compose.add(key)
            compose_paths.append(candidate)
    raw_volumes: list[str] = []
    structured_volumes: list[dict[str, Any]] = []
    if container is not None:
        for item in getattr(container, "extraVolumes", None) or []:
            if isinstance(item, str):
                raw_volumes.append(item)
            elif isinstance(item, dict):
                structured_volumes.append(item)
    for compose_path in compose_paths:
        if not compose_path.is_file():
            continue
        try:
            parsed = yaml.safe_load(compose_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            parsed = {}
        if not isinstance(parsed, dict):
            continue
        top_volumes = parsed.get("volumes")
        if isinstance(top_volumes, dict):
            named_volumes.update(str(k) for k in top_volumes)
        services = parsed.get("services")
        if isinstance(services, dict):
            for service in services.values():
                if not isinstance(service, dict):
                    continue
                volumes = service.get("volumes")
                if not isinstance(volumes, list):
                    continue
                for item in volumes:
                    if isinstance(item, str):
                        raw_volumes.append(item)
                    elif isinstance(item, dict):
                        structured_volumes.append(item)
    bind_base = app_docker
    docker_volumes: set[str] = set(named_volumes)
    bind_mounts: set[str] = set()
    for item in structured_volumes:
        source = str(item.get("source") or "").strip()
        if not source:
            continue
        volume_type = str(item.get("type") or "").strip().lower()
        if volume_type == "bind" or source.startswith(("/", "./", "../", "~")) or "/" in source or "\\" in source:
            raw_volumes.append(f"{source}:/__long_syntax__")
        elif volume_type in ("volume", "") or not source.startswith(("/", "./", "../", "~")):
            docker_volumes.add(source)
    for item in raw_volumes:
        text = str(item).strip().strip('"').strip("'")
        if not text:
            continue
        # 支持 source:target[:mode]，跳过缺 source 的匿名卷声明本身。
        parts = text.split(":")
        if len(parts) < 2:
            continue
        source = parts[0].strip()
        if not source:
            continue
        is_path = source.startswith(("/", "./", "../", "~")) or "/" in source or "\\" in source
        if not is_path:
            docker_volumes.add(source)
            continue
        if source.startswith("~"):
            resolved = Path(source).expanduser()
        elif source.startswith("/"):
            resolved = Path(source)
        else:
            resolved = (bind_base / source).resolve()
        try:
            resolved_data = data_dir.resolve()
            resolved_resolved = resolved.resolve()
            if resolved_resolved == resolved_data or resolved_resolved.is_relative_to(resolved_data):
                continue
        except OSError:
            resolved_resolved = resolved
        display_source = (
            str(Path(source))
            if source.startswith("/")
            else str(resolved_resolved)
        )
        bind_mounts.add(display_source)
    inventory: list[dict[str, Any]] = []
    for name in sorted(docker_volumes):
        inventory.append(
            {
                "path": f"docker-volume:{name}",
                "kind": "docker-volume",
                "name": name,
                "size": None,
                "sha256": None,
                "external": True,
            }
        )
    for source in sorted(bind_mounts):
        # W09-C14：外部 bind 只登记路径与存在性，不递归整目录哈希。
        # 外部文稿/媒体目录可能很大且持续变化，整目录 SHA256 会让预览耗时失控、
        # 并把无关文件变化绑进确认摘要造成 stale_preview。
        source_path = Path(source)
        try:
            exists = source_path.exists()
            kind = "dir" if source_path.is_dir() else "file" if source_path.is_file() else "missing"
        except OSError:
            exists = False
            kind = "unknown"
        inventory.append(
            {
                "path": f"bind-mount:{source}",
                "kind": "bind-mount",
                "source": source,
                "exists": exists,
                "sourceKind": kind,
                "size": None,
                "sha256": None,
                "external": True,
            }
        )
    return {
        "inventory": inventory,
        "dockerVolumes": sorted(docker_volumes),
        "externalBindMounts": sorted(bind_mounts),
    }


def _collect_old_aliases(
    workspace: Any, manifest: Any, instance_id: str
) -> list[str]:
    aliases: set[str] = set()
    if manifest is not None:
        for section in ("network", "static", "container"):
            cfg = getattr(manifest, section, None)
            if cfg is None:
                continue
            mode = getattr(cfg, "routeMode", None)
            mode_value = mode.value if hasattr(mode, "value") else mode
            host = getattr(cfg, "routeHost", None)
            if str(mode_value or "") == "name" and host:
                aliases.add(str(host))
    # 旧网关生成物中的别名片段（仅归属当前实例的片段，避免跨实例污染）。
    alias_dir = Path(workspace.static_aliases)
    own_alias_files = [
        alias_dir / f"{instance_id}.conf",
        Path(workspace.app_alias_config(instance_id)),
    ]
    seen_alias_files: set[str] = set()
    for conf in own_alias_files:
        key = str(conf)
        if key in seen_alias_files or not conf.is_file():
            continue
        seen_alias_files.add(key)
        with contextlib.suppress(OSError):
            text = conf.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r"handle_path\s+/([^/*\s]+)/\*", text):
                aliases.add(match.group(1))
    return sorted(a for a in aliases if a)


def _instance_old_view(workspace: Any, row: dict[str, Any]) -> dict[str, Any]:
    from local_webpage_access.models import InstanceManifest

    iid = str(row.get("id") or "")
    manifest = None
    manifest_path = Path(workspace.app_manifest_path(iid))
    manifest_error = None
    manifest_identity_mismatch = False
    if manifest_path.is_file():
        try:
            manifest = InstanceManifest.load(manifest_path)
            if str(getattr(manifest, "id", "") or "") != iid:
                manifest_identity_mismatch = True
        except Exception as exc:  # noqa: BLE001
            manifest_error = str(exc)
    old_links: list[str] = []
    host_port = None
    runtime = str(row.get("runtime") or "")
    source_ident, source_reason = _manifest_source_identity(workspace, iid, manifest)
    if manifest is not None:
        runtime = str(manifest.runtime.value if hasattr(manifest.runtime, "value") else manifest.runtime)
        if manifest.network is not None:
            host_port = manifest.network.hostPort
            # healthUrl 仅用于健康检查，不是入口路由，不能据此判定外部代理风险。
            for field in ("lanUrl", "routeUrl"):
                value = getattr(manifest.network, field, None)
                if value:
                    old_links.append(str(value))
        if host_port is None and manifest.static is not None:
            host_port = manifest.static.hostPort
        if host_port is None and manifest.container is not None:
            host_port = manifest.container.hostPort
    if host_port is not None:
        old_links.append(f"http://127.0.0.1:{int(host_port)}/")
    data_dir = Path(workspace.app_data(iid))
    data_inventory = _collect_data_inventory(data_dir)
    docker_data = _collect_docker_persistent_refs(workspace, manifest, iid, data_dir)
    data_inventory.extend(docker_data["inventory"])
    data_files = [item["path"] for item in data_inventory]
    old_aliases = _collect_old_aliases(workspace, manifest, iid)
    known_runtimes = {"docker-compose", "shared-static"}
    runtime_known = runtime in known_runtimes
    if runtime == "docker-compose":
        action = "rebuild"
    elif runtime == "shared-static":
        action = "migrate"
    else:
        action = "unsupported"
    valid_port: int | None = None
    with contextlib.suppress(TypeError, ValueError):
        candidate_port = int(host_port) if host_port is not None else None
        if candidate_port is not None and 1 <= candidate_port <= 65535:
            valid_port = candidate_port
    # W09-B23：对照静态/容器/网络配置与实际网关别名盘点外部依赖。
    # 旧别名、路径路由、域名/HTTPS 回源属于去向未知；普通 LAN 直连至少为中等风险，
    # 不能默认低风险，且未知依赖需显式确认后才允许切换。
    external_route_links: list[str] = []
    for link in old_links:
        text = str(link)
        try:
            parsed = urlsplit(text)
        except ValueError:
            external_route_links.append(text)
            continue
        host = parsed.hostname or ""
        path = parsed.path or "/"
        is_plain_ip_port = bool(host) and (
            host.replace(".", "").isdigit() or host in ("localhost", "127.0.0.1")
        ) and parsed.scheme == "http" and path in ("", "/")
        if not is_plain_ip_port:
            external_route_links.append(text)
    if old_aliases or external_route_links:
        risk = "unknown"
    elif old_links:
        risk = "medium"
    else:
        risk = "low"
    external_confirmation_required = risk == "unknown"
    candidate = None
    if valid_port is not None:
        candidate = {
            "loopbackUrl": f"http://127.0.0.1:{valid_port}/",
            "private": [],
            "public": None,
            "note": "需重新授权私网或显式选择公网方式；旧 0.0.0.0 / 旧链接不自动继承",
        }
    return {
        "instanceId": iid,
        "name": row.get("name") or iid,
        "runtime": runtime or "unknown",
        "runtimeKnown": runtime_known,
        "action": action,
        "hasData": bool(data_files),
        "dataFiles": data_files,
        "dataFileCount": len(data_files),
        "dataInventory": data_inventory,
        "dockerVolumes": docker_data["dockerVolumes"],
        "externalBindMounts": docker_data["externalBindMounts"],
        "dataBackupRequired": bool(data_files),
        "manifestPresent": manifest is not None,
        "manifestError": manifest_error,
        "manifestIdentityMismatch": manifest_identity_mismatch,
        "oldLinks": old_links,
        "oldAliases": old_aliases,
        "oldHostPort": host_port,
        "hostPortValid": valid_port is not None,
        "oldPublicMode": row.get("public_mode") or row.get("visibility_public") or None,
        "sourceIdentity": source_ident,
        "sourceIdentityKnown": bool(source_ident),
        "sourceIdentityReason": source_reason,
        "sourceReviewRequired": source_ident is None,
        "externalProxyRisk": risk,
        "externalDependencyConfirmationRequired": external_confirmation_required,
        "externalRouteLinks": external_route_links,
        "newCandidates": candidate,
        "requiresNewAuthorization": True,
    }


def _validate_old_config_ports(old_config: dict[str, Any]) -> tuple[bool, bool, list[str], dict[str, Any]]:
    warnings: list[str] = []
    blocking: list[str] = []
    manager_enabled = old_config.get("managerEnabled", True)
    if not isinstance(manager_enabled, bool):
        manager_enabled = bool(manager_enabled)
    manager_port_raw = old_config.get("managerPort", 17800)
    manager_port: int | None = None
    with contextlib.suppress(TypeError, ValueError):
        value = int(manager_port_raw)
        if 1 <= value <= 65535:
            manager_port = value
    if manager_enabled and manager_port is None:
        blocking.append("invalid_manager_port: 管理端口无效，无法承诺管理恢复地址")
    if not manager_enabled:
        warnings.append("管理服务在旧配置中已禁用；不承诺管理恢复地址")
        management = {
            "enabled": False,
            "loopbackUrl": None,
            "hint": "旧配置禁用管理服务；需要时迁移后手动启用并重新配置管理范围",
        }
        return bool(manager_enabled), bool(manager_port), blocking, management
    management = {
        "enabled": True,
        "loopbackUrl": (
            f"http://127.0.0.1:{manager_port}/" if manager_port is not None else None
        ),
        "hint": "切换后管理仅本机回环可恢复；远程管理须重新配置并确认",
    }
    return True, bool(manager_port), blocking, management


def _classification_without_db(
    workspace: Any,
    old_config: dict[str, Any],
    journal: dict[str, Any] | None,
    journal_error: str | None,
) -> str:
    if journal_error:
        return "recovery_required"
    if journal and str(journal.get("status") or "") in MIGRATION_UNRESOLVED_STATES:
        return "recovery_required"
    if old_config.get("visibility") is not None:
        return "current"
    if Path(workspace.config_path).is_file() or Path(workspace.db_path).is_file():
        return "legacy"
    return "new"


def detect_migration_inputs(workspace: Any) -> dict[str, Any]:
    # W09-10：必须先判定活动 WAL/旁路，再决定是否触碰 SQLite；活动 WAL 时
    # 预览只做文件系统与配置只读盘点，禁止任何数据库读取。
    journal, journal_error = read_journal_detailed(workspace)
    old_config = _read_old_config(workspace)
    wal_active = _wal_active(workspace)
    db_path = Path(workspace.db_path)
    db_error: str | None = None
    schema_version: int | None = None
    if wal_active:
        classification = _classification_without_db(workspace, old_config, journal, journal_error)
    else:
        classification = classify_workspace(Path(workspace.root))
        schema_version = _db_schema_version(db_path)
        if db_path.is_file() and schema_version is None:
            db_error = _db_read_error(db_path) or "数据库无法读取 schema_version"
    # DB 已切换时允许系统拉起服务，但中断的自启安装仍须显式续跑。
    if journal and journal.get("status") == "autostart_pending":
        classification = "recovery_required"
    autostart_manifest, autostart_error = _read_autostart_detailed(workspace)
    return {
        "classification": classification,
        "schemaVersion": schema_version,
        "oldConfig": {
            "managerHost": old_config.get("managerHost"),
            "managerEnabled": old_config.get("managerEnabled", True),
            "instanceBindHost": old_config.get("instanceBindHost"),
            "staticGateway": old_config.get("staticGateway"),
            "staticGatewayPort": old_config.get("staticGatewayPort"),
            "managerPort": old_config.get("managerPort"),
            "hasVisibility": old_config.get("visibility") is not None,
        },
        "oldAutostart": autostart_manifest,
        "autostartError": autostart_error,
        "journalStatus": journal.get("status") if journal else None,
        "journal": journal,
        "journalError": journal_error,
        "dbError": db_error,
        "walActive": wal_active,
        "dbPresent": db_path.is_file(),
    }


def _journal_unresolved(workspace: Any, journal: dict[str, Any] | None) -> bool:
    return bool(
        journal and journal.get("status") in (*MIGRATION_UNRESOLVED_STATES, "autostart_pending")
    )


def _probe_targets(port: int, hosts: list[str] | None = None) -> list[tuple[int, tuple[Any, ...]]]:
    import ipaddress

    targets: list[tuple[int, tuple[Any, ...]]] = []
    seen: set[tuple[int, tuple[Any, ...]]] = set()

    def add(family: int, sockaddr: tuple[Any, ...]) -> None:
        key = (int(family), tuple(sockaddr))
        if key not in seen:
            seen.add(key)
            targets.append((int(family), tuple(sockaddr)))

    add(socket.AF_INET, ("127.0.0.1", port))
    try:
        add(socket.AF_INET6, ("::1", port))
    except OSError:
        pass
    try:
        for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(
            socket.gethostname(), port, socket.AF_UNSPEC, socket.SOCK_STREAM
        ):
            if family in (socket.AF_INET, socket.AF_INET6):
                add(family, sockaddr)
    except OSError:
        pass
    for host in hosts or []:
        raw = str(host or "").strip().strip("[]")
        if not raw or raw in ("0.0.0.0", "::", "*"):
            continue
        if "%" in raw:
            raw = raw.split("%", 1)[0]
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            pass
        try:
            for family, _type, _proto, _canon, sockaddr in socket.getaddrinfo(
                raw, port, socket.AF_UNSPEC, socket.SOCK_STREAM
            ):
                if family in (socket.AF_INET, socket.AF_INET6):
                    add(family, sockaddr)
        except OSError:
            continue
    return targets


def _timed_tcp_open(
    port: Any, *, timeout: float = 0.15, hosts: list[str] | None = None
) -> bool:
    """只读探测端口是否已有监听（connect 探测，覆盖 IPv4/IPv6 与本地地址）。

    使用 connect 而非仅绑定 127.0.0.1：真实监听（含 0.0.0.0、::、::1 或
    仅 LAN 地址）连接会成功，而刚关闭后的 TIME_WAIT 连接会立即 ECONNREFUSED，
    不会被误判。无法明确拒绝（超时/权限等）按保守视为仍占用。
    """
    try:
        number = int(port)
    except (TypeError, ValueError):
        return False
    if not 1 <= number <= 65535:
        return False
    for family, sockaddr in _probe_targets(number, hosts):
        probe = socket.socket(family, socket.SOCK_STREAM)
        try:
            probe.settimeout(timeout)
            probe.connect(sockaddr)
            return True
        except ConnectionRefusedError:
            continue
        except OSError as exc:
            import errno

            if exc.errno in (
                errno.ECONNREFUSED,
                errno.ENETUNREACH,
                errno.EHOSTUNREACH,
                errno.EAFNOSUPPORT,
                errno.EADDRNOTAVAIL,
                errno.EINVAL,
            ):
                continue
            # 超时/权限/重置等无法证明端口空闲，按占用处理（fail-closed）。
            return True
        finally:
            probe.close()
    return False


def _pid_alive(pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if value <= 0:
        return False
    try:
        from local_webpage_access.daemon import is_pid_alive as _daemon_pid_alive

        return bool(_daemon_pid_alive(value))
    except Exception:  # noqa: BLE001
        try:
            os.kill(value, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


def _service_pid_matches(workspace: Any, service: str, pid: Any) -> bool:
    try:
        value = int(pid)
    except (TypeError, ValueError):
        return False
    if not _pid_alive(value):
        return False
    module = {
        "manager": "local_webpage_access.manager_service",
        "gateway": "local_webpage_access.gateway_service",
        "daemon": "local_webpage_access.daemon",
    }.get(service)
    if module is None:
        return True
    try:
        from local_webpage_access.daemon import read_pid_cmdline

        cmdline = read_pid_cmdline(value)
    except Exception:  # noqa: BLE001
        cmdline = None
    if not cmdline:
        # 无法读取命令行时退回存活探测；可读取但不匹配则视为 PID 复用。
        return True
    if module not in cmdline:
        return False
    root_text = str(Path(workspace.root))
    try:
        resolved_text = str(Path(workspace.root).resolve())
    except OSError:
        resolved_text = root_text
    if root_text not in cmdline and resolved_text not in cmdline:
        return False
    return True


def _inspect_old_runtime_processes(workspace: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """只读盘点旧服务进程记录与当前监听端口（W09-12）。"""
    running: list[dict[str, Any]] = []
    run_dir = Path(workspace.run)
    for filename, service in (
        ("manager.json", "manager"),
        ("gateway.json", "gateway"),
        ("daemon.json", "daemon"),
    ):
        data = _read_json_file(run_dir / filename)
        if not data:
            continue
        pid = data.get("pid")
        if _service_pid_matches(workspace, service, pid):
            running.append(
                {
                    "service": service,
                    "pid": int(pid),
                    "stateFile": f"run/{filename}",
                    "enabled": data.get("enabled"),
                }
            )
    return running, []


def _checkpoint_sqlite(db_path: Path) -> None:
    """在停旧/拍快照前尽力 checkpoint WAL，避免残余 WAL 干扰一致性与重入。"""
    if not Path(db_path).is_file():
        return
    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return


def preview_migration(workspace: Any) -> dict[str, Any]:
    """严格只读迁移预览；前后指纹比较证明不写库/不写配置/不重载。"""
    before_fp = _tree_fingerprint(workspace, include_volatile=True)
    input_fp = _tree_fingerprint(workspace, include_volatile=False)
    inputs = detect_migration_inputs(workspace)
    old_config = _read_old_config(workspace)
    classification = inputs["classification"]
    journal = inputs.get("journal")
    blocking: list[str] = []
    warnings: list[str] = []
    projects: list[dict[str, Any]] = []
    diagnostics: dict[str, Any] = {
        "walActive": inputs["walActive"],
        "dbError": inputs.get("dbError"),
        "journalError": inputs.get("journalError"),
        "autostartError": inputs.get("autostartError"),
    }
    if inputs["walActive"]:
        blocking.append("wal_active: 活动 WAL 存在，只读预览无法确认一致性")
    if inputs.get("dbError"):
        blocking.append(f"db_unreadable: 无法读取旧数据库：{inputs['dbError']}")
    if inputs.get("journalError"):
        blocking.append(f"journal_corrupt: {inputs['journalError']}")
    if inputs.get("autostartError"):
        blocking.append(f"autostart_unreadable: {inputs['autostartError']}")
    if classification == "recovery_required":
        if journal and _journal_unresolved(workspace, journal):
            blocking.append(
                f"recovery_required: 工作区存在未完成迁移/恢复状态"
                f"（{journal.get('status')}），需显式 confirm_recovery 重入或执行恢复"
            )
        else:
            blocking.append("recovery_required: 工作区存在未完成切换或冲突标记，需恢复流程")
    elif classification == "current":
        warnings.append("工作区已是当前新模型，无需迁移")
    elif classification == "new":
        warnings.append("工作区尚未包含部署，无需迁移")

    manager_enabled, manager_port_valid, mgmt_blocking, management_recovery = (
        _validate_old_config_ports(old_config)
    )
    blocking.extend(mgmt_blocking)

    disk_dirs = _disk_project_dirs(workspace)
    if inputs["walActive"]:
        registry_rows = None
        registry_error = None
        conflict = {
            "checked": False,
            "hasTables": False,
            "grants": 0,
            "identities": 0,
            "activeGrants": [],
            "activeIdentities": [],
        }
    else:
        registry_rows, registry_error = _read_registry_rows(workspace)
        conflict = _existing_visibility_conflict(workspace)
    if registry_error == "registry_missing":
        if disk_dirs:
            blocking.append(
                "registry_missing: registry 数据库缺失但磁盘仍有部署项目，"
                "无法完成双向对账，拒绝按零项目迁移"
            )
    elif registry_error and registry_error.startswith("registry_unreadable"):
        blocking.append(f"registry_unreadable: registry 数据库无法读取实例清单：{registry_error}")
    if (
        classification in ("legacy", "recovery_required")
        and old_config.get("visibility") is None
        and conflict.get("hasTables")
        and (conflict.get("grants", 0) > 0 or conflict.get("identities", 0) > 0)
    ):
        blocking.append(
            "existing_visibility_state_conflict: 旧配置工作区存在已保存的 v9 授权/身份记录"
            f"（active grants={conflict.get('grants', 0)}, identities={conflict.get('identities', 0)}），"
            "禁止直接迁移继承，需先复核或恢复"
        )

    live_listeners: list[dict[str, Any]] = []
    running_processes, _ = _inspect_old_runtime_processes(workspace)
    if running_processes:
        warnings.append(
            "检测到仍在运行的旧服务进程："
            + ", ".join(f"{p['service']}(pid={p['pid']})" for p in running_processes)
        )
    if classification in ("legacy", "recovery_required"):
        if inputs["walActive"]:
            # WAL 活动时不能可靠读取旧库，但只读预览仍检查磁盘部署。
            pass
        elif registry_rows is not None:
            row_ids = {str(r.get("id") or "") for r in registry_rows}
            orphan_rows: list[dict[str, Any]] = []
            for iid, p in sorted(disk_dirs.items()):
                if iid not in row_ids:
                    blocking.append(f"instance {iid} 存在于磁盘但未登记在 registry")
                    orphan_rows.append({"id": iid, "name": iid, "runtime": ""})
            for row in registry_rows:
                iid = str(row.get("id") or "")
                project = _instance_old_view(workspace, row)
                residual_grants = [
                    g for g in conflict.get("activeGrants", []) if g.get("instanceId") == iid
                ]
                residual_identities = [
                    x for x in conflict.get("activeIdentities", []) if x.get("instanceId") == iid
                ]
                if residual_grants or residual_identities:
                    project["residualVisibilityGrants"] = residual_grants
                    project["residualVisibilityIdentity"] = (
                        residual_identities[0] if residual_identities else None
                    )
                    if project["oldPublicMode"] is None:
                        public_grant = next(
                            (g for g in residual_grants if g.get("scope") == "public"), None
                        )
                        if public_grant is not None:
                            project["oldPublicMode"] = public_grant.get("publicMode") or "public"
                        elif residual_identities and residual_identities[0].get("publicMode"):
                            project["oldPublicMode"] = residual_identities[0]["publicMode"]
                        elif residual_grants:
                            project["oldPublicMode"] = residual_grants[0].get("scope")
                if project["manifestIdentityMismatch"]:
                    blocking.append(f"instance {iid} manifest 身份与登记 ID 不一致")
                if not project["manifestPresent"]:
                    blocking.append(f"instance {iid} 缺少可读 manifest")
                if not project["hostPortValid"]:
                    blocking.append(
                        f"instance {iid} 端口无效或缺失（{project.get('oldHostPort')!r}），"
                        "没有有效替代入口"
                    )
                    project["newCandidates"] = None
                if project["dataBackupRequired"]:
                    blocking.append(f"instance {iid} 含持久数据，切换前需显式确认备份")
                if project["externalProxyRisk"] == "unknown":
                    warnings.append(
                        f"instance {iid} 旧别名/直连可能被外部代理或旧书签引用，需确认去向"
                    )
                    blocking.append(
                        f"instance {iid} 旧别名/外部代理依赖去向未知，需显式确认后再切换"
                    )
                elif project["externalProxyRisk"] == "medium":
                    warnings.append(
                        f"instance {iid} 存在旧 LAN 直连入口，切换后需重新授权或通知使用者"
                    )
                if not project.get("runtimeKnown", True):
                    blocking.append(
                        f"instance {iid} runtime 未知（{project.get('runtime')!r}），"
                        "去向不明拒绝切换"
                    )
                if not project.get("sourceIdentityKnown"):
                    warnings.append(
                        f"instance {iid} 缺少可核实来源身份"
                        f"（{project.get('sourceIdentityReason')}），切换后公网发布需复核"
                    )
                    blocking.append(
                        f"instance {iid} 来源身份未知（{project.get('sourceIdentityReason')}），"
                        "需显式确认来源复核后再切换"
                    )
                projects.append(project)
            # 未登记的磁盘 manifest 也进入项目清单，避免清单漏项。
            for orphan in orphan_rows:
                orphan_project = _instance_old_view(workspace, orphan)
                orphan_project["unregistered"] = True
                if not orphan_project["manifestPresent"]:
                    blocking.append(
                        f"instance {orphan['id']} 存在于磁盘但未登记在 registry 且 manifest 不可读"
                    )
                projects.append(orphan_project)
            projects.sort(key=lambda item: str(item.get("instanceId") or ""))
            # 运行中旧监听只读盘点（连通探测不写盘）。
            live_listeners: list[dict[str, Any]] = []
            for p in projects:
                if not p.get("hostPortValid"):
                    continue
                hp = int(p["oldHostPort"])
                if _timed_tcp_open(hp):
                    p["oldListenerActive"] = True
                    live_listeners.append(
                        {
                            "owner": "instance",
                            "instanceId": p["instanceId"],
                            "port": hp,
                            "host": "127.0.0.1",
                        }
                    )
                else:
                    p["oldListenerActive"] = False
            tracked_process_names = {
                str(item.get("service") or "") for item in running_processes
            }
            run_dir = Path(workspace.run)
            if (
                manager_enabled
                and manager_port_valid
                and (
                    "manager" in tracked_process_names
                    or (run_dir / "manager.json").is_file()
                )
                and _timed_tcp_open(old_config.get("managerPort", 17800))
            ):
                live_listeners.append(
                    {
                        "owner": "manager",
                        "port": int(old_config.get("managerPort", 17800)),
                        "host": "127.0.0.1",
                    }
                )
            gateway_port_for_probe = old_config.get("staticGatewayPort", 8080)
            if (
                (
                    "gateway" in tracked_process_names
                    or (run_dir / "gateway.json").is_file()
                )
                and _timed_tcp_open(gateway_port_for_probe)
            ):
                live_listeners.append(
                    {
                        "owner": "gateway",
                        "port": int(gateway_port_for_probe),
                        "host": "127.0.0.1",
                    }
                )
            if live_listeners:
                warnings.append(
                    "检测到运行中的旧监听端口："
                    + ", ".join(str(item["port"]) for item in live_listeners[:8])
                    + "；切换前会停旧并核验端口已释放"
                )
            # 端口范围/冲突与管理端口占用校验（W09-B14）。
            port_owners: dict[int, list[str]] = {}
            for p in projects:
                hp = p.get("oldHostPort")
                if p.get("hostPortValid"):
                    port_owners.setdefault(int(hp), []).append(p["instanceId"])
            for port, owners in sorted(port_owners.items()):
                if len(owners) > 1:
                    blocking.append(
                        f"host_port_conflict: 实例 {', '.join(owners)} 共用同一端口 {port}"
                    )
                    for p in projects:
                        if p["instanceId"] in owners:
                            p["hostPortConflict"] = True
                            p["newCandidates"] = None
                if manager_enabled and manager_port_valid and port == int(old_config.get("managerPort", 17800)):
                    blocking.append(
                        f"host_port_conflict: 实例 {', '.join(owners)} 端口 {port} 与管理端口冲突"
                    )
                gateway_port_raw = old_config.get("staticGatewayPort", 8080)
                with contextlib.suppress(TypeError, ValueError):
                    if gateway_port_raw is not None and port == int(gateway_port_raw):
                        blocking.append(
                            f"host_port_conflict: 实例 {', '.join(owners)} 端口 {port} 与网关入口端口冲突"
                        )
        elif registry_error == "registry_missing" and not disk_dirs:
            warnings.append("没有 registry 数据库，将只切换配置与模型标记")
        elif registry_error is None and not registry_rows:
            if not disk_dirs:
                warnings.append("registry 中没有实例，将只切换配置与模型标记")

    plan_payload = {
        "classification": classification,
        "existingVisibilityConflict": conflict,
        "workspaceKey": str(Path(workspace.root).resolve()),
        "inputFingerprint": input_fp,
        "schemaVersion": inputs["schemaVersion"],
        "oldConfig": inputs["oldConfig"],
        "oldAutostart": inputs["oldAutostart"],
        "journalStatus": inputs["journalStatus"],
        "runningProcesses": sorted(
            running_processes, key=lambda item: (str(item.get("service")), int(item.get("pid") or 0))
        ),
        "liveListeners": sorted(
            live_listeners,
            key=lambda item: (str(item.get("owner")), int(item.get("port") or 0), str(item.get("instanceId") or "")),
        ),
        "projects": projects,
        "managementRecovery": management_recovery,
        "noAutoPublic": True,
        "newApplicationDefault": "local（仅新实例；旧公网/0.0.0.0 不继承）",
    }
    digest = digest_payload(plan_payload)
    after_fp = _tree_fingerprint(workspace)
    return {
        "readOnly": True,
        "canPreview": not (
            inputs["walActive"]
            or inputs.get("dbError")
            or inputs.get("journalError")
            or inputs.get("autostartError")
        ),
        "diagnostics": diagnostics,
        "classification": classification,
        "schemaVersion": inputs["schemaVersion"],
        "oldConfig": inputs["oldConfig"],
        "oldAutostart": inputs["oldAutostart"],
        "journalStatus": inputs["journalStatus"],
        "existingVisibilityConflict": conflict,
        "projects": projects,
        "blockingReasons": blocking,
        "errors": blocking,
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
        "managementRecovery": management_recovery,
        "runningProcesses": running_processes,
        "liveListeners": live_listeners,
        "oldListeners": live_listeners,
        "oldProcesses": running_processes,
        "noAutoPublic": True,
        "newApplicationDefault": plan_payload["newApplicationDefault"],
        "confirmationDigest": digest,
        "beforeFingerprint": before_fp,
        "afterFingerprint": after_fp,
        "inputFingerprint": input_fp,
        "fingerprintUnchanged": before_fp == after_fp,
    }


def _set_loopback_config_fields(workspace: Any) -> None:
    """把 managerHost / instanceBindHost 收敛到 127.0.0.1（W09-4）。

    兼容旧配置省略两个字段、quoted 标量及顶层 flow/JSON 写法：先保留注释的
    行级替换，若解析后仍不是回环则按 YAML 结构重写（block 缺失键追加，flow
    根整体安全序列化），并最终校验两字段均生效。
    """
    import yaml
    from yaml.nodes import MappingNode

    from local_webpage_access.atomic_io import atomic_write_text
    from local_webpage_access.config_edit import config_save_lock

    path = Path(workspace.config_path)
    with config_save_lock(path):
        text = path.read_text(encoding="utf-8")
        try:
            existing = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise MigrationError(f"配置文件无法解析，不能写入回环监听字段：{exc}") from exc
        if not isinstance(existing, dict):
            raise MigrationError("配置文件顶层不是映射，不能写入回环监听字段")
        try:
            root_node = yaml.compose(text, Loader=yaml.SafeLoader)
        except yaml.YAMLError as exc:
            raise MigrationError(f"配置文件无法解析，不能写入回环监听字段：{exc}") from exc
        is_flow_root = isinstance(root_node, MappingNode) and bool(root_node.flow_style)
        updated_text = text
        for key in ("managerHost", "instanceBindHost"):
            updated_text = re.sub(
                rf"(?m)^(\s*{key}:\s*)(?:['\"])?[^'\"\s#]+(?:['\"])?",
                r"\g<1>127.0.0.1",
                updated_text,
                count=1,
            )
        try:
            after_regex = yaml.safe_load(updated_text)
            after_regex_ok = isinstance(after_regex, dict)
        except yaml.YAMLError:
            after_regex = None
            after_regex_ok = False
        if not after_regex_ok or any(
            after_regex.get(key) != "127.0.0.1"
            for key in ("managerHost", "instanceBindHost")
        ):
            data = dict(after_regex if isinstance(after_regex, dict) else existing)
            missing_keys: list[str] = []
            for key in ("managerHost", "instanceBindHost"):
                if key not in data:
                    missing_keys.append(key)
                data[key] = "127.0.0.1"
            if is_flow_root:
                updated_text = yaml.safe_dump(
                    data, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
            elif missing_keys:
                addition = "".join(
                    f"{key}: 127.0.0.1\n" for key in missing_keys
                )
                # YAML 文档结束标记 ``...`` 之后追加内容会形成非法多文档。
                doc_end = re.search(r"(?m)^\.\.\.\s*$", updated_text)
                if doc_end:
                    before = updated_text[: doc_end.start()]
                    after = updated_text[doc_end.start() :]
                    if before and not before.endswith("\n"):
                        before += "\n"
                    updated_text = before + addition + after
                else:
                    prefix = (
                        updated_text
                        if updated_text.endswith("\n")
                        else updated_text + "\n"
                    )
                    updated_text = prefix + addition
            else:
                # 块状文档但字段值写法未被行级正则命中（例如复杂引号），
                # 保留注释重写整份文档。
                updated_text = yaml.safe_dump(
                    data, allow_unicode=True, sort_keys=False, default_flow_style=False
                )
        try:
            final = yaml.safe_load(updated_text)
        except yaml.YAMLError as exc:
            raise MigrationError(f"回环监听字段写入后配置无法解析：{exc}") from exc
        if (
            not isinstance(final, dict)
            or final.get("managerHost") != "127.0.0.1"
            or final.get("instanceBindHost") != "127.0.0.1"
        ):
            raise MigrationError("回环监听字段写入校验失败")
        atomic_write_text(path, updated_text)


def _backup_sqlite(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        destination.unlink()
    # source 使用普通读写连接以读取 WAL 中已提交但尚未 checkpoint 的数据；
    # destination 由 SQLite backup API 生成一致性单文件快照（W09-B04）。
    src = sqlite3.connect(str(source), timeout=10.0)
    dst = sqlite3.connect(str(destination), timeout=10.0)
    try:
        src.backup(dst)
        with contextlib.suppress(sqlite3.Error):
            dst.execute("PRAGMA journal_mode=DELETE")
        row = dst.execute("PRAGMA integrity_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            raise MigrationError(
                f"数据库快照完整性校验失败：{row[0] if row else 'unknown'}",
                code="snapshot_invalid",
            )
    except MigrationError:
        raise
    except sqlite3.Error as exc:
        raise MigrationError(f"数据库快照失败：{exc}", code="snapshot_failed") from exc
    finally:
        src.close()
        dst.close()


def _walk_snapshot_entries(target: Path) -> tuple[dict[str, dict[str, Any]], list[str]]:
    files: dict[str, dict[str, Any]] = {}
    dirs: list[str] = []
    for path in sorted(target.rglob("*")):
        rel = path.relative_to(target).as_posix()
        if rel == SNAPSHOT_MANIFEST:
            continue
        if path.is_dir():
            dirs.append(rel)
        elif path.is_file():
            files[rel] = {"size": path.stat().st_size, "sha256": _hash_file(path)}
    return files, dirs


def _snapshot_workspace(
    workspace: Any,
    projects: list[dict[str, Any]],
    *,
    workspace_id: str,
    batch_id: str,
    old_autostart: list[str] | None = None,
) -> dict[str, Any]:
    """在临时目录构造一致性快照，校验后原子替换，并保留上一份良好快照。"""
    target = snapshot_dir(workspace)
    work = target.with_name(f"{target.name}.tmp-{uuid.uuid4().hex[:10]}")
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)
    try:
        config_path = Path(workspace.config_path)
        db_path = Path(workspace.db_path)
        gw_dir = Path(workspace.static_gateway)
        present: dict[str, Any] = {
            "config": config_path.is_file(),
            "database": db_path.is_file(),
            "staticGateway": gw_dir.is_dir(),
            "projects": {},
            "autostartServices": list(old_autostart or []),
        }
        if config_path.is_file():
            shutil.copy2(config_path, work / "local-web.yml")
        if db_path.is_file():
            _backup_sqlite(db_path, work / "registry.db")
        for project in projects:
            iid = str(project["instanceId"])
            app_dir = Path(workspace.app_dir(iid))
            manifest = Path(workspace.app_manifest_path(iid))
            directories: list[str] = []
            root_files: list[str] = []
            if app_dir.is_dir():
                directories = sorted(
                    child.name
                    for child in app_dir.iterdir()
                    if child.is_dir() and child.name != "logs"
                )
                root_files = sorted(
                    child.name
                    for child in app_dir.iterdir()
                    if child.is_file() and child.name != "local-web.json"
                )
            entry: dict[str, Any] = {
                "manifest": manifest.is_file(),
                "directories": directories,
                "rootFiles": root_files,
                "dockerVolumes": list(project.get("dockerVolumes") or []),
                "externalBindMounts": list(project.get("externalBindMounts") or []),
            }
            for key in ("data", "docker", "current", "public", "source"):
                entry[key] = key in directories
            present["projects"][iid] = entry
            dest = work / "apps" / iid
            if entry["manifest"]:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(manifest, dest / "local-web.json")
            for dirname in directories:
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copytree(app_dir / dirname, dest / dirname)
            if root_files:
                root_dest = dest / "root-files"
                root_dest.mkdir(parents=True, exist_ok=True)
                for filename in root_files:
                    shutil.copy2(app_dir / filename, root_dest / filename)
        if gw_dir.is_dir():
            shutil.copytree(gw_dir, work / "static-gateway")
        # 保存 run/ 下可恢复运行态文件（排除迁移自身目录/日志/锁），
        # 以便恢复时清理新版生成的状态文件（如 visibility-gateway-state.json）。
        run_dir = Path(workspace.run)
        copied_run_files: list[str] = []
        if run_dir.is_dir():
            protected_top = {
                SNAPSHOT_DIR,
                RESTORE_STAGING_DIR,
                RESTORE_ROLLBACK_DIR,
                JOURNAL_FILENAME,
            }
            for path in sorted(run_dir.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(run_dir)
                top = rel.parts[0] if rel.parts else ""
                if top in protected_top or top.startswith(SNAPSHOT_DIR):
                    continue
                if path.name == "visibility-operation.lock" or path.name.endswith(".lock"):
                    continue
                dest = work / "run" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
                copied_run_files.append(rel.as_posix())
        if old_autostart:
            # 停旧/卸载自启之后才拍快照，因此显式把停旧前读取的旧自启清单写入快照。
            autostart_dest = work / "run" / "autostart.json"
            autostart_dest.parent.mkdir(parents=True, exist_ok=True)
            autostart_dest.write_text(
                json.dumps({"version": 1, "services": list(old_autostart)}, ensure_ascii=False, indent=2)
                + "\n",
                encoding="utf-8",
            )
            if "autostart.json" not in copied_run_files:
                copied_run_files.append("autostart.json")
        present["runFiles"] = sorted(copied_run_files)
        files, dirs = _walk_snapshot_entries(work)
        data_inventory: dict[str, list[dict[str, Any]]] = {}
        for iid in present["projects"]:
            prefix = f"apps/{iid}/data/"
            inventory = []
            for rel, meta in sorted(files.items()):
                if rel.startswith(prefix):
                    inventory.append(
                        {
                            "path": rel[len(prefix) :],
                            "size": meta["size"],
                            "sha256": meta["sha256"],
                        }
                    )
            data_inventory[iid] = inventory
        manifest_payload = {
            "version": 2,
            "workspaceId": workspace_id,
            "batchId": batch_id,
            "createdAt": now_iso(),
            "paths": present,
            "files": files,
            "directories": dirs,
            "dataInventory": data_inventory,
        }
        manifest_tmp = work / (SNAPSHOT_MANIFEST + ".tmp")
        manifest_tmp.write_text(
            json.dumps(manifest_payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        manifest_tmp.replace(work / SNAPSHOT_MANIFEST)
        # 原子替换：仅在新快照完整后才移动旧快照为 .previous，失败不破坏原快照。
        previous = target.with_name(target.name + ".previous")
        if target.exists():
            if previous.exists():
                shutil.rmtree(previous)
            target.rename(previous)
        work.rename(target)
    except Exception:
        if work.exists():
            shutil.rmtree(work, ignore_errors=True)
        raise
    return {
        "snapshotDir": SNAPSHOT_RELATIVE,
        "records": sorted(list(files) + dirs),
        "fileCount": len(files),
        "createdAt": manifest_payload["createdAt"],
        "batchId": batch_id,
    }

def _safe_snapshot_rel(rel: str) -> str:
    raw = str(rel or "")
    if not raw or raw.startswith("/") or "\\" in raw:
        raise MigrationError(f"快照包含非法路径：{raw!r}", code="snapshot_invalid")
    p = Path(raw)
    if any(part in ("", ".", "..") for part in p.parts):
        raise MigrationError(f"快照包含非法路径：{raw!r}", code="snapshot_invalid")
    return p.as_posix()


def _validate_snapshot(
    workspace: Any, journal: dict[str, Any]
) -> tuple[Path, dict[str, Any]]:
    root = Path(workspace.root).resolve()
    snapshot_info = journal.get("snapshot") if isinstance(journal.get("snapshot"), dict) else {}
    raw_dir = str(snapshot_info.get("snapshotDir") or SNAPSHOT_RELATIVE)
    rel_path = Path(raw_dir)
    if rel_path.is_absolute():
        raise MigrationError(
            "迁移快照路径必须是工作区内相对路径，拒绝读取工作区外目录",
            code="snapshot_path_invalid",
        )
    candidate = (root / rel_path).resolve()
    if not candidate.is_relative_to(root):
        raise MigrationError("迁移快照路径越界", code="snapshot_path_invalid")
    if not candidate.is_dir():
        raise MigrationError("找不到迁移快照，无法恢复", code="snapshot_missing")
    manifest = _read_json_file(candidate / SNAPSHOT_MANIFEST)
    if manifest is None:
        raise MigrationError("迁移快照清单缺失或损坏", code="snapshot_invalid")
    if int(manifest.get("version") or 0) != 2:
        raise MigrationError("迁移快照版本不受支持", code="snapshot_invalid")
    if str(manifest.get("workspaceId") or "") != str(journal.get("workspaceId") or ""):
        raise MigrationError("迁移快照不属于当前工作区", code="snapshot_ownership_mismatch")
    if str(manifest.get("batchId") or "") != str(journal.get("batchId") or ""):
        raise MigrationError("迁移快照批次与迁移日志不一致", code="snapshot_ownership_mismatch")
    files = manifest.get("files")
    dirs = manifest.get("directories")
    if not isinstance(files, dict) or not isinstance(dirs, list):
        raise MigrationError("迁移快照清单结构无效", code="snapshot_invalid")
    for rel, meta in files.items():
        safe = _safe_snapshot_rel(rel)
        path = candidate / safe
        if not path.is_file():
            raise MigrationError(f"迁移快照文件缺失：{rel}", code="snapshot_incomplete")
        if not isinstance(meta, dict):
            raise MigrationError(f"迁移快照文件摘要无效：{rel}", code="snapshot_invalid")
        try:
            size = path.stat().st_size
            digest = _hash_file(path)
        except OSError as exc:
            raise MigrationError(
                f"迁移快照文件无法读取：{rel}（{exc}）", code="snapshot_incomplete"
            ) from exc
        if size != meta.get("size") or digest != meta.get("sha256"):
            raise MigrationError(f"迁移快照文件摘要不匹配：{rel}", code="snapshot_incomplete")
    for rel in dirs:
        safe = _safe_snapshot_rel(rel)
        if not (candidate / safe).is_dir():
            raise MigrationError(f"迁移快照目录缺失：{rel}", code="snapshot_incomplete")
    paths = manifest.get("paths")
    if not isinstance(paths, dict):
        raise MigrationError("迁移快照存在性清单无效", code="snapshot_invalid")
    if bool(paths.get("config")) != (candidate / "local-web.yml").is_file():
        raise MigrationError("迁移快照配置存在性与清单不一致", code="snapshot_incomplete")
    if bool(paths.get("database")) != (candidate / "registry.db").is_file():
        raise MigrationError("迁移快照数据库存在性与清单不一致", code="snapshot_incomplete")
    if bool(paths.get("staticGateway")) != (candidate / "static-gateway").is_dir():
        raise MigrationError("迁移快照网关目录存在性与清单不一致", code="snapshot_incomplete")
    projects = paths.get("projects")
    if not isinstance(projects, dict):
        raise MigrationError("迁移快照项目清单无效", code="snapshot_invalid")
    for iid, entry in projects.items():
        if not isinstance(entry, dict):
            raise MigrationError(f"迁移快照项目记录无效：{iid}", code="snapshot_invalid")
        base = candidate / "apps" / str(iid)
        if bool(entry.get("manifest")) != (base / "local-web.json").is_file():
            raise MigrationError(f"迁移快照缺少项目 manifest：{iid}", code="snapshot_incomplete")
        if "directories" in entry:
            listed = entry.get("directories")
            if not isinstance(listed, list):
                raise MigrationError(f"迁移快照项目目录清单无效：{iid}", code="snapshot_invalid")
            for dirname in listed:
                safe_dir = _safe_snapshot_rel(str(dirname))
                if "/" in safe_dir and len(Path(safe_dir).parts) > 1:
                    raise MigrationError(f"迁移快照目录名非法：{dirname}", code="snapshot_invalid")
                if not (base / safe_dir).is_dir():
                    raise MigrationError(
                        f"迁移快照缺少项目目录：{iid}/{safe_dir}", code="snapshot_incomplete"
                    )
        else:
            if bool(entry.get("data")) != (base / "data").is_dir():
                raise MigrationError(f"迁移快照缺少项目数据目录：{iid}", code="snapshot_incomplete")
            if bool(entry.get("docker")) != (base / "docker").is_dir():
                raise MigrationError(f"迁移快照缺少项目生成目录：{iid}", code="snapshot_incomplete")
        if "rootFiles" in entry:
            listed_files = entry.get("rootFiles")
            if not isinstance(listed_files, list):
                raise MigrationError(f"迁移快照项目根文件清单无效：{iid}", code="snapshot_invalid")
            for filename in listed_files:
                safe_file = _safe_snapshot_rel(str(filename))
                if "/" in safe_file:
                    raise MigrationError(f"迁移快照根文件名非法：{filename}", code="snapshot_invalid")
                if not (base / "root-files" / safe_file).is_file():
                    raise MigrationError(
                        f"迁移快照缺少项目根文件：{iid}/{safe_file}", code="snapshot_incomplete"
                    )
    return candidate, manifest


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


def _result_failed(result: Any) -> bool:
    if result is False:
        return True
    if isinstance(result, tuple) and result and result[0] is False:
        return True
    if isinstance(result, dict) and result.get("ok") is False:
        return True
    return False


def _step(journal: dict[str, Any], name: str, *, action: str | None = None) -> dict[str, Any]:
    steps = journal.setdefault("steps", [])
    for existing in steps:
        if isinstance(existing, dict) and existing.get("name") == name:
            if action is not None:
                existing.setdefault("action", action)
            return existing
    step: dict[str, Any] = {"name": name, "status": "pending"}
    if action is not None:
        step["action"] = action
    steps.append(step)
    return step


def _step_succeeded(journal: dict[str, Any], name: str) -> bool:
    return any(
        isinstance(s, dict) and s.get("name") == name and s.get("status") == "succeeded"
        for s in journal.get("steps") or []
    )


def _step_begin(workspace: Any, journal: dict[str, Any], name: str, *, action: str | None = None) -> dict[str, Any]:
    step = _step(journal, name, action=action)
    step["status"] = "running"
    step.pop("error", None)
    journal["updatedAt"] = now_iso()
    _write_journal(workspace, journal)
    return step


def _step_finish(workspace: Any, journal: dict[str, Any], step: dict[str, Any]) -> None:
    step["status"] = "succeeded"
    journal["updatedAt"] = now_iso()
    _write_journal(workspace, journal)


def _default_stop_old(workspace: Any, info: dict[str, Any] | None = None) -> bool:
    """正式 CLI 停旧：停 daemon/manager/gateway/builtin/旧容器，不修改旧服务意图。"""
    return _stop_workspace_services(workspace, stop_containers=True)


def _stop_workspace_services(workspace: Any, *, stop_containers: bool) -> bool:
    ok = True
    try:
        config = load_config(workspace)
    except Exception:  # noqa: BLE001
        config = None
        ok = False
    try:
        from local_webpage_access.daemon import stop_daemon_internal

        if not stop_daemon_internal(workspace):
            ok = False
    except Exception:  # noqa: BLE001
        ok = False
    try:
        from local_webpage_access.manager_service import stop_manager_internal

        if not stop_manager_internal(workspace):
            ok = False
    except Exception:  # noqa: BLE001
        ok = False
    if config is not None:
        try:
            from local_webpage_access.gateway_service import stop_gateway_internal
            from local_webpage_access.static_gateway import StaticGateway

            try:
                StaticGateway(workspace, config).stop_all_builtin()
            except Exception:  # noqa: BLE001
                ok = False
            if not stop_gateway_internal(workspace, config):
                ok = False
        except Exception:  # noqa: BLE001
            ok = False
    if stop_containers:
        try:
            from local_webpage_access.docker_runtime import DockerError, DockerRuntime
            from local_webpage_access.models import InstanceManifest

            rows: list[dict[str, Any]] = []
            db_path = Path(workspace.db_path)
            if db_path.is_file():
                rows = _old_instances(workspace)
            targets: list[tuple[str, bool]] = []
            for row in rows:
                iid = str(row.get("id") or "")
                runtime_name = str(row.get("runtime") or "")
                manifest_path = Path(workspace.app_manifest_path(iid))
                if runtime_name != "docker-compose" and not manifest_path.is_file():
                    continue
                if manifest_path.is_file():
                    try:
                        manifest = InstanceManifest.load(manifest_path)
                    except Exception:  # noqa: BLE001
                        ok = False
                        continue
                    if getattr(manifest.runtime, "value", manifest.runtime) != "docker-compose":
                        continue
                    status_val = getattr(manifest.status, "value", manifest.status)
                    desired_val = getattr(manifest.desiredState, "value", manifest.desiredState)
                else:
                    status_val = str(row.get("status") or "")
                    desired_val = str(row.get("desired_state") or "")
                active = status_val in ("running", "restarting") or desired_val == "running"
                targets.append((iid, active))
            if targets:
                docker_available = DockerRuntime.is_available()
                if not docker_available:
                    # Docker 不可用不能当作“没有旧容器”：活动实例必须 fail-closed。
                    if any(active for _iid, active in targets):
                        ok = False
                else:
                    runtime = DockerRuntime(workspace)
                    for iid, active in targets:
                        try:
                            exists = runtime.container_id_strict(iid, all_containers=True)
                            if exists:
                                # 删除旧 0.0.0.0 容器，避免仅 stop 后仍残留旧绑定配置。
                                runtime.down(iid)
                        except DockerError:
                            if active:
                                ok = False
                        except Exception:  # noqa: BLE001
                            if active:
                                ok = False
        except Exception:  # noqa: BLE001
            ok = False
    return ok


def _default_stop_new(workspace: Any) -> bool:
    return _stop_workspace_services(workspace, stop_containers=True)


def _wait_tcp(host: str, port: int, *, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=0.5):
                return True
        except OSError:
            time.sleep(0.1)
    return False


def _manifest_desired_running(workspace: Any, instance_id: str) -> bool:
    from local_webpage_access.models import InstanceManifest

    path = Path(workspace.app_manifest_path(instance_id))
    if not path.is_file():
        return True
    try:
        manifest = InstanceManifest.load(path)
        desired = getattr(manifest.desiredState, "value", manifest.desiredState)
        return str(desired) != "stopped"
    except Exception:  # noqa: BLE001
        return True


def _keep_stopped_manifest(
    workspace: Any, registry: Any, instance_id: str
) -> None:
    from local_webpage_access.models import DesiredState, InstanceManifest, Status

    path = Path(workspace.app_manifest_path(instance_id))
    if not path.is_file():
        return
    manifest = InstanceManifest.load(path)
    # 迁移步骤内部临时拉起的服务不得改变原本已停止的启动意图。
    manifest.desiredState = DesiredState.STOPPED
    if manifest.status != Status.PENDING:
        manifest.status = Status.STOPPED
    if manifest.static is not None:
        manifest.static.enabled = False
    manifest.touch()
    manifest.save(path)
    with contextlib.suppress(Exception):
        registry.upsert_from_manifest(manifest)
        registry.update_status(
            instance_id,
            manifest.status.value,
            desired_state=DesiredState.STOPPED.value,
        )
        if manifest.runtime.value == "shared-static":
            registry.set_static_enabled(instance_id, False)


def _default_rebuild_project(workspace: Any, config: Any, project: dict[str, Any]) -> None:
    from local_webpage_access.lifecycle import rebuild_instance, stop_instance_op
    from local_webpage_access.registry import Registry

    iid = str(project["instanceId"])
    desired_running = _manifest_desired_running(workspace, iid)
    reg = Registry(workspace.db_path)
    reg.open(migrate_schema=False)
    try:
        rebuild_instance(workspace, config, reg, iid)
        if not desired_running:
            stop_instance_op(workspace, config, reg, iid)
            _keep_stopped_manifest(workspace, reg, iid)
    finally:
        reg.close()


def _default_migrate_project(workspace: Any, config: Any, project: dict[str, Any]) -> None:
    from local_webpage_access.lifecycle import start_instance
    from local_webpage_access.registry import Registry

    iid = str(project["instanceId"])
    reg = Registry(workspace.db_path)
    reg.open(migrate_schema=False)
    try:
        if not _manifest_desired_running(workspace, iid):
            # W09-B08/B10：原本 stopped 的静态实例迁移后必须保持 stopped，不得强行启动。
            _keep_stopped_manifest(workspace, reg, iid)
            return
        start_instance(workspace, config, reg, iid)
    finally:
        reg.close()


def _default_start_new(workspace: Any, info: dict[str, Any]) -> bool:
    from local_webpage_access.config import load_config
    from local_webpage_access.lifecycle import start_instance
    from local_webpage_access.manager_service import start_manager
    from local_webpage_access.registry import Registry
    from local_webpage_access.visibility_runtime import caddy_available

    config = load_config(workspace)
    reg = Registry(workspace.db_path)
    reg.open(migrate_schema=False)
    try:
        if getattr(config, "managerEnabled", True):
            start_manager(workspace, config)
        gateway_choice = getattr(config, "staticGateway", "caddy") or "caddy"
        if gateway_choice == "caddy":
            if caddy_available():
                from local_webpage_access.gateway_service import start_gateway

                start_gateway(workspace, config, registry=reg)
            else:
                import logging

                logging.getLogger(__name__).warning(
                    "未找到 caddy，无 Caddy 环境按受限 builtin 回退，不启动 Caddy 网关"
                )
        desired_states = info.get("desiredStates")
        if not isinstance(desired_states, dict):
            desired_states = {}
        for project in info.get("projects") or []:
            iid = str(project.get("instanceId") or "")
            if not iid:
                continue
            if iid in desired_states:
                desired_running = bool(desired_states[iid])
            else:
                desired_running = _manifest_desired_running(workspace, iid)
            if desired_running:
                start_instance(workspace, config, reg, iid)
        return True
    finally:
        reg.close()


def _http_probe_ok(url: str, *, timeout: float = 0.8) -> bool:
    import urllib.error

    from local_webpage_access.probe import mark_probe_url, urlopen_no_redirect

    try:
        with urlopen_no_redirect(mark_probe_url(url), timeout=timeout) as response:
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        with exc:
            status = exc.code
    except Exception:  # noqa: BLE001
        return False
    # 登录重定向和受保护的入口有效，但不可跟随跳转到外部站点或把 404 当作成功。
    return 200 <= status < 400 or status in (401, 403)


def _default_verify_project(workspace: Any, project: dict[str, Any]) -> bool:
    candidate = project.get("newCandidates") or {}
    url = str(candidate.get("loopbackUrl") or "")
    port = None
    with contextlib.suppress(ValueError):
        from urllib.parse import urlsplit

        parsed = urlsplit(url)
        port = parsed.port
    if not port:
        return False
    # 旧模型已停止实例不应被要求监听；核验其端口已释放即可。
    desired_stopped = not _manifest_desired_running(
        workspace, str(project["instanceId"])
    )
    if desired_stopped:
        return not _timed_tcp_open(int(port))
    # 运行中实例必须实际返回 HTTP 应用响应，普通占用端口的原始 socket 不算通过。
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if _http_probe_ok(url):
            return True
        time.sleep(0.1)
    return False


def _assert_old_ports_closed(
    workspace: Any,
    projects: list[dict[str, Any]],
    old_config: dict[str, Any] | None = None,
    running_processes_before: list[dict[str, Any]] | None = None,
) -> None:
    """停旧后确认旧项目/管理/网关监听端口已释放，防止旧进程继续接管。"""
    port_hosts: dict[int, set[str]] = {}

    def add_port(port: Any, host: Any = None) -> None:
        try:
            number = int(port)
        except (TypeError, ValueError):
            return
        if not 1 <= number <= 65535:
            return
        hosts = port_hosts.setdefault(number, set())
        if isinstance(host, str) and host.strip():
            hosts.add(host.strip())

    bind_host = old_config.get("instanceBindHost") if isinstance(old_config, dict) else None
    manager_host = old_config.get("managerHost") if isinstance(old_config, dict) else None
    for project in projects:
        if project.get("hostPortValid"):
            add_port(project.get("oldHostPort"), bind_host)
    tracked_services = {
        str(item.get("service") or "") for item in (running_processes_before or [])
    }
    run_dir = Path(workspace.run)
    if isinstance(old_config, dict):
        # W09-C08/B06：管理/网关端口即使没有可验证的 PID 状态也必须核验，
        # 不能因状态文件缺失或 PID 为空放行。
        if old_config.get("managerEnabled", True) is not False:
            add_port(old_config.get("managerPort") or 17800, manager_host)
        if (
            str(old_config.get("staticGateway") or "") == "caddy"
            or "gateway" in tracked_services
            or (run_dir / "gateway.json").is_file()
        ):
            add_port(old_config.get("staticGatewayPort") or 8080, bind_host)
    for port in sorted(port_hosts):
        if not _timed_tcp_open(port, hosts=sorted(port_hosts[port])):
            continue
        raise MigrationError(
            f"旧端口 {port} 在停旧后仍被占用，旧服务未完全退出或已被接管",
            code="old_service_still_running",
        )
    running_after, _ = _inspect_old_runtime_processes(workspace)
    if running_after:
        names = ", ".join(f"{p['service']}(pid={p['pid']})" for p in running_after)
        raise MigrationError(
            f"停旧后仍检测到旧服务进程存活：{names}",
            code="old_service_still_running",
        )


def _verify_management_recovery(workspace: Any, preview: dict[str, Any]) -> bool:
    recovery = preview.get("managementRecovery") or {}
    if not recovery.get("enabled", True):
        return True
    url = str(recovery.get("loopbackUrl") or "")
    if not url:
        return False
    from urllib.parse import urlsplit

    parsed = urlsplit(url)
    if not parsed.port:
        return False
    host = parsed.hostname or "127.0.0.1"
    port = int(parsed.port)
    deadline = time.monotonic() + 3.0
    from local_webpage_access.manager_service import health_matches_workspace

    while time.monotonic() < deadline:
        try:
            if health_matches_workspace(
                host, port, Path(workspace.root), timeout=0.6
            ):
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
    return False


def _compose_port_bindings(text: str) -> list[str]:
    import yaml

    bindings: list[str] = []
    try:
        parsed = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return bindings
    if not isinstance(parsed, dict):
        return bindings
    services = parsed.get("services")
    if not isinstance(services, dict):
        return bindings
    for service in services.values():
        if not isinstance(service, dict):
            continue
        ports = service.get("ports")
        if not isinstance(ports, list):
            continue
        for entry in ports:
            if isinstance(entry, dict):
                # long syntax: published/target/host_ip
                host_ip = str(entry.get("host_ip") or "")
                if not host_ip:
                    bindings.append("<wildcard>")
                elif host_ip not in ("127.0.0.1", "localhost"):
                    bindings.append(host_ip)
                continue
            value = str(entry).strip().strip('"').strip("'")
            value = value.split("/", 1)[0]
            if "0.0.0.0" in value or "[::]" in value:
                bindings.append(value)
                continue
            parts = value.split(":")
            # Docker short syntax: host:container has no host IP -> all interfaces.
            if len(parts) == 2:
                bindings.append(value)
            elif len(parts) >= 3:
                host = parts[-3]
                if host not in ("127.0.0.1", "localhost"):
                    bindings.append(value)
    return bindings


def _verify_compose_artifacts(workspace: Any, project: dict[str, Any]) -> None:
    if project.get("action") != "rebuild":
        return
    iid = str(project["instanceId"])
    compose = Path(workspace.app_compose_path(iid))
    if not compose.is_file():
        return
    try:
        text = compose.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise MigrationError(f"项目 {iid} Compose 无法读取：{exc}") from exc
    # 旧模型通配发布 0.0.0.0 / 裸端口映射不得原样保留到新模型。
    if "0.0.0.0:" in text:
        raise MigrationError(
            f"项目 {iid} Compose 仍绑定旧通配地址 0.0.0.0，重建未完成",
            code="project_artifact_invalid",
        )
    bad_bindings = _compose_port_bindings(text)
    if bad_bindings:
        raise MigrationError(
            f"项目 {iid} Compose 端口发布未收敛到回环：{bad_bindings[:3]}",
            code="project_artifact_invalid",
        )


def _verify_data_integrity(workspace: Any, snapshot_manifest: dict[str, Any]) -> None:
    files = snapshot_manifest.get("files") or {}
    for rel, meta in files.items():
        if not rel.startswith("apps/") or "/data/" not in rel:
            continue
        workspace_path = Path(workspace.root) / rel
        if not workspace_path.is_file():
            raise MigrationError(
                f"项目数据文件丢失：{rel}", code="data_integrity_failed"
            )
        try:
            if workspace_path.stat().st_size != meta.get("size") or _hash_file(
                workspace_path
            ) != meta.get("sha256"):
                raise MigrationError(
                    f"项目数据内容发生变化：{rel}", code="data_integrity_failed"
                )
        except OSError as exc:
            raise MigrationError(
                f"项目数据文件无法读取：{rel}（{exc}）", code="data_integrity_failed"
            ) from exc


def _new_preserved_root(workspace: Any, label: str) -> Path:
    """生成保留目录：不覆盖历史保留副本（W09-C06 不丢数据）。"""
    import datetime as _dt

    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    base = Path(workspace.run) / PRESERVED_DATA_DIR / f"{label}-{stamp}-{uuid.uuid4().hex[:6]}"
    base.mkdir(mode=0o700, parents=True, exist_ok=False)
    return base


def _preserve_path(workspace: Any, source: Path, rel: str, preserve_root: Path) -> str:
    """把待替换/删除的数据移到保留目录，返回相对工作区路径。绝不静默删除。"""
    dest = preserve_root / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(source), str(dest))
    with contextlib.suppress(OSError):
        preserve_root.chmod(0o700)
    return dest.relative_to(Path(workspace.root)).as_posix()


def _restore_data_dirs_from_snapshot(
    workspace: Any,
    snapshot_path: Path,
    snapshot_manifest: dict[str, Any],
    *,
    instance_ids: set[str] | None = None,
) -> list[str]:
    """重入前恢复未完成项目的 data；现有 data 先移入保留目录而非删除（W09-C06）。"""
    preserved: list[str] = []
    preserve_root: Path | None = None
    for iid, entry in (snapshot_manifest.get("paths") or {}).get("projects", {}).items():
        if not isinstance(entry, dict):
            continue
        if instance_ids is not None and str(iid) not in instance_ids:
            continue
        iid = str(iid)
        data_dest = Path(workspace.app_data(iid))
        data_src = snapshot_path / "apps" / iid / "data"
        if not entry.get("data"):
            # 快照本来没有 data 目录：不得移走/删除失败后新写入的数据。
            continue
        if data_dest.exists():
            if preserve_root is None:
                preserve_root = _new_preserved_root(workspace, "resume")
            preserved.append(
                _preserve_path(
                    workspace, data_dest, f"apps/{iid}/data", preserve_root
                )
            )
        if entry.get("data"):
            if not data_src.is_dir():
                raise MigrationError(
                    f"快照缺少项目 {iid} 的数据目录，拒绝恢复覆盖",
                    code="snapshot_incomplete",
                )
            shutil.copytree(data_src, data_dest)
    return preserved


def _snapshot_rel_to_workspace(workspace: Any, rel: str) -> Path:
    root = Path(workspace.root)
    if rel == "local-web.yml":
        return Path(workspace.config_path)
    if rel == "registry.db":
        return Path(workspace.db_path)
    if rel.startswith("static-gateway/") or rel == "static-gateway":
        return root / rel
    if rel.startswith("run/"):
        return root / rel
    parts = Path(rel).parts
    if len(parts) == 4 and parts[0] == "apps" and parts[2] == "root-files":
        return root / "apps" / parts[1] / parts[3]
    if rel.startswith("apps/"):
        return root / rel
    raise MigrationError(f"未知快照路径：{rel}", code="snapshot_invalid")


class _RestoreTransaction:
    """基于同目录重命名的恢复事务：失败时还原目标工作区原状态。"""

    def __init__(self, workspace: Any) -> None:
        self.workspace = workspace
        self.root = Path(workspace.root)
        self.rollback_dir = Path(workspace.run) / RESTORE_ROLLBACK_DIR
        self.moved: list[tuple[Path, Path]] = []
        self.created: list[Path] = []
        self._counter = 0
        self._owned_app_children: set[tuple[str, str]] = set()

    def begin(self) -> None:
        if self.rollback_dir.exists():
            # 上次中断的回滚目录可能仍含用户原件。
            dest = _new_preserved_root(self.workspace, "interrupted")
            self.rollback_dir.rename(dest / "rollback")
        self.rollback_dir.mkdir(parents=True, exist_ok=True)

    def _stash(self, path: Path) -> None:
        if path.exists() or path.is_symlink():
            self._counter += 1
            backup = self.rollback_dir / f"{self._counter:04d}-{path.name}"
            shutil.move(str(path), str(backup))
            self.moved.append((path, backup))

    def _install_file(self, src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.created.append(dest)
        shutil.copy2(src, dest)

    def _install_dir(self, src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        self.created.append(dest)
        shutil.copytree(src, dest)

    def _restorable_run_files(self) -> list[Path]:
        run_dir = Path(self.workspace.run)
        if not run_dir.is_dir():
            return []
        protected_top = {
            SNAPSHOT_DIR,
            RESTORE_STAGING_DIR,
            RESTORE_ROLLBACK_DIR,
            PRESERVED_DATA_DIR,
            JOURNAL_FILENAME,
        }
        result: list[Path] = []
        for path in sorted(run_dir.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(run_dir)
            top = rel.parts[0] if rel.parts else ""
            if top in protected_top or top.startswith(SNAPSHOT_DIR):
                continue
            if path.name == "visibility-operation.lock" or path.name.endswith(".lock"):
                continue
            result.append(path)
        return result

    def apply(self, stage: Path, manifest: dict[str, Any]) -> None:
        paths = manifest.get("paths") or {}
        config_path = Path(self.workspace.config_path)
        self._stash(config_path)
        if paths.get("config"):
            self._install_file(stage / "local-web.yml", config_path)
        db_path = Path(self.workspace.db_path)
        for target in (
            db_path,
            db_path.with_name(db_path.name + "-wal"),
            db_path.with_name(db_path.name + "-shm"),
            db_path.with_name(db_path.name + "-journal"),
        ):
            self._stash(target)
        if paths.get("database"):
            self._install_file(stage / "registry.db", db_path)
        gw_dest = Path(self.workspace.static_gateway)
        self._stash(gw_dest)
        if paths.get("staticGateway"):
            self._install_dir(stage / "static-gateway", gw_dest)
        for iid, entry in (paths.get("projects") or {}).items():
            if not isinstance(entry, dict):
                continue
            iid = str(iid)
            app_root = Path(self.workspace.app_dir(iid))
            dirs = entry.get("directories")
            if not isinstance(dirs, list):
                dirs = [
                    name
                    for name in ("data", "docker")
                    if entry.get(name)
                ]
            root_files = entry.get("rootFiles")
            if not isinstance(root_files, list):
                root_files = []
            if entry.get("manifest"):
                self._owned_app_children.add((iid, "local-web.json"))
            for dirname in dirs:
                self._owned_app_children.add((iid, str(dirname)))
            for filename in root_files:
                self._owned_app_children.add((iid, str(filename)))
            if app_root.is_dir():
                for child in sorted(app_root.iterdir()):
                    # 日志不在快照范围内，恢复时保持原样，不能随回滚目录清理。
                    if child.name == "logs":
                        continue
                    self._stash(child)
            manifest_dest = app_root / "local-web.json"
            if entry.get("manifest"):
                app_root.mkdir(parents=True, exist_ok=True)
                self._install_file(
                    stage / "apps" / iid / "local-web.json", manifest_dest
                )
            for dirname in dirs:
                dest = app_root / str(dirname)
                app_root.mkdir(parents=True, exist_ok=True)
                self._install_dir(stage / "apps" / iid / str(dirname), dest)
            for filename in root_files:
                dest = app_root / str(filename)
                app_root.mkdir(parents=True, exist_ok=True)
                self._install_file(
                    stage / "apps" / iid / "root-files" / str(filename), dest
                )
        # 运行态文件：先暂存当前全部可恢复 run 文件（含新版新增
        # visibility-gateway-state.json），再还原快照记录的文件，确保不残留新版产物。
        run_dir = Path(self.workspace.run)
        for run_file in self._restorable_run_files():
            self._stash(run_file)
        snapshot_run_files = [
            rel[len("run/") :]
            for rel in sorted((manifest.get("files") or {}).keys())
            if str(rel).startswith("run/")
        ]
        for rel_run in snapshot_run_files:
            src = stage / "run" / rel_run
            dest = run_dir / rel_run
            run_dir.mkdir(parents=True, exist_ok=True)
            self._install_file(src, dest)

    def rollback(self) -> None:
        errors: list[str] = []
        for path in reversed(self.created):
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                elif path.exists() or path.is_symlink():
                    path.unlink()
            except OSError as exc:
                errors.append(f"remove {path}: {exc}")
        for original, backup in reversed(self.moved):
            try:
                if original.is_dir():
                    shutil.rmtree(original)
                elif original.exists():
                    original.unlink()
                original.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(backup), str(original))
            except OSError as exc:
                errors.append(f"restore {original}: {exc}")
        if errors:
            raise MigrationError(
                "恢复失败且回滚不完整：" + "; ".join(errors[:5]),
                code="restore_rollback_failed",
            )

    def preserve_user_files(self) -> list[str]:
        """提交前保存用户文件，每次移动后更新回滚路径。"""
        preserved: list[str] = []
        preserve_root: Path | None = None
        for index, (original, backup) in enumerate(self.moved):
            rel = original.relative_to(self.root)
            if len(rel.parts) != 3 or rel.parts[0] != "apps":
                continue
            _, iid, name = rel.parts
            if name != "data" and (iid, name) in self._owned_app_children:
                continue
            if preserve_root is None:
                preserve_root = _new_preserved_root(self.workspace, "restore")
            dest = preserve_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(backup), str(dest))
            self.moved[index] = (original, dest)
            preserved.append(dest.relative_to(self.root).as_posix())
        return preserved


def _validate_restored_workspace(workspace: Any, manifest: dict[str, Any]) -> None:
    for rel, meta in (manifest.get("files") or {}).items():
        target = _snapshot_rel_to_workspace(workspace, rel)
        if not target.is_file():
            raise MigrationError(f"恢复后文件缺失：{rel}", code="restore_incomplete")
        if target.stat().st_size != meta.get("size") or _hash_file(target) != meta.get("sha256"):
            raise MigrationError(f"恢复后文件摘要不匹配：{rel}", code="restore_incomplete")
    paths = manifest.get("paths") or {}
    config_path = Path(workspace.config_path)
    db_path = Path(workspace.db_path)
    if bool(paths.get("config")) != config_path.is_file():
        raise MigrationError("恢复后配置存在性不一致", code="restore_incomplete")
    if bool(paths.get("database")) != db_path.is_file():
        raise MigrationError("恢复后数据库存在性不一致", code="restore_incomplete")
    if bool(paths.get("staticGateway")) != Path(workspace.static_gateway).is_dir():
        raise MigrationError("恢复后网关目录存在性不一致", code="restore_incomplete")
    if db_path.is_file():
        try:
            conn = sqlite3.connect(_sqlite_readonly_uri(db_path), uri=True, timeout=2.0)
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or str(row[0]).lower() != "ok":
                    raise MigrationError("恢复后数据库完整性校验失败", code="restore_incomplete")
            finally:
                conn.close()
        except sqlite3.Error as exc:
            raise MigrationError(
                f"恢复后数据库无法读取：{exc}", code="restore_incomplete"
            ) from exc


@operation_locked
def execute_migration(
    workspace: Any,
    *,
    preview_digest: str,
    backup_confirmed: bool = False,
    confirm_external_dependencies: bool = False,
    confirm_source_review: bool = False,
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
    from local_webpage_access.visibility_runtime import migration_start_window

    preview = preview_migration(workspace)
    if preview["classification"] in ("current", "migrated"):
        return {"changed": False, "status": "already_current", "digest": preview["confirmationDigest"]}
    if preview["confirmationDigest"] != preview_digest:
        raise MigrationError("迁移预览摘要不匹配或已过期，请重新预览", code="stale_preview")
    existing_journal = read_journal(workspace)
    resuming = False
    existing_snapshot: tuple[Path, dict[str, Any]] | None = None
    if preview["classification"] == "recovery_required":
        if not confirm_recovery:
            raise MigrationError(
                "检测到未完成切换/恢复状态，需显式 confirm_recovery 重入", code="recovery_required"
            )
        if not isinstance(existing_journal, dict):
            raise MigrationError(
                "未找到可重入的迁移日志，无法确认中断阶段", code="recovery_required"
            )
        if _journal_unresolved(workspace, existing_journal):
            try:
                existing_snapshot = _validate_snapshot(workspace, existing_journal)
                resuming = True
            except MigrationError as snap_exc:
                # 快照前失败（如 stop_old 失败）且旧库尚未升级/配置尚未改写：
                # 允许重新开始完整切换；已升级/已改配置则不能丢快照强行继续。
                schema_now = _db_schema_version(Path(workspace.db_path))
                old_raw = _read_old_config(workspace)
                if (
                    snap_exc.code in ("snapshot_missing", "snapshot_incomplete", "snapshot_invalid")
                    and (schema_now or 0) < 9
                    and old_raw.get("visibility") is None
                ):
                    resuming = False
                    existing_snapshot = None
                else:
                    raise
        else:
            # 日志不是已知恢复状态但仍被 classify 判为 recovery_required（配置/库冲突）。
            raise MigrationError(
                "工作区处于恢复态且迁移日志不可重入，请先修复或人工恢复",
                code="recovery_required",
            )

    start_new_was_attempted = False
    if resuming and existing_journal is not None:
        for existing_step in existing_journal.get("steps") or []:
            if (
                isinstance(existing_step, dict)
                and existing_step.get("name") == "start_new"
                and existing_step.get("status") in ("succeeded", "failed", "running")
            ):
                start_new_was_attempted = True
                break

    data_projects = [
        p for p in preview["projects"] if p.get("dataBackupRequired") and p.get("hasData")
    ]
    if data_projects and not backup_confirmed and not resuming:
        raise MigrationError(
            "存在持久数据且未确认已备份，拒绝切换：" + ", ".join(p["instanceId"] for p in data_projects),
            code="backup_unconfirmed",
        )
    blocking: list[str] = []
    for reason in preview["blockingReasons"]:
        if reason.startswith("recovery_required"):
            continue
        if "持久数据" in reason:
            continue
        if resuming and reason.startswith("wal_active"):
            # 重入时数据库可能残留 Step3 升级产生的 WAL；后续会 checkpoint 清理。
            continue
        if (
            (confirm_external_dependencies or resuming)
            and reason.startswith("instance ")
            and "旧别名/外部代理依赖去向未知" in reason
        ):
            continue
        if (
            (confirm_source_review or resuming)
            and reason.startswith("instance ")
            and "来源身份未知" in reason
        ):
            continue
        blocking.append(reason)
    if blocking:
        raise MigrationError("迁移被阻断：" + "；".join(blocking), code="blocked")

    # 自启清单会在停旧阶段删除。重试必须优先使用初次停旧前的记录。
    old_services = list(preview["oldAutostart"])
    if existing_snapshot is not None:
        old_services = list(existing_snapshot[1]["paths"].get("autostartServices", old_services))
    elif confirm_recovery and existing_journal and not old_services:
        old_services = list(existing_journal.get("oldAutostart") or [])

    if resuming and existing_journal is not None:
        journal = existing_journal
        journal["status"] = "in_progress"
        journal["previewDigest"] = preview_digest
        journal["updatedAt"] = now_iso()
        journal.pop("error", None)
        _write_journal(workspace, journal)
    else:
        batch_id = uuid.uuid4().hex
        workspace_id = uuid.uuid4().hex
        journal = {
            "status": "in_progress",
            "previewDigest": preview_digest,
            "classificationBefore": preview["classification"],
            "oldAutostart": old_services,
            "workspaceId": workspace_id,
            "batchId": batch_id,
            "steps": [],
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
        }
        _write_journal(workspace, journal)

    snapshot_path: Path | None = existing_snapshot[0] if existing_snapshot else None
    snapshot_manifest: dict[str, Any] | None = existing_snapshot[1] if existing_snapshot else None
    preserved_data: list[str] = list(journal.get("preservedData") or [])

    def _mark_db_recovery(step_error: Exception) -> None:
        # W09-B16：快照前失败不得触碰/升级旧数据库。仅当数据库已经是 v9
        # 且 workspace_meta 存在时写入 recovery_required 标记。
        with contextlib.suppress(Exception):
            db = Path(workspace.db_path)
            if not snapshot_path or not db.is_file() or (_db_schema_version(db) or 0) < 9:
                return
            reg = Registry(db)
            reg.open(migrate_schema=False)
            try:
                with reg.txn() as tx:
                    tx.execute(
                        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                        (MIGRATION_STATE_KEY, "recovery_required"),
                    )
            finally:
                reg.close()

    try:
        # 1) 停旧服务并确认无旧写入者
        stop_step = _step(journal, "stop_old")
        if resuming and snapshot_path is not None:
            stop_step["status"] = "succeeded"
            if not start_new_was_attempted:
                # 部分完成的项目可能已占用自己的新版端口，后续仍须逐项核验。
                pending_projects = [
                    p for p in preview["projects"]
                    if not _step_succeeded(journal, f"project:{p['instanceId']}")
                ]
                _assert_old_ports_closed(
                    workspace,
                    pending_projects,
                    preview.get("oldConfig"),
                    preview.get("runningProcesses"),
                )
        elif not _step_succeeded(journal, "stop_old"):
            stop_step = _step_begin(workspace, journal, "stop_old")
            if preview["oldAutostart"]:
                from local_webpage_access import autostart

                # P0：自启监管必须在停旧前卸载，否则 systemd/launchd 会在停旧后
                # 立即把旧服务重新拉起，导致端口核验失败或旧进程复活。
                old_config_obj = load_config(workspace)
                uninstall_result = autostart.uninstall(workspace, old_config_obj)
                uninstall_ok = getattr(
                    uninstall_result, "success", getattr(uninstall_result, "ok", False)
                )
                if not uninstall_ok:
                    raise MigrationError("旧自启动卸载失败", code="autostart_uninstall_failed")
            stop_info = {"projects": preview["projects"], "oldAutostart": preview["oldAutostart"]}
            result = stop_old(stop_info) if stop_old is not None else _default_stop_old(workspace, stop_info)
            if _result_failed(result):
                raise MigrationError("旧服务停止失败或未能确认退出", code="stop_old_failed")
            _assert_old_ports_closed(
                workspace,
                preview["projects"],
                preview.get("oldConfig"),
                preview.get("runningProcesses"),
            )
            _step_finish(workspace, journal, stop_step)

        # 2) 一致快照（SQLite backup API 包含 WAL 已提交数据）
        snapshot_step = _step(journal, "snapshot")
        if resuming and snapshot_path is not None and snapshot_manifest is not None:
            snapshot_step["status"] = "succeeded"
        elif not _step_succeeded(journal, "snapshot"):
            snapshot_step = _step_begin(workspace, journal, "snapshot")
            need_new_snapshot = True
            if resuming and snapshot_path is not None:
                # resume without existing snapshot is handled earlier as fresh
                need_new_snapshot = False
            if need_new_snapshot:
                # 停旧后、拍快照前再次确认无活动写入者并清理 WAL 残留。
                _checkpoint_sqlite(Path(workspace.db_path))
                if _wal_active(workspace):
                    raise MigrationError(
                        "停旧后仍存在活动 WAL/回滚日志，无法确认无写入者，拒绝制作快照",
                        code="wal_active",
                    )
                snapshot = _snapshot_workspace(
                    workspace,
                    preview["projects"],
                    workspace_id=str(journal.get("workspaceId") or ""),
                    batch_id=str(journal.get("batchId") or ""),
                    old_autostart=old_services,
                )
                journal["snapshot"] = snapshot
                snapshot_path, snapshot_manifest = _validate_snapshot(workspace, journal)
            _step_finish(workspace, journal, snapshot_step)
        else:
            snapshot_path, snapshot_manifest = _validate_snapshot(workspace, journal)

        assert snapshot_manifest is not None

        # 3) 结构升级：registry v9（只增表）+ 写入新模型 visibility 配置
        upgrade_step = _step(journal, "upgrade_schema")
        need_upgrade = not (resuming and _step_succeeded(journal, "upgrade_schema"))
        if need_upgrade:
            upgrade_step = _step_begin(workspace, journal, "upgrade_schema")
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
                        private_source="migration",
                    )
                    if not source_ident:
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
            _step_finish(workspace, journal, upgrade_step)
        else:
            # 恢复重入时确保配置对象是新模型。
            pass
        config = load_config(workspace)
        # Step3 升级可能留下已提交但未 checkpoint 的 WAL；重入前尽力清零，避免
        # 后续备份/重入操作被残余旁路文件干扰。
        _checkpoint_sqlite(Path(workspace.db_path))

        # 受控迁移窗口：允许本进程内重建/启新触发的新版启动守卫通过，外部进程仍被阻断。
        with migration_start_window(workspace):
            if resuming and start_new_was_attempted:
                # BUG-1235/B17：上次已进入启新/核验阶段（可能已拉起新版服务），
                # 重入必须重跑 start_new、管理复核与项目核验，而不是直接跳过。
                for existing_step in journal.get("steps") or []:
                    if not isinstance(existing_step, dict):
                        continue
                    name = str(existing_step.get("name") or "")
                    if (
                        name in ("start_new", "verify_management")
                        or name.startswith("verify:")
                    ):
                        existing_step["status"] = "pending"
                        existing_step.pop("error", None)
                journal["updatedAt"] = now_iso()
                _write_journal(workspace, journal)

            desired_states = journal.get("desiredStates")
            if not isinstance(desired_states, dict):
                desired_states = {
                    str(project["instanceId"]): _manifest_desired_running(
                        workspace, str(project["instanceId"])
                    )
                    for project in preview["projects"]
                }
                journal["desiredStates"] = desired_states
                _write_journal(workspace, journal)

            if resuming and snapshot_path is not None:
                # 重试前仅恢复尚未成功/失败步骤项目的持久数据，避免破坏已成功项目产物。
                pending_ids = {
                    str(p["instanceId"])
                    for p in preview["projects"]
                    if not _step_succeeded(journal, f"project:{p['instanceId']}")
                }
                preserved_now = _restore_data_dirs_from_snapshot(
                    workspace,
                    snapshot_path,
                    snapshot_manifest,
                    instance_ids=pending_ids,
                )
                if preserved_now:
                    preserved_data.extend(preserved_now)
                    journal["preservedData"] = sorted(set(preserved_data))
                    _write_journal(workspace, journal)

            # 3b) 清除旧路由生成物必须早于项目重建/迁移，否则会删掉 Step4 新生成配置。
            clear_step = _step(journal, "clear_old_routes")
            if not (resuming and _step_succeeded(journal, "clear_old_routes")):
                clear_step = _step_begin(workspace, journal, "clear_old_routes")
                removed = _clear_old_generated_routes(workspace)
                journal["removedOldRoutes"] = removed
                _step_finish(workspace, journal, clear_step)
            else:
                removed = list(journal.get("removedOldRoutes") or [])

            # 4) 逐项重建/迁移（真实默认动作，非静默跳过）
            for project in preview["projects"]:
                step_name = f"project:{project['instanceId']}"
                if resuming and _step_succeeded(journal, step_name):
                    continue
                step = _step_begin(
                    workspace, journal, step_name, action=project["action"]
                )
                try:
                    if project["action"] == "rebuild":
                        if rebuild_project is not None:
                            result = rebuild_project(project)
                        else:
                            result = _default_rebuild_project(workspace, config, project)
                    else:
                        if migrate_project is not None:
                            result = migrate_project(project)
                        else:
                            result = _default_migrate_project(workspace, config, project)
                    if _result_failed(result):
                        raise MigrationError(
                            f"项目 {project['instanceId']} {project['action']} 失败",
                            code="project_action_failed",
                        )
                    if not bool(desired_states.get(str(project["instanceId"]), True)):
                        # 自定义回调若意外启动已停项目，按原意图保持停止。
                        if project["action"] == "migrate":
                            reg_keep = Registry(workspace.db_path)
                            reg_keep.open(migrate_schema=False)
                            try:
                                _keep_stopped_manifest(
                                    workspace, reg_keep, str(project["instanceId"])
                                )
                            finally:
                                reg_keep.close()
                    _verify_compose_artifacts(workspace, project)
                except Exception as exc:
                    step["status"] = "failed"
                    step["error"] = str(exc)
                    _write_journal(workspace, journal)
                    raise
                _step_finish(workspace, journal, step)

            # 4b) 完整数据完整性（全部文件+内容摘要，不截断 50 项）
            # 已完成后尝试恢复又回滚时，保留新版正常运行期间写入的数据。
            if not journal.get("completedAt"):
                _verify_data_integrity(workspace, snapshot_manifest)

            # 6) 启动新版并逐项核验；全部通过才写 completed
            start_step = _step(journal, "start_new")
            start_info = {
                "projects": preview["projects"],
                "managementRecovery": preview["managementRecovery"],
                "desiredStates": dict(desired_states),
            }
            if not (resuming and _step_succeeded(journal, "start_new")):
                start_step = _step_begin(workspace, journal, "start_new")
                try:
                    if start_new is not None:
                        start_result = start_new(dict(start_info))
                    else:
                        start_result = _default_start_new(workspace, dict(start_info))
                    if _result_failed(start_result):
                        raise MigrationError("新版服务启动失败", code="start_new_failed")
                except Exception as exc:
                    start_step["status"] = "failed"
                    start_step["error"] = str(exc)
                    _write_journal(workspace, journal)
                    raise
                _step_finish(workspace, journal, start_step)

            # 管理恢复通道与项目入口逐项核验（默认真实探测；自定义回调可注入）。
            if not _step_succeeded(journal, "verify_management"):
                mgmt_step = _step_begin(workspace, journal, "verify_management")
                try:
                    if start_new is not None:
                        # 自定义启动回调接管启新时，其返回非失败即代表启动完成；
                        # 正式 CLI/默认路径仍执行真实管理恢复通道探测。
                        mgmt_ok = True
                    else:
                        mgmt_ok = _verify_management_recovery(workspace, preview)
                except Exception as exc:
                    mgmt_step["status"] = "failed"
                    mgmt_step["error"] = str(exc)
                    _write_journal(workspace, journal)
                    raise
                if not mgmt_ok:
                    mgmt_step["status"] = "failed"
                    mgmt_step["error"] = "管理恢复通道核验失败"
                    _write_journal(workspace, journal)
                    raise MigrationError("管理恢复通道核验失败", code="management_verify_failed")
                _step_finish(workspace, journal, mgmt_step)

            for project in preview["projects"]:
                verify_name = f"verify:{project['instanceId']}"
                if resuming and _step_succeeded(journal, verify_name):
                    continue
                verify_step = _step_begin(workspace, journal, verify_name)
                try:
                    if verify_project is not None:
                        verdict = verify_project(project)
                    else:
                        verdict = _default_verify_project(workspace, project)
                    # BUG-1227：只有明确的 True 才算通过，None/缺失结果不得静默成功。
                    if verdict is not True:
                        raise MigrationError(
                            f"项目 {project['instanceId']} 新入口核验失败",
                            code="verify_failed",
                        )
                    if not journal.get("completedAt"):
                        _verify_data_integrity_for_project(workspace, snapshot_manifest, project)
                except Exception as exc:
                    verify_step["status"] = "failed"
                    verify_step["error"] = str(exc)
                    _write_journal(workspace, journal)
                    raise
                _step_finish(workspace, journal, verify_step)

        # 7) 写完成标记 + 工作区模型版本 + 主机身份绑定（W09-B22）
        # 先核对主机身份，再在单个事务写入三个键，避免部分写入留下 completed 假象。
        from local_webpage_access.visibility_store import (
            WORKSPACE_HOST_KEY,
            WORKSPACE_MODEL_VERSION_KEY,
        )

        reg = Registry(workspace.db_path)
        reg.open(migrate_schema=False)
        try:
            stored_host = get_workspace_host_identity(reg)
            current_host = current_host_identity()
            if stored_host is not None and stored_host != current_host:
                raise MigrationError(
                    "工作区主机身份与当前主机不一致，拒绝写入完成标记",
                    code="host_identity_mismatch",
                )
            with reg.txn() as tx:
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    (MIGRATION_STATE_KEY, "completed"),
                )
                tx.execute(
                    "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                    (WORKSPACE_MODEL_VERSION_KEY, "1"),
                )
                if stored_host is None:
                    tx.execute(
                        "INSERT OR REPLACE INTO workspace_meta(key, value) VALUES (?, ?)",
                        (WORKSPACE_HOST_KEY, current_host),
                    )
        finally:
            reg.close()
        # 监管器可能异步启动进程，先持久化已验证的工作区状态。
        if old_services and not _step_succeeded(journal, "autostart_reinstall"):
            from local_webpage_access import autostart

            journal["status"] = "autostart_pending"
            autostart_step = _step_begin(workspace, journal, "autostart_reinstall")
            install_result = autostart.install(
                workspace, load_config(workspace), with_caddy="gateway" in old_services,
                enable=True, linger=False, preserve_installed=False, services=list(old_services),
            )
            installed_services = list(install_result.services)
            if set(installed_services) != set(old_services) or not install_result.enable_ok:
                raise MigrationError(
                    "新版自启服务集合不匹配或启用失败", code="autostart_reinstall_failed"
                )
            journal["autostartInstalled"] = installed_services
            autostart_step["status"] = "succeeded"
        journal.update({"status": "completed", "completedAt": now_iso(), "updatedAt": now_iso()})
        _write_journal(workspace, journal)
        return {
            "changed": True,
            "status": "completed",
            "classificationAfter": classify_workspace(Path(workspace.root)),
            "projects": len(preview["projects"]),
            "projectCount": len(preview["projects"]),
            "removedOldRoutes": removed,
            "snapshot": journal.get("snapshot"),
            "preservedData": sorted(set(preserved_data)),
            "autostartInstalled": list(journal.get("autostartInstalled") or []),
            "digest": preview_digest,
        }
    except Exception as exc:  # noqa: BLE001
        for step in journal.get("steps") or []:
            if isinstance(step, dict) and step.get("status") == "running":
                step["status"] = "failed"
                step["error"] = str(exc)
        journal.update(
            {
                "status": "failed",
                "error": str(exc),
                "updatedAt": now_iso(),
            }
        )
        _write_journal(workspace, journal)
        _mark_db_recovery(exc)
        if isinstance(exc, MigrationError):
            raise MigrationError(f"迁移中断：{exc}", code="interrupted") from exc
        raise MigrationError(f"迁移中断：{exc}", code="interrupted") from exc


def _verify_data_integrity_for_project(
    workspace: Any,
    snapshot_manifest: dict[str, Any],
    project: dict[str, Any],
) -> None:
    iid = str(project["instanceId"])
    prefix = f"apps/{iid}/data/"
    for rel, meta in (snapshot_manifest.get("files") or {}).items():
        if not rel.startswith(prefix):
            continue
        target = Path(workspace.root) / rel
        if not target.is_file():
            raise MigrationError(f"项目 {iid} 数据文件丢失：{rel}", code="data_integrity_failed")
        if target.stat().st_size != meta.get("size") or _hash_file(target) != meta.get("sha256"):
            raise MigrationError(f"项目 {iid} 数据内容发生变化：{rel}", code="data_integrity_failed")


def _restore_old_autostart(workspace: Any, manifest: dict[str, Any]) -> None:
    """W09-5：恢复旧配置/数据后，按快照记录重新安装旧自启单元。"""
    services = list((manifest.get("paths") or {}).get("autostartServices") or [])
    if "autostartServices" not in (manifest.get("paths") or {}):
        autostart_path = Path(workspace.run) / "autostart.json"
        if autostart_path.is_file():
            services, _err = _read_autostart_detailed(workspace)
    if not services:
        return
    from local_webpage_access import autostart

    config = load_config(workspace)
    try:
        result = autostart.install(
            workspace,
            config,
            with_caddy="gateway" in services,
            enable=False,
            linger=False,
            preserve_installed=False,
            services=list(services),
        )
    except Exception as exc:  # noqa: BLE001
        raise MigrationError(
            f"恢复旧自启单元失败：{exc}", code="autostart_restore_failed"
        ) from exc
    actual = list(getattr(result, "services", []) or [])
    if set(actual) != set(services):
        raise MigrationError(
            f"旧自启服务集合不匹配，预期 {services}，实际 {actual}",
            code="autostart_restore_failed",
        )
    if getattr(result, "enable_ok", True) is False:
        raise MigrationError("旧自启单元启用失败", code="autostart_restore_failed")


def _snapshot_target_ports(snapshot_path: Path, manifest: dict[str, Any]) -> set[int]:
    """收集快照/当前工作区在恢复前必须已释放的目标端口。"""
    import yaml

    ports: set[int] = set()
    paths = manifest.get("paths") or {}

    def add_port(value: Any) -> None:
        with contextlib.suppress(TypeError, ValueError):
            number = int(value)
            if 1 <= number <= 65535:
                ports.add(number)

    config_path = snapshot_path / "local-web.yml"
    if paths.get("config") and config_path.is_file():
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            raw = {}
        if isinstance(raw, dict):
            if raw.get("managerEnabled", True) is not False:
                add_port(raw.get("managerPort") or 17800)
            if str(raw.get("staticGateway") or "") == "caddy":
                add_port(raw.get("staticGatewayPort") or 8080)
    for iid, entry in (paths.get("projects") or {}).items():
        if not isinstance(entry, dict) or not entry.get("manifest"):
            continue
        manifest_file = snapshot_path / "apps" / str(iid) / "local-web.json"
        if not manifest_file.is_file():
            continue
        try:
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        for section in ("network", "static", "container"):
            block = data.get(section)
            if isinstance(block, dict):
                add_port(block.get("hostPort"))
    return ports


def _current_target_ports(workspace: Any) -> set[int]:
    ports: set[int] = set()

    def add_port(value: Any) -> None:
        with contextlib.suppress(TypeError, ValueError):
            number = int(value)
            if 1 <= number <= 65535:
                ports.add(number)

    try:
        config = load_config(workspace)
        if getattr(config, "managerEnabled", True) is not False:
            add_port(getattr(config, "managerPort", None))
        if str(getattr(config, "staticGateway", "") or "") == "caddy":
            add_port(getattr(config, "staticGatewayPort", None))
    except Exception:  # noqa: BLE001
        pass
    apps_dir = Path(workspace.apps)
    if apps_dir.is_dir():
        for manifest_file in sorted(apps_dir.glob("*/local-web.json")):
            try:
                data = json.loads(manifest_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            for section in ("network", "static", "container"):
                block = data.get(section)
                if isinstance(block, dict):
                    add_port(block.get("hostPort"))
    return ports


@operation_locked
def restore_migration(
    workspace: Any,
    *,
    confirm_old_ports_reopen: bool = False,
    stop_new: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """按一致快照整套恢复；先校验/暂存/停新版，失败可回滚，不允许重复恢复。"""
    journal = read_journal(workspace)
    if journal is None:
        raise MigrationError("找不到迁移日志/迁移快照，无法恢复", code="snapshot_missing")
    if journal.get("snapshotConsumed") or str(journal.get("status") or "") == "restored":
        raise MigrationError(
            "该迁移快照已完成恢复并被消费，拒绝重复恢复覆盖新数据",
            code="snapshot_consumed",
        )
    if not confirm_old_ports_reopen:
        raise MigrationError(
            "整套恢复会重开旧端口，需确认 confirm_old_ports_reopen", code="confirmation_required"
        )
    if (
        journal.get("status") == "failed" and not journal.get("snapshot")
        and not _step_succeeded(journal, "snapshot")
        and not any(s.get("name") == "upgrade_schema" for s in journal.get("steps", []))
        and "oldAutostart" in journal
        and _read_old_config(workspace).get("visibility") is None
    ):
        # 制作快照前尚未改写配置和库，只需还原自启清单，退出恢复态。
        if journal["oldAutostart"]:
            _restore_old_autostart(
                workspace, {"paths": {"autostartServices": journal["oldAutostart"]}}
            )
        reopened = sorted(p for p in _current_target_ports(workspace) if _timed_tcp_open(p))
        journal.update({
            "status": "restored", "restoredAt": now_iso(), "updatedAt": now_iso(),
            "abortedBeforeSnapshot": True, "reopenedPorts": reopened,
        })
        _write_journal(workspace, journal)
        return {
            "restored": True, "abortedBeforeSnapshot": True,
            "classification": classify_workspace(Path(workspace.root)),
            "oldPortsReopened": bool(reopened), "reopenedPorts": reopened,
            "preservedData": [], "cleanupWarnings": [],
            "note": "已取消快照前中止的迁移，保留旧配置与数据库；未主动启动旧服务",
        }
    # W09-B01：恢复前完整校验快照清单、存在性、文件大小与摘要；任何问题不得触碰目标。
    snapshot_path, manifest = _validate_snapshot(workspace, journal)

    # W09-B19：先停新版并明确确认停止成功，再处置数据库/WAL。
    if journal.get("autostartInstalled") or any(
        isinstance(step, dict) and step.get("name") == "autostart_reinstall"
        for step in journal.get("steps", [])
    ):
        from local_webpage_access import autostart

        # 先记录待重装状态。卸载后若停机失败或进程中断，继续新版也要补装。
        _step(journal, "autostart_reinstall")["status"] = "pending"
        journal.pop("autostartInstalled", None)
        journal.update({"status": "restore_in_progress", "updatedAt": now_iso()})
        _write_journal(workspace, journal)
        if not autostart.uninstall(workspace, load_config(workspace)).success:
            raise MigrationError("新版自启卸载失败，拒绝恢复", code="stop_new_failed")
    stop_callback = stop_new or (lambda: _default_stop_new(workspace))
    try:
        stop_result = stop_callback()
    except Exception as exc:  # noqa: BLE001
        raise MigrationError(
            f"新版服务停止异常，拒绝覆盖数据库与数据：{exc}", code="stop_new_failed"
        ) from exc
    if _result_failed(stop_result):
        raise MigrationError("新版服务停止失败，拒绝覆盖数据库与数据", code="stop_new_failed")
    # W09-B19/B06：确认无活动写入进程、可清零的 WAL 与目标端口监听后再切换。
    _checkpoint_sqlite(Path(workspace.db_path))
    if _wal_active(workspace):
        raise MigrationError(
            "新版停止后仍有活动 WAL/回滚日志，无法确认无写入者，拒绝覆盖数据库与数据",
            code="stop_new_failed",
        )
    running_after, _ = _inspect_old_runtime_processes(workspace)
    if running_after:
        names = ", ".join(
            f"{item['service']}(pid={item['pid']})" for item in running_after
        )
        raise MigrationError(
            f"新版停止后仍检测到服务进程存活：{names}，拒绝覆盖数据库与数据",
            code="stop_new_failed",
        )
    target_ports = _snapshot_target_ports(snapshot_path, manifest) | _current_target_ports(
        workspace
    )
    busy_ports = sorted(port for port in target_ports if _timed_tcp_open(port))
    if busy_ports:
        raise MigrationError(
            "恢复前目标端口仍在监听：" + ", ".join(str(p) for p in busy_ports),
            code="restore_target_port_busy",
        )

    root = Path(workspace.root)
    run_dir = Path(workspace.run)
    staging = run_dir / RESTORE_STAGING_DIR
    journal["status"] = "restore_in_progress"
    journal["restoreStartedAt"] = now_iso()
    journal["updatedAt"] = now_iso()
    _write_journal(workspace, journal)
    tx = _RestoreTransaction(workspace)
    committed = False
    try:
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True, exist_ok=True)
        shutil.copytree(snapshot_path, staging, dirs_exist_ok=True)
        # 暂存副本再次核对摘要（防止复制期间磁盘错误/变化）。
        staged_manifest = _read_json_file(staging / SNAPSHOT_MANIFEST)
        for rel, meta in (staged_manifest or manifest).get("files", {}).items():
            safe = _safe_snapshot_rel(rel)
            copied = staging / safe
            if not copied.is_file() or copied.stat().st_size != meta.get("size") or _hash_file(
                copied
            ) != meta.get("sha256"):
                raise MigrationError(f"恢复暂存校验失败：{rel}", code="restore_stage_failed")
        tx.begin()
        tx.apply(staging, manifest)
        _validate_restored_workspace(workspace, manifest)
        preserved_all = sorted(
            set(journal.get("preservedData") or []) | set(tx.preserve_user_files())
        )
        _restore_old_autostart(workspace, manifest)
        old_ports = _snapshot_target_ports(snapshot_path, manifest)
        reopened_ports = sorted(port for port in old_ports if _timed_tcp_open(port))
        old_ports_reopened = bool(reopened_ports)
        success_journal = dict(journal)
        success_journal.update(
            {
                "status": "restored",
                "restoredAt": now_iso(),
                "updatedAt": now_iso(),
                "snapshotConsumed": True,
                "reopenedPorts": reopened_ports,
                "preservedData": preserved_all,
            }
        )
        # W09-B02：先把完成结果持久化；在此之前保留全部回滚副本，写入失败仍可回滚。
        _write_journal(workspace, success_journal)
        committed = True
        journal = success_journal
        cleanup_warnings: list[str] = []
        for label, target in (
            ("暂存目录", staging),
            ("旧快照", snapshot_path),
            ("回滚目录", tx.rollback_dir),
        ):
            try:
                if target.exists():
                    shutil.rmtree(target)
            except Exception as exc:  # noqa: BLE001
                cleanup_warnings.append(f"{label}清理失败：{exc}")
        if cleanup_warnings:
            journal["restoreCleanupWarnings"] = cleanup_warnings
            journal["updatedAt"] = now_iso()
            with contextlib.suppress(Exception):
                _write_journal(workspace, journal)
        return {
            "restored": True,
            "classification": classify_workspace(root),
            "oldPortsReopened": old_ports_reopened,
            "reopenedPorts": reopened_ports,
            "preservedData": preserved_all,
            "cleanupWarnings": cleanup_warnings,
            "note": (
                "快照文件已整套恢复；检测到旧端口已重新监听，请立即排查旧服务/自启："
                + ", ".join(str(p) for p in reopened_ports)
                if old_ports_reopened
                else "快照文件已整套恢复；旧服务/端口未自动启动，需由维护者确认后启动旧版本"
            ),
        }
    except Exception as exc:  # noqa: BLE001
        if committed:
            # 成功日志已持久化：绝不再回滚现用配置/数据库/数据。
            raise MigrationError(
                f"恢复结果已写入，但收尾阶段异常：{exc}", code="restore_cleanup_failed"
            ) from exc
        rollback_error: str | None = None
        try:
            if tx.created or tx.moved:
                tx.rollback()
        except Exception as rb_exc:  # noqa: BLE001
            rollback_error = str(rb_exc)
        with contextlib.suppress(Exception):
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
        journal.update(
            {
                "status": "restore_failed" if rollback_error else "rolled_back_pending",
                "restoreError": str(exc),
                "restoreFailedAt": now_iso(),
                "updatedAt": now_iso(),
            }
        )
        if rollback_error:
            journal["restoreRollbackError"] = rollback_error
        with contextlib.suppress(Exception):
            _write_journal(workspace, journal)
        code = "restore_failed" if not rollback_error else "restore_rollback_failed"
        raise MigrationError(
            f"恢复失败：{exc}" + (f"；回滚失败：{rollback_error}" if rollback_error else ""),
            code=code,
        ) from exc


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
