"""Caddy master 启动时记录二进制路径与指纹，供 doctor 核对实际运行版本。"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

RUNTIME_METADATA_FILENAME = "caddy-runtime.json"


def runtime_metadata_path(workspace_root: Path | str) -> Path:
    return Path(workspace_root) / "run" / RUNTIME_METADATA_FILENAME


def file_fingerprint(binary_path: str | Path) -> dict[str, Any] | None:
    """返回可执行文件的路径与身份指纹；文件不存在/不可读返回 None。"""
    try:
        st = os.stat(binary_path)
    except OSError:
        return None
    if not os.path.isfile(binary_path):
        return None
    return {
        "realPath": os.path.realpath(str(binary_path)),
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
        "size": int(st.st_size),
        "mtimeNs": int(st.st_mtime_ns),
    }


def snapshot_caddy_runtime(binary_path: str | None = None) -> dict[str, Any] | None:
    """在拉起 Caddy 前抓取二进制路径/版本无关的身份快照。"""
    path = binary_path or shutil.which("caddy")
    if not path:
        return None
    fingerprint = file_fingerprint(path)
    if fingerprint is None:
        return None
    return {
        "binaryPath": fingerprint["realPath"],
        "fingerprint": fingerprint,
        "recordedAt": datetime.now(timezone.utc).isoformat(),
    }


def save_caddy_runtime(workspace_root: Path | str, metadata: dict[str, Any] | None) -> Path | None:
    if not metadata:
        return None
    path = runtime_metadata_path(workspace_root)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("写入 Caddy 运行二进制记录失败（%s）：%s", path, exc)
        with contextlib.suppress(OSError):
            tmp.unlink()
        return None
    return path


def read_caddy_runtime(workspace_root: Path | str) -> dict[str, Any] | None:
    path = runtime_metadata_path(workspace_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def metadata_matches_binary(metadata: dict[str, Any] | None, binary_path: str | Path) -> bool:
    """校验启动记录与当前磁盘二进制是否仍指向同一文件内容身份。"""
    if not isinstance(metadata, dict):
        return False
    current = file_fingerprint(binary_path)
    if current is None:
        return False
    recorded = metadata.get("fingerprint")
    if not isinstance(recorded, dict):
        return False
    if metadata.get("binaryPath") != current["realPath"]:
        return False
    return all(recorded.get(key) == current.get(key) for key in current)
