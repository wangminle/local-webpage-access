"""W05/H6 配置与清单写入：锁覆盖读改写、原子替换、权限与并发完整读取。"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest
import yaml

from local_webpage_access import atomic_io
from local_webpage_access.config import Config, load_config
from local_webpage_access.config_edit import config_save_lock
from local_webpage_access.paths import Workspace
from tests.scripts._helpers import make_static_manifest


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@pytest.fixture()
def ws(workspace: Workspace) -> Workspace:
    workspace.config_path.parent.mkdir(parents=True, exist_ok=True)
    workspace.config_path.write_text(Config().to_yaml(), encoding="utf-8")
    return workspace


_H6_CHILD = r"""
import sys, time
from pathlib import Path
from local_webpage_access.config import load_config
from local_webpage_access.config_edit import config_save_lock
from local_webpage_access.paths import Workspace

root, field, value, start_flag = sys.argv[1:5]
ws = Workspace(Path(root))
path = ws.config_path
while not Path(start_flag).exists():
    time.sleep(0.005)
with config_save_lock(path):
    cfg = load_config(ws)
    # 持锁后延迟，制造另一进程等待同一配置保存锁的窗口
    time.sleep(0.35)
    if field == "managerPort":
        cfg.managerPort = int(value)
    elif field == "managerTokenRotateHours":
        cfg.managerTokenRotateHours = int(value)
    else:
        raise SystemExit(f"unknown field {field}")
    cfg.save(path)  # 已持锁入口应重入，不得自锁超时或重复 flock
"""


def test_w05_1_h6_two_processes_update_different_fields_both_preserved(
    ws: Workspace, tmp_path: Path
) -> None:
    path = ws.config_path
    script = tmp_path / "h6_child.py"
    script.write_text(textwrap.dedent(_H6_CHILD), encoding="utf-8")
    start_flag = tmp_path / "go"
    env = dict(os.environ)
    repo = _repo_root()
    env["PYTHONPATH"] = os.pathsep.join(
        [str(repo / "src"), str(repo), env.get("PYTHONPATH", "")]
    )
    procs = [
        subprocess.Popen(
            [
                sys.executable,
                str(script),
                str(ws.root),
                field,
                value,
                str(start_flag),
            ],
            cwd=str(repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for field, value in (
            ("managerPort", "17891"),
            ("managerTokenRotateHours", "96"),
        )
    ]
    time.sleep(0.05)
    start_flag.write_text("1", encoding="utf-8")
    outputs = [proc.communicate(timeout=30) for proc in procs]
    assert all(proc.returncode == 0 for proc in procs), outputs
    cfg = load_config(ws)
    assert cfg.managerPort == 17891
    assert cfg.managerTokenRotateHours == 96
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["managerPort"] == 17891
    assert raw["managerTokenRotateHours"] == 96


def test_w05_1_h6_replace_failure_keeps_old_file_readable_and_cleans_temp(
    ws: Workspace, monkeypatch
) -> None:
    path = ws.config_path
    old_text = path.read_text(encoding="utf-8")
    cfg = load_config(ws)
    cfg.managerPort = 17892

    def _boom(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(atomic_io.os, "replace", _boom)
    with pytest.raises(OSError, match="simulated replace failure"):
        cfg.save(path)
    assert path.read_text(encoding="utf-8") == old_text
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["managerPort"] == 17800
    # 同目录临时文件在失败后被清理
    leftovers = [
        p.name
        for p in path.parent.iterdir()
        if p.name.endswith(".tmp") and p.name.startswith(f".{path.name}.")
    ]
    assert leftovers == []


def test_w05_1_h6_reader_sees_only_complete_config_versions(
    ws: Workspace,
) -> None:
    path = ws.config_path
    base = Config().to_yaml()

    def _version(n: int) -> str:
        return base + f"# version-{n}\n" + ("# padding " + "x" * 2000 + "\n") * 20

    stop = threading.Event()
    errors: list[str] = []
    reads: list[int] = []

    def _reader() -> None:
        while not stop.is_set():
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                if not isinstance(data, dict) or "managerPort" not in data:
                    errors.append(f"incomplete parse: {data!r}")
                else:
                    reads.append(1)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

    thread = threading.Thread(target=_reader)
    thread.start()
    try:
        for i in range(40):
            atomic_io.atomic_write_text(path, _version(i))
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not errors, errors[:3]
    assert len(reads) > 0
    assert path.read_text(encoding="utf-8").startswith(base)


def test_w05_1_h6_temp_file_unique_private_and_final_permissions_tightened(
    ws: Workspace, monkeypatch
) -> None:
    path = ws.config_path
    os.chmod(path, 0o644)
    captured: list[tuple[str, int, Path]] = []
    real_replace = atomic_io.os.replace

    def _spy_replace(src, dst):
        src_path = Path(src)
        mode = stat.S_IMODE(os.stat(src_path).st_mode)
        captured.append((src_path.name, mode, src_path.parent))
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", _spy_replace)
    cfg = load_config(ws)
    cfg.managerPort = 17893
    cfg.save(path)
    assert len(captured) == 1
    temp_name, temp_mode, temp_parent = captured[0]
    assert temp_name.startswith(f".{path.name}.") and temp_name.endswith(".tmp")
    assert temp_parent == path.parent
    assert temp_mode == 0o600
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert not (path.parent / temp_name).exists()
    assert load_config(ws).managerPort == 17893

    # 已有更严格属主权限（0400）时保留其属主位
    os.chmod(path, 0o400)
    captured.clear()
    cfg.managerPort = 17894
    cfg.save(path)
    assert captured and captured[0][1] == 0o400
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o400
    assert load_config(ws).managerPort == 17894


def test_w05_1_h6_held_lock_reentrant_does_not_acquire_twice(
    ws: Workspace, monkeypatch
) -> None:
    from local_webpage_access import file_lock

    path = ws.config_path
    calls = {"n": 0}
    real_acquire = file_lock.try_acquire_exclusive

    def _count_acquire(fd):
        calls["n"] += 1
        return real_acquire(fd)

    monkeypatch.setattr(file_lock, "try_acquire_exclusive", _count_acquire)
    started = time.monotonic()
    with config_save_lock(path):
        cfg = load_config(ws)
        cfg.managerPort = 17895
        cfg.save(path)  # 已持锁：复用外层锁而非再次 flock
        with config_save_lock(path):
            cfg = load_config(ws)
            cfg.managerPort = 17896
            cfg.save(path)
    elapsed = time.monotonic() - started
    assert elapsed < 5.0
    assert calls["n"] == 1
    cfg = load_config(ws)
    assert cfg.managerPort == 17896


def test_w05_1_h6_manifest_unique_temp_concurrent_readers_complete(
    ws: Workspace, monkeypatch
) -> None:
    manifest = make_static_manifest("demo")
    path = ws.app_manifest_path("demo")
    path.parent.mkdir(parents=True, exist_ok=True)
    real_replace = atomic_io.os.replace
    temps: list[tuple[str, int, Path]] = []

    def _spy_replace(src, dst):
        src_path = Path(src)
        temps.append(
            (src_path.name, stat.S_IMODE(os.stat(src_path).st_mode), src_path.parent)
        )
        return real_replace(src, dst)

    monkeypatch.setattr(atomic_io.os, "replace", _spy_replace)
    manifest.save(path)
    manifest.version = "2"
    manifest.save(path)
    assert len(temps) == 2
    assert temps[0][0] != temps[1][0]
    assert all(name != f".{path.name}.tmp" for name, _, _ in temps)
    assert all(mode == 0o600 and parent == path.parent for _, mode, parent in temps)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    # 清单沿用实例操作锁：保存本身不额外创建容器实例锁文件
    assert not any(p.name.endswith(".lock") and "local-web" in p.name for p in path.parent.iterdir())

    # 并发写 + 并发读：读取者只看到完整 JSON
    stop = threading.Event()
    errors: list[str] = []

    def _reader() -> None:
        while not stop.is_set():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if data.get("id") != "demo":
                    errors.append(f"unexpected payload: {data!r}")
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

    reader = threading.Thread(target=_reader)
    reader.start()
    try:
        for i in range(30):
            manifest.version = str(i + 10)
            manifest.save(path)
    finally:
        stop.set()
        reader.join(timeout=10)
    assert not errors, errors[:3]
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == "39"
